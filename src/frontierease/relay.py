"""One-request HTTP streaming bridge for the isolated OpenCode process."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from http import HTTPStatus
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

import httpx

from .config import ResolvedEndpoint
from .diagnostics import record_inference_http, record_timeout
from .tls import endpoint_ssl_context

MAX_HEADERS_BYTES = 65536
MAX_REQUEST_BYTES = 16 * 1024 * 1024
_MAX_SSE_LINE_BYTES = 65536
_FIRST_TOKEN_FIELDS = ("content", "reasoning_content", "reasoning", "tool_calls")
_HEADER_NAME = re.compile(rb"[!#$%&'*+.^_`|~0-9A-Za-z-]+\Z")
_HOP_HEADERS = {
    b"connection",
    b"keep-alive",
    b"proxy-authenticate",
    b"proxy-authorization",
    b"te",
    b"trailer",
    b"transfer-encoding",
    b"upgrade",
    b"proxy-connection",
}


def _record_timeout(phase: Literal["connect", "read", "inactivity", "first_token"], seconds: float) -> None:
    record_timeout("opencode_relay", phase, seconds)


def _event_has_first_token(payload: bytes) -> bool:
    if not payload.startswith(b"{"):
        return False
    try:
        event = json.loads(payload)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return False
    if not isinstance(event, dict):
        return False
    choices = event.get("choices")
    if not isinstance(choices, list):
        return False
    for choice in choices:
        if not isinstance(choice, dict):
            continue
        finish_reason = choice.get("finish_reason")
        if finish_reason is not None and finish_reason != "":
            return True
        delta = choice.get("delta")
        if isinstance(delta, dict) and any(delta.get(field) for field in _FIRST_TOKEN_FIELDS):
            return True
    return False


class _FirstTokenDetector:
    """Bounded incremental SSE scanner for the first non-empty delta or finish_reason."""

    def __init__(self, max_line_bytes: int = _MAX_SSE_LINE_BYTES) -> None:
        self._buffer = bytearray()
        self._max_line_bytes = max_line_bytes
        self._oversized = False
        self.found = False

    def feed(self, chunk: bytes) -> bool:
        if self.found or not chunk:
            return self.found
        view = memoryview(chunk)
        offset = 0
        while offset < len(view):
            newline = chunk.find(b"\n", offset)
            if self._oversized:
                if newline == -1:
                    return False
                offset = newline + 1
                self._oversized = False
                continue
            end = len(view) if newline == -1 else newline
            piece_len = end - offset
            if len(self._buffer) + piece_len > self._max_line_bytes:
                self._buffer.clear()
                if newline == -1:
                    self._oversized = True
                    return False
                offset = newline + 1
                continue
            self._buffer.extend(view[offset:end])
            if newline == -1:
                break
            line = bytes(self._buffer).rstrip(b"\r")
            self._buffer.clear()
            offset = newline + 1
            if line.startswith(b"data:"):
                payload = line[5:].strip()
                if _event_has_first_token(payload):
                    self.found = True
                    return True
        return False


@asynccontextmanager
async def endpoint_relay(
    endpoint: ResolvedEndpoint,
    runtime: Path,
    *,
    connection_failure: asyncio.Future[str] | None = None,
    inject_authorization: bool = False,
) -> AsyncIterator[Path]:
    """Stream one framed request per connection to a fixed, scoped destination.

    HTTPX validates response framing and never follows redirects. Both sides
    close after one response, so neither keepalive nor pipelining can bypass
    redirect checks. Upload reads stop at Content-Length; a silent client is
    expected while a model is producing its response.
    """
    parsed = urlsplit(endpoint.base_url)
    tls = endpoint_ssl_context(endpoint) if parsed.scheme == "https" else True
    connect_limit = endpoint.connect_timeout_seconds or endpoint.timeout_seconds
    read_limit = endpoint.read_timeout_seconds or endpoint.timeout_seconds
    idle_limit = endpoint.inactivity_timeout_seconds or endpoint.timeout_seconds
    first_token_limit = endpoint.first_token_timeout_seconds
    httpx_read_limit = max(read_limit, first_token_limit) if first_token_limit is not None else read_limit
    origin = f"{parsed.scheme}://{parsed.netloc}"
    base = parsed.path.rstrip("/")
    completion_path = base + "/chat/completions"
    allowed_paths = {base + "/models", completion_path}
    connections: set[asyncio.Task[None]] = set()
    peers: set[asyncio.StreamWriter] = set()
    closing = False
    limit = asyncio.Semaphore(8)

    async def write(writer: asyncio.StreamWriter, body: bytes) -> None:
        writer.write(body)
        try:
            async with asyncio.timeout(idle_limit):
                await writer.drain()
        except asyncio.TimeoutError:
            _record_timeout("inactivity", idle_limit)
            raise

    async with httpx.AsyncClient(
        verify=tls,
        trust_env=False,
        follow_redirects=False,
        timeout=httpx.Timeout(connect=connect_limit, read=httpx_read_limit, write=idle_limit, pool=connect_limit),
        limits=httpx.Limits(max_connections=8, max_keepalive_connections=0),
    ) as client:

        async def connected(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            task = asyncio.current_task()
            try:
                async with limit:
                    try:
                        async with asyncio.timeout(idle_limit):
                            header = await reader.readuntil(b"\r\n\r\n")
                    except asyncio.TimeoutError:
                        _record_timeout("inactivity", idle_limit)
                        raise
                    lines = header[:-4].split(b"\r\n")
                    request = lines[0].split(b" ")
                    if (
                        len(request) != 3
                        or request[0] not in (b"GET", b"POST", b"HEAD")
                        or request[2] not in (b"HTTP/1.0", b"HTTP/1.1")
                    ):
                        raise ValueError("Unsupported relay request")
                    target = request[1].decode("ascii")
                    if target not in allowed_paths:
                        raise ValueError("Request outside selected model route")
                    headers: list[tuple[bytes, bytes]] = []
                    seen = set()
                    length = 0
                    for line in lines[1:]:
                        name, separator, value = line.partition(b":")
                        key = name.lower()
                        value = value.strip(b" \t")
                        if (
                            not separator
                            or not _HEADER_NAME.fullmatch(name)
                            or key in seen
                            or any(byte < 32 or byte == 127 for byte in value)
                        ):
                            raise ValueError("Malformed relay headers")
                        seen.add(key)
                        if key in (b"transfer-encoding", b"expect"):
                            # The audited native CLI sends JSON with an explicit
                            # length. Unsupported upload framing fails closed.
                            raise ValueError("Unsupported relay upload framing")
                        if key == b"content-length":
                            if not value.isdigit() or len(value) > 10:
                                raise ValueError("Invalid relay content length")
                            length = int(value)
                            if length > MAX_REQUEST_BYTES:
                                raise ValueError("Relay request exceeds limit")
                        if key == b"authorization" and inject_authorization:
                            continue  # the sandboxed agent holds no credential; the relay adds it below
                        if key not in _HOP_HEADERS and key != b"host":
                            headers.append((name, value))
                    headers += [(b"Host", parsed.netloc.encode("ascii")), (b"Connection", b"close")]
                    if inject_authorization and endpoint.api_key:
                        headers.append((b"Authorization", b"Bearer " + endpoint.api_key.encode("utf-8")))

                    body_sent_at = asyncio.get_running_loop().time()

                    async def upload() -> AsyncIterator[bytes]:
                        nonlocal body_sent_at
                        remaining = length
                        while remaining:
                            try:
                                async with asyncio.timeout(idle_limit):
                                    block = await reader.read(min(65536, remaining))
                            except asyncio.TimeoutError:
                                _record_timeout("inactivity", idle_limit)
                                raise
                            if not block:
                                raise ValueError("Truncated relay request")
                            remaining -= len(block)
                            yield block
                        body_sent_at = asyncio.get_running_loop().time()

                    content = upload() if length else b""
                    inference = request[0] == b"POST" and target == completion_path
                    if inference:
                        record_inference_http("attempt")
                    async with client.stream(
                        request[0].decode("ascii"), origin + target, headers=headers, content=content
                    ) as response:
                        if inference:
                            record_inference_http("headers")
                        if sum(len(name) + len(value) + 4 for name, value in response.headers.raw) > MAX_HEADERS_BYTES:
                            raise ValueError("Endpoint headers exceed limit")
                        code = response.status_code
                        if code < 200 or code >= 600:
                            raise ValueError("Unsupported endpoint response")
                        if 300 <= code < 400:
                            await write(
                                writer, b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                            )
                            return
                        reason = (
                            HTTPStatus(code).phrase if code in HTTPStatus._value2member_map_ else "Endpoint response"
                        )
                        response_header = f"HTTP/1.1 {code} {reason}\r\n".encode("ascii")
                        excluded = _HOP_HEADERS | {b"content-length"}
                        for item in response.headers.get("connection", "").split(","):
                            excluded.add(item.strip().lower().encode("ascii"))
                        for name, value in response.headers.raw:
                            if name.lower() not in excluded:
                                response_header += name + b": " + value + b"\r\n"
                        body_expected = request[0] != b"HEAD" and code != 204
                        if body_expected:
                            response_header += b"Transfer-Encoding: chunked\r\n"
                        await write(writer, response_header + b"Connection: close\r\n\r\n")
                        if body_expected:
                            content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                            use_first_token = (
                                first_token_limit is not None
                                and 200 <= code < 300
                                and content_type == "text/event-stream"
                            )
                            detector = _FirstTokenDetector() if use_first_token else None
                            first_token_deadline = (
                                body_sent_at + first_token_limit
                                if use_first_token and first_token_limit is not None
                                else None
                            )
                            chunks = response.aiter_raw()
                            while True:
                                awaiting_first_token = detector is not None and not detector.found
                                try:
                                    if awaiting_first_token:
                                        assert first_token_deadline is not None
                                        async with asyncio.timeout_at(first_token_deadline):
                                            chunk = await anext(chunks)
                                    else:
                                        async with asyncio.timeout(
                                            idle_limit if idle_limit < httpx_read_limit else None
                                        ):
                                            chunk = await anext(chunks)
                                except StopAsyncIteration:
                                    break
                                except asyncio.TimeoutError:
                                    if awaiting_first_token:
                                        assert first_token_limit is not None
                                        _record_timeout("first_token", first_token_limit)
                                    else:
                                        _record_timeout("inactivity", idle_limit)
                                    raise
                                if chunk:
                                    if awaiting_first_token and detector is not None:
                                        detector.feed(chunk)
                                    await write(writer, f"{len(chunk):x}\r\n".encode("ascii") + chunk + b"\r\n")
                            # Omit the terminal chunk on upstream framing errors.
                            await write(writer, b"0\r\n\r\n")
                        if inference:
                            record_inference_http("completed")
            except httpx.ConnectError:
                if connection_failure is not None and not connection_failure.done():
                    connection_failure.set_result("backend_unreachable")
            except httpx.ConnectTimeout:
                _record_timeout("connect", connect_limit)
                if connection_failure is not None and not connection_failure.done():
                    connection_failure.set_result("connect_timeout")
            except httpx.PoolTimeout:
                _record_timeout("connect", connect_limit)
            except httpx.ReadTimeout:
                _record_timeout("read", httpx_read_limit)
            except httpx.WriteTimeout:
                _record_timeout("inactivity", idle_limit)
            except (
                OSError,
                ValueError,
                httpx.HTTPError,
                asyncio.TimeoutError,
                asyncio.IncompleteReadError,
                asyncio.LimitOverrunError,
            ):
                pass  # The child receives a closed connection; no source/secret log.
            finally:
                writer.close()
                peers.discard(writer)
                if task is not None:
                    connections.discard(task)

        def accepted(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            if closing:
                writer.close()
                return
            peers.add(writer)
            connections.add(asyncio.create_task(connected(reader, writer)))

        socket_path = runtime / "endpoint.sock"
        server = await asyncio.start_unix_server(accepted, path=str(socket_path), limit=MAX_HEADERS_BYTES)
        socket_path.chmod(0o600)
        try:
            yield socket_path
        finally:
            closing = True
            server.close()
            for peer in tuple(peers):
                peer.close()
            pending = tuple(connections)
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            await server.wait_closed()
