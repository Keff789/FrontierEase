"""One-request HTTP streaming bridge for the isolated OpenCode process."""

from __future__ import annotations

import asyncio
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


def _record_timeout(phase: Literal["connect", "read", "inactivity"], seconds: float) -> None:
    record_timeout("opencode_relay", phase, seconds)


@asynccontextmanager
async def endpoint_relay(
    endpoint: ResolvedEndpoint,
    runtime: Path,
    *,
    connection_failure: asyncio.Future[str] | None = None,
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
            await asyncio.wait_for(writer.drain(), idle_limit)
        except asyncio.TimeoutError:
            _record_timeout("inactivity", idle_limit)
            raise

    async with httpx.AsyncClient(
        verify=tls,
        trust_env=False,
        follow_redirects=False,
        timeout=httpx.Timeout(connect=connect_limit, read=read_limit, write=idle_limit, pool=connect_limit),
        limits=httpx.Limits(max_connections=8, max_keepalive_connections=0),
    ) as client:

        async def connected(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            task = asyncio.current_task()
            try:
                async with limit:
                    try:
                        header = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), idle_limit)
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
                        if key not in _HOP_HEADERS and key != b"host":
                            headers.append((name, value))
                    headers += [(b"Host", parsed.netloc.encode("ascii")), (b"Connection", b"close")]

                    async def upload() -> AsyncIterator[bytes]:
                        remaining = length
                        while remaining:
                            try:
                                block = await asyncio.wait_for(reader.read(min(65536, remaining)), idle_limit)
                            except asyncio.TimeoutError:
                                _record_timeout("inactivity", idle_limit)
                                raise
                            if not block:
                                raise ValueError("Truncated relay request")
                            remaining -= len(block)
                            yield block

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
                            chunks = response.aiter_raw()
                            while True:
                                try:
                                    chunk = (
                                        await asyncio.wait_for(chunks.__anext__(), idle_limit)
                                        if idle_limit < read_limit
                                        else await chunks.__anext__()
                                    )
                                except StopAsyncIteration:
                                    break
                                except asyncio.TimeoutError:
                                    _record_timeout("inactivity", idle_limit)
                                    raise
                                if chunk:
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
                _record_timeout("read", read_limit)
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
