"""Framed, bounded loopback relay regressions; no native CLI or model required."""

from __future__ import annotations

import asyncio
import sys
from contextlib import asynccontextmanager

import httpx
import pytest

from infersplice import cli, relay
from infersplice.config import ResolvedEndpoint
from infersplice.diagnostics import capture_timeouts

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="Host relay requires Unix sockets")
REQUEST = b"POST /v1/chat/completions HTTP/1.1\r\nHost: synthetic\r\nContent-Length: 2\r\n\r\n{}"


@asynccontextmanager
async def endpoint_server(handler):
    tasks = set()
    failures = []

    async def connected(reader, writer):
        task = asyncio.current_task()
        tasks.add(task)
        try:
            await handler(reader, writer)
        except (OSError, asyncio.IncompleteReadError):
            pass
        except Exception as exc:
            failures.append(exc)
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass
            tasks.discard(task)

    server = await asyncio.start_server(connected, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        yield port
    finally:
        server.close()
        pending = tuple(tasks)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        await server.wait_closed()
        assert not failures, failures


async def request_body(reader):
    header = await reader.readuntil(b"\r\n\r\n")
    fields = dict(line.lower().split(b": ", 1) for line in header.split(b"\r\n")[1:] if line)
    await reader.readexactly(int(fields.get(b"content-length", b"0")))
    return header


@pytest.mark.asyncio
async def test_sequential_client_requests_each_get_a_checked_upstream_connection(tmp_path):
    seen = []

    async def endpoint(reader, writer):
        header = await request_body(reader)
        seen.append(header)
        assert b"connection: close" in header.lower()
        if len(seen) == 1:
            writer.write(b"HTTP/1.1 200 OK\r\nConnection: keep-alive\r\nContent-Length: 2\r\n\r\nok")
        else:
            writer.write(b"HTTP/1.1 307 Temporary Redirect\r\nLocation: /escaped\r\nContent-Length: 0\r\n\r\n")
        await writer.drain()
        # Deliberately keep the endpoint connection alive despite the request.
        # The relay must close it after its first framed response.
        assert await reader.read() == b""

    async with endpoint_server(endpoint) as port:
        selected = ResolvedEndpoint("local", f"http://127.0.0.1:{port}/v1", None, "local", 1)
        with capture_timeouts() as observed:
            async with cli._endpoint_relay(selected, tmp_path) as path:
                transport = httpx.AsyncHTTPTransport(uds=str(path))
                async with httpx.AsyncClient(transport=transport, trust_env=False) as client:
                    first = await client.post("http://relay/v1/chat/completions", content=b"{}")
                    second = await client.post("http://relay/v1/chat/completions", content=b"{}")
                    assert first.status_code == 200 and first.text == "ok"
                    assert first.headers["connection"] == "close"
                    assert second.status_code == 502 and "location" not in second.headers
        assert (observed.http_attempts, observed.http_headers, observed.http_completed) == (2, 2, 1)
        assert len(seen) == 2
        assert all(header.startswith(b"POST /v1/chat/completions HTTP/1.1") for header in seen)


@pytest.mark.asyncio
async def test_pipelined_second_request_is_never_forwarded(tmp_path):
    seen = []

    async def endpoint(reader, writer):
        seen.append(await request_body(reader))
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
        await writer.drain()
        assert await reader.read() == b""

    async with endpoint_server(endpoint) as port:
        selected = ResolvedEndpoint("local", f"http://127.0.0.1:{port}/v1", None, "local", 1)
        async with cli._endpoint_relay(selected, tmp_path) as path:
            reader, writer = await asyncio.open_unix_connection(str(path))
            writer.write(REQUEST + REQUEST.replace(b"/chat/completions", b"/models"))
            await writer.drain()
            body = await asyncio.wait_for(reader.read(), 1)
            writer.close()
            await writer.wait_closed()
            assert body.count(b"HTTP/1.1") == 1 and body.endswith(b"0\r\n\r\n")
        assert len(seen) == 1


@pytest.mark.asyncio
async def test_silent_finished_upload_does_not_cut_delayed_active_sse(tmp_path):
    frames = [f"data: {index}\n\n".encode() for index in range(12)]

    async def endpoint(reader, writer):
        await request_body(reader)
        # Header latency exceeds the configured body inactivity threshold.
        await asyncio.sleep(0.08)
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n")
        await writer.drain()
        for frame in frames:
            writer.write(frame)
            await writer.drain()
            await asyncio.sleep(0.01)

    async with endpoint_server(endpoint) as port:
        selected = ResolvedEndpoint(
            "local",
            f"http://127.0.0.1:{port}/v1",
            None,
            "local",
            1,
            connect_timeout_seconds=0.3,
            read_timeout_seconds=0.3,
            inactivity_timeout_seconds=0.04,
        )
        with capture_timeouts() as observed:
            async with cli._endpoint_relay(selected, tmp_path) as path:
                transport = httpx.AsyncHTTPTransport(uds=str(path))
                async with httpx.AsyncClient(transport=transport, trust_env=False) as client:
                    received = []
                    async with client.stream("POST", "http://relay/v1/chat/completions", content=b"{}") as response:
                        async for block in response.aiter_raw():
                            received.append(block)
                    assert response.status_code == 200
                    assert b"".join(received) == b"".join(frames)
                    assert len(received) > 1  # Body was forwarded incrementally.
            assert observed.events == []
            assert (observed.http_attempts, observed.http_headers, observed.http_completed) == (1, 1, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["read", "inactivity", "connect"])
async def test_actual_phase_timeout_is_recorded_without_source_or_endpoint(tmp_path, phase):
    async def endpoint(reader, writer):
        if phase == "connect":
            # Accept TCP but never complete TLS, enforcing a real connect timer.
            await reader.read(65536)
            await asyncio.sleep(1)
            return
        await request_body(reader)
        if phase == "inactivity":
            writer.write(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n")
            await writer.drain()
        await asyncio.sleep(1)

    async with endpoint_server(endpoint) as port:
        scheme = "https" if phase == "connect" else "http"
        selected = ResolvedEndpoint(
            "local",
            f"{scheme}://127.0.0.1:{port}/v1",
            None,
            "local",
            1,
            connect_timeout_seconds=0.03 if phase == "connect" else 0.3,
            read_timeout_seconds=0.03 if phase == "read" else 0.3,
            inactivity_timeout_seconds=0.03 if phase == "inactivity" else 0.3,
        )
        with capture_timeouts() as observed:
            async with cli._endpoint_relay(selected, tmp_path) as path:
                reader, writer = await asyncio.open_unix_connection(str(path))
                writer.write(REQUEST)
                await writer.drain()
                await asyncio.wait_for(reader.read(), 1)
                writer.close()
                await writer.wait_closed()
            assert [(event.source, event.phase, event.limit_seconds) for event in observed.events] == [
                ("opencode_relay", phase, 0.03)
            ]
            assert observed.events[0].elapsed_ms >= 20


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw_request",
    [
        REQUEST.replace(b"Content-Length: 2", b"Content-Length: 2\r\ncontent-length: 2"),
        REQUEST.replace(b"Content-Length: 2", b"Transfer-Encoding: chunked\r\nContent-Length: 2"),
        REQUEST.replace(b"Content-Length: 2", b"Content-Length: -1"),
        REQUEST.replace(b"Content-Length: 2", b"Content-Length: 9999999999"),
        REQUEST.replace(b"/v1/chat/completions", b"/v1/../escaped"),
        REQUEST.replace(b"/v1/chat/completions", b"http://external.invalid/v1/chat/completions"),
        REQUEST.replace(b"Host: synthetic", b"Host: synthetic\r\nX-Oversized: " + b"x" * relay.MAX_HEADERS_BYTES),
    ],
)
async def test_malformed_or_out_of_scope_request_never_reaches_endpoint(tmp_path, raw_request):
    seen = []

    async def endpoint(reader, writer):
        seen.append(await reader.read())

    async with endpoint_server(endpoint) as port:
        selected = ResolvedEndpoint("local", f"http://127.0.0.1:{port}/v1", None, "local", 1)
        async with cli._endpoint_relay(selected, tmp_path) as path:
            reader, writer = await asyncio.open_unix_connection(str(path))
            writer.write(raw_request)
            await writer.drain()
            assert await asyncio.wait_for(reader.read(), 1) == b""
            writer.close()
            await writer.wait_closed()
        assert seen == []


@pytest.mark.asyncio
@pytest.mark.parametrize("framing", [b"Content-Length: 20", b"Transfer-Encoding: chunked"])
async def test_truncated_upstream_body_is_not_forwarded_as_complete(tmp_path, framing):
    async def endpoint(reader, writer):
        await request_body(reader)
        body = b"incomplete" if framing.startswith(b"Content-Length") else b"a\r\nincomplete\r\n"
        writer.write(b"HTTP/1.1 200 OK\r\n" + framing + b"\r\n\r\n" + body)
        await writer.drain()

    async with endpoint_server(endpoint) as port:
        selected = ResolvedEndpoint("local", f"http://127.0.0.1:{port}/v1", None, "local", 1)
        with capture_timeouts() as observed:
            async with cli._endpoint_relay(selected, tmp_path) as path:
                transport = httpx.AsyncHTTPTransport(uds=str(path))
                async with httpx.AsyncClient(transport=transport, trust_env=False) as client:
                    with pytest.raises(httpx.RemoteProtocolError):
                        await client.post("http://relay/v1/chat/completions", content=b"{}")
        assert (observed.http_attempts, observed.http_headers, observed.http_completed) == (1, 1, 0)


async def test_shutdown_disconnects_an_open_stream_without_waiting_for_backend_timeout(tmp_path):
    peer_closed = asyncio.Event()

    async def stalled(reader, writer):
        await request_body(reader)
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\r\n")
        await writer.drain()
        if await reader.read() == b"":
            peer_closed.set()

    async with endpoint_server(stalled) as port:
        selected = ResolvedEndpoint("fixture", f"http://127.0.0.1:{port}/v1", None, "local", 60)
        downstream = None
        try:
            async with asyncio.timeout(1), relay.endpoint_relay(selected, tmp_path) as path:
                reader, downstream = await asyncio.open_unix_connection(str(path))
                downstream.write(REQUEST)
                await downstream.drain()
                assert (await reader.readuntil(b"\r\n\r\n")).startswith(b"HTTP/1.1 200")
            assert await asyncio.wait_for(reader.read(), 1) == b""
            await asyncio.wait_for(peer_closed.wait(), 1)
        finally:
            if downstream is not None:
                downstream.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "first_token_frame",
    [
        b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n',
        b'data: {"choices":[{"delta":{"reasoning_content":"think"}}]}\n\n',
        b'data: {"choices":[{"delta":{"reasoning":"think"}}]}\n\n',
        b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"call_1"}]}}]}\n\n',
        b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n',
    ],
)
async def test_first_token_timeout_allows_slow_first_delta_after_role_event(tmp_path, first_token_frame):
    role_frame = b'data: {"choices":[{"delta":{"role":"assistant"}}]}\n\n'
    done_frame = b"data: [DONE]\n\n"

    async def endpoint(reader, writer):
        await request_body(reader)
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n")
        writer.write(role_frame)
        await writer.drain()
        # Pause longer than inactivity_timeout_seconds but shorter than first_token_timeout_seconds.
        await asyncio.sleep(0.08)
        writer.write(first_token_frame)
        writer.write(done_frame)
        await writer.drain()

    async with endpoint_server(endpoint) as port:
        selected = ResolvedEndpoint(
            "local",
            f"http://127.0.0.1:{port}/v1",
            None,
            "local",
            1,
            connect_timeout_seconds=0.3,
            read_timeout_seconds=0.3,
            inactivity_timeout_seconds=0.04,
            first_token_timeout_seconds=0.25,
        )
        with capture_timeouts() as observed:
            async with cli._endpoint_relay(selected, tmp_path) as path:
                transport = httpx.AsyncHTTPTransport(uds=str(path))
                async with httpx.AsyncClient(transport=transport, trust_env=False) as client:
                    received = []
                    async with client.stream("POST", "http://relay/v1/chat/completions", content=b"{}") as response:
                        async for block in response.aiter_raw():
                            received.append(block)
                    assert response.status_code == 200
                    assert b"".join(received) == role_frame + first_token_frame + done_frame
            assert observed.events == []
            assert (observed.http_attempts, observed.http_headers, observed.http_completed) == (1, 1, 1)


@pytest.mark.asyncio
async def test_first_token_timeout_fires_when_first_delta_exceeds_budget(tmp_path):
    async def endpoint(reader, writer):
        await request_body(reader)
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\r\n")
        writer.write(b'data: {"choices":[{"delta":{"role":"assistant"}}]}\n\n')
        await writer.drain()
        await asyncio.sleep(0.5)

    async with endpoint_server(endpoint) as port:
        selected = ResolvedEndpoint(
            "local",
            f"http://127.0.0.1:{port}/v1",
            None,
            "local",
            1,
            connect_timeout_seconds=0.3,
            read_timeout_seconds=0.3,
            inactivity_timeout_seconds=0.3,
            first_token_timeout_seconds=0.04,
        )
        with capture_timeouts() as observed:
            async with cli._endpoint_relay(selected, tmp_path) as path:
                reader, writer = await asyncio.open_unix_connection(str(path))
                writer.write(REQUEST)
                await writer.drain()
                await asyncio.wait_for(reader.read(), 1)
                writer.close()
                await writer.wait_closed()
            assert [(event.source, event.phase, event.limit_seconds) for event in observed.events] == [
                ("opencode_relay", "first_token", 0.04)
            ]


@pytest.mark.asyncio
async def test_inactivity_timeout_applies_after_first_token(tmp_path):
    async def endpoint(reader, writer):
        await request_body(reader)
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\r\n")
        writer.write(b'data: {"choices":[{"delta":{"role":"assistant"}}]}\n\n')
        writer.write(b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n')
        await writer.drain()
        await asyncio.sleep(0.5)

    async with endpoint_server(endpoint) as port:
        selected = ResolvedEndpoint(
            "local",
            f"http://127.0.0.1:{port}/v1",
            None,
            "local",
            1,
            connect_timeout_seconds=0.3,
            read_timeout_seconds=0.3,
            inactivity_timeout_seconds=0.04,
            first_token_timeout_seconds=0.3,
        )
        with capture_timeouts() as observed:
            async with cli._endpoint_relay(selected, tmp_path) as path:
                reader, writer = await asyncio.open_unix_connection(str(path))
                writer.write(REQUEST)
                await writer.drain()
                await asyncio.wait_for(reader.read(), 1)
                writer.close()
                await writer.wait_closed()
            assert [(event.source, event.phase, event.limit_seconds) for event in observed.events] == [
                ("opencode_relay", "inactivity", 0.04)
            ]


@pytest.mark.asyncio
async def test_connect_to_closed_port_with_large_first_token_fails_fast(tmp_path):
    import socket

    with socket.socket() as closed:
        closed.bind(("127.0.0.1", 0))
        port = closed.getsockname()[1]

    selected = ResolvedEndpoint(
        "local",
        f"http://127.0.0.1:{port}/v1",
        None,
        "local",
        60,
        connect_timeout_seconds=0.03,
        read_timeout_seconds=60,
        inactivity_timeout_seconds=60,
        first_token_timeout_seconds=60,
    )
    failure = asyncio.get_running_loop().create_future()
    async with asyncio.timeout(0.5), cli._endpoint_relay(selected, tmp_path, connection_failure=failure) as path:
        reader, writer = await asyncio.open_unix_connection(str(path))
        writer.write(REQUEST)
        await writer.drain()
        assert await asyncio.wait_for(reader.read(), 0.5) == b""
        writer.close()
        await writer.wait_closed()
    assert failure.result() == "backend_unreachable"


@pytest.mark.asyncio
async def test_unset_first_token_timeout_keeps_inactivity_behavior(tmp_path):
    async def endpoint(reader, writer):
        await request_body(reader)
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\r\n")
        writer.write(b'data: {"choices":[{"delta":{"role":"assistant"}}]}\n\n')
        await writer.drain()
        await asyncio.sleep(0.5)

    async with endpoint_server(endpoint) as port:
        selected = ResolvedEndpoint(
            "local",
            f"http://127.0.0.1:{port}/v1",
            None,
            "local",
            1,
            connect_timeout_seconds=0.3,
            read_timeout_seconds=0.3,
            inactivity_timeout_seconds=0.04,
        )
        assert selected.first_token_timeout_seconds is None
        with capture_timeouts() as observed:
            async with cli._endpoint_relay(selected, tmp_path) as path:
                reader, writer = await asyncio.open_unix_connection(str(path))
                writer.write(REQUEST)
                await writer.drain()
                await asyncio.wait_for(reader.read(), 1)
                writer.close()
                await writer.wait_closed()
            assert [(event.source, event.phase, event.limit_seconds) for event in observed.events] == [
                ("opencode_relay", "inactivity", 0.04)
            ]


@pytest.mark.asyncio
async def test_non_sse_response_ignores_first_token_timeout(tmp_path):
    async def endpoint(reader, writer):
        await request_body(reader)
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n\r\n")
        writer.write(b'{"id":')
        await writer.drain()
        await asyncio.sleep(0.5)

    async with endpoint_server(endpoint) as port:
        selected = ResolvedEndpoint(
            "local",
            f"http://127.0.0.1:{port}/v1",
            None,
            "local",
            1,
            connect_timeout_seconds=0.3,
            read_timeout_seconds=0.3,
            inactivity_timeout_seconds=0.04,
            first_token_timeout_seconds=0.3,
        )
        with capture_timeouts() as observed:
            async with cli._endpoint_relay(selected, tmp_path) as path:
                reader, writer = await asyncio.open_unix_connection(str(path))
                writer.write(REQUEST)
                await writer.drain()
                await asyncio.wait_for(reader.read(), 1)
                writer.close()
                await writer.wait_closed()
            assert [(event.source, event.phase, event.limit_seconds) for event in observed.events] == [
                ("opencode_relay", "inactivity", 0.04)
            ]
