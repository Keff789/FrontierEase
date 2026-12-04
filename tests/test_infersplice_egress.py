"""Destination, TLS authority and lifecycle checks for the isolated ACP proxy."""

from __future__ import annotations

import asyncio
import socket
import ssl
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import pytest

from infersplice import egress

HOST = "allowed.example"
CONNECT = b"CONNECT allowed.example:443 HTTP/1.1\r\nHost: allowed.example:443\r\n\r\n"


def client_hello(host: str = HOST) -> bytes:
    outgoing = ssl.MemoryBIO()
    client = ssl.create_default_context().wrap_bio(ssl.MemoryBIO(), outgoing, server_hostname=host)
    with pytest.raises(ssl.SSLWantReadError):
        client.do_handshake()
    return outgoing.read()


def with_extension(hello: bytes, extension: bytes) -> bytes:
    body = hello[9:]
    offset = 34
    offset += 1 + body[offset]
    offset += 2 + int.from_bytes(body[offset : offset + 2], "big")
    offset += 1 + body[offset]
    size = int.from_bytes(body[offset : offset + 2], "big")
    body = body[:offset] + (size + len(extension)).to_bytes(2, "big") + body[offset + 2 :] + extension
    handshake = b"\x01" + len(body).to_bytes(3, "big") + body
    return b"\x16\x03\x01" + len(handshake).to_bytes(2, "big") + handshake


@asynccontextmanager
async def opaque_server():
    received = bytearray()
    connected = asyncio.Event()
    workers = set()

    async def handler(reader, writer):
        task = asyncio.current_task()
        workers.add(task)
        connected.set()
        try:
            while chunk := await reader.read(65536):
                received.extend(chunk)
                writer.write(b"synthetic server marker")
                await writer.drain()
        finally:
            writer.close()
            workers.discard(task)

    server = await asyncio.start_server(handler, "127.0.0.1", 0)
    try:
        yield server.sockets[0].getsockname()[1], received, connected
    finally:
        server.close()
        await server.wait_closed()
        for task in tuple(workers):
            task.cancel()
        await asyncio.gather(*tuple(workers), return_exceptions=True)


@pytest.mark.parametrize(
    "host",
    [
        "",
        "localhost",
        "127.0.0.1",
        "::1",
        "*.example.com",
        "Mixed.example",
        "allowed.example.",
        "-bad.example",
        "bad-.example",
        "bad..example",
        "a/b.example",
        "user@allowed.example",
        "é.example",
    ],
)
def test_only_exact_canonical_dns_destinations_are_configurable(host):
    with pytest.raises(ValueError):
        egress.validate_egress_host(host)


@pytest.mark.parametrize(
    "proxy_request",
    [
        b"GET https://allowed.example/ HTTP/1.1\r\n\r\n",
        b"CONNECT allowed.example:80 HTTP/1.1\r\n\r\n",
        b"CONNECT allowed.example:443 HTTP/1.0\r\n\r\n",
        b"CONNECT allowed.example:443 HTTP/1.1\r\nHost: other.example:443\r\n\r\n",
        b"CONNECT allowed.example:443 HTTP/1.1\r\nTransfer-Encoding: chunked\r\n\r\n",
        b"CONNECT allowed.example:443 HTTP/1.1\r\nContent-Length: 1\r\n\r\n",
        b"CONNECT allowed.example:443 HTTP/1.1\r\nAuthorization: private-marker\r\n\r\n",
        b"CONNECT allowed.example:443 HTTP/1.1\r\nHost: allowed.example:443\r\nHost: allowed.example:443\r\n\r\n",
    ],
)
async def test_invalid_framing_never_opens_upstream(tmp_path, monkeypatch, proxy_request):
    connect = AsyncMock()
    monkeypatch.setattr(egress, "_open_public_connection", connect)
    async with egress.scoped_proxy([HOST], tmp_path) as path:
        reader, writer = await asyncio.open_unix_connection(path)
        writer.write(proxy_request)
        await writer.drain()
        response = await asyncio.wait_for(reader.read(), 1)
        assert response.startswith(b"HTTP/1.1 502")
        assert b"private-marker" not in response
        writer.close()
    connect.assert_not_awaited()


async def test_empty_allowlist_and_different_host_are_denied_before_dns(tmp_path, monkeypatch):
    connect = AsyncMock()
    monkeypatch.setattr(egress, "_open_public_connection", connect)
    events = []
    async with egress.scoped_proxy([], tmp_path, on_event=lambda *event: events.append(event)) as path:
        reader, writer = await asyncio.open_unix_connection(path)
        writer.write(CONNECT)
        await writer.drain()
        assert (await asyncio.wait_for(reader.read(), 1)).startswith(b"HTTP/1.1 403")
        writer.close()
    assert events == [("denied", HOST)]
    connect.assert_not_awaited()


@pytest.mark.parametrize(
    "address", ["127.0.0.1", "10.1.2.3", "169.254.169.254", "::1", "fc00::1", "224.0.0.1", "ff0e::1"]
)
async def test_dns_results_reject_private_addresses_even_with_a_public_record(monkeypatch, address):
    records = [
        (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("8.8.8.8", 443)),
        (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (address, 443)),
    ]
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", AsyncMock(return_value=records))
    with pytest.raises(ValueError):
        await egress._public_addresses(HOST)


async def test_connection_uses_validated_numeric_address_without_second_dns(monkeypatch):
    monkeypatch.setattr(egress, "_public_addresses", AsyncMock(return_value=["8.8.8.8"]))
    sentinel = (object(), object())
    connect = AsyncMock(return_value=sentinel)
    monkeypatch.setattr(asyncio, "open_connection", connect)
    assert await egress._open_public_connection(HOST) == sentinel
    connect.assert_awaited_once_with("8.8.8.8", 443)


async def test_matching_fragmented_tls_hello_is_forwarded_without_modification(tmp_path, monkeypatch):
    hello = client_hello()
    payload = hello[5:]
    first, rest = payload[:2], payload[2:]
    fragmented = b"\x16\x03\x01" + len(first).to_bytes(2, "big") + first
    fragmented += b"\x16\x03\x03" + len(rest).to_bytes(2, "big") + rest
    async with opaque_server() as (port, received, _):
        monkeypatch.setattr(egress, "_open_public_connection", lambda _: asyncio.open_connection("127.0.0.1", port))
        events = []
        async with egress.scoped_proxy([HOST], tmp_path, on_event=lambda *event: events.append(event)) as path:
            assert path.stat().st_mode & 0o777 == 0o600
            reader, writer = await asyncio.open_unix_connection(path)
            writer.write(CONNECT)
            await writer.drain()
            assert await reader.readuntil(b"\r\n\r\n") == b"HTTP/1.1 200 Connection Established\r\n\r\n"
            writer.write(fragmented)
            await writer.drain()
            assert await asyncio.wait_for(reader.readexactly(23), 1) == b"synthetic server marker"
            assert bytes(received) == fragmented
            writer.close()
        assert ("connected", HOST) in events
        assert not path.exists()


@pytest.mark.parametrize("kind", ["mismatch", "plaintext", "ech", "esni", "truncated"])
async def test_unmatched_opaque_or_invalid_tls_cannot_send_upstream_bytes(tmp_path, monkeypatch, kind):
    hello = client_hello("other.example" if kind == "mismatch" else HOST)
    if kind == "plaintext":
        hello = b"GET / HTTP/1.1\r\n\r\n"
    if kind in {"ech", "esni"}:
        hello = with_extension(hello, b"\xfe\x0d\x00\x00" if kind == "ech" else b"\xff\xce\x00\x00")
    if kind == "truncated":
        hello = hello[:8]
    async with opaque_server() as (port, received, _):
        connect = AsyncMock(side_effect=lambda _: asyncio.open_connection("127.0.0.1", port))
        monkeypatch.setattr(egress, "_open_public_connection", connect)
        async with egress.scoped_proxy([HOST], tmp_path, connect_timeout_seconds=0.1) as path:
            reader, writer = await asyncio.open_unix_connection(path)
            writer.write(CONNECT)
            await writer.drain()
            await reader.readuntil(b"\r\n\r\n")
            writer.write(hello)
            await writer.drain()
            assert await asyncio.wait_for(reader.read(), 1) == b""
            assert not received
            writer.close()
        connect.assert_not_awaited()


async def test_header_and_inactivity_deadlines_close_tunnels_and_shutdown_closes_clients(tmp_path, monkeypatch):
    hello = client_hello()
    async with opaque_server() as (port, _, _):
        monkeypatch.setattr(egress, "_open_public_connection", lambda _: asyncio.open_connection("127.0.0.1", port))
        async with egress.scoped_proxy(
            [HOST], tmp_path, connect_timeout_seconds=0.2, inactivity_timeout_seconds=0.05
        ) as path:
            reader, writer = await asyncio.open_unix_connection(path)
            assert (await asyncio.wait_for(reader.read(), 1)).startswith(b"HTTP/1.1 502")
            writer.close()
            reader, writer = await asyncio.open_unix_connection(path)
            writer.write(CONNECT)
            await writer.drain()
            await reader.readuntil(b"\r\n\r\n")
            writer.write(hello)
            await writer.drain()
            assert await reader.readexactly(23) == b"synthetic server marker"
            assert await asyncio.wait_for(reader.read(), 1) == b""
            writer.close()
            reader, writer = await asyncio.open_unix_connection(path)
            writer.write(CONNECT)
            await writer.drain()
            await reader.readuntil(b"\r\n\r\n")
        assert await asyncio.wait_for(reader.read(), 1) == b""
        writer.close()


async def test_proxy_concurrency_cap_rejects_an_extra_connection_before_dns(tmp_path, monkeypatch):
    connect = AsyncMock()
    monkeypatch.setattr(egress, "_open_public_connection", connect)
    async with egress.scoped_proxy([HOST], tmp_path, max_connections=1) as path:
        first_reader, first_writer = await asyncio.open_unix_connection(path)
        first_writer.write(b"CONNECT ")
        await first_writer.drain()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        reader, writer = await asyncio.open_unix_connection(path)
        assert await asyncio.wait_for(reader.read(), 1) == b""
        writer.close()
        first_writer.close()
    connect.assert_not_awaited()


async def test_header_budget_is_enforced_before_any_connection(tmp_path, monkeypatch):
    connect = AsyncMock()
    monkeypatch.setattr(egress, "_open_public_connection", connect)
    async with egress.scoped_proxy([HOST], tmp_path) as path:
        reader, writer = await asyncio.open_unix_connection(path)
        writer.write(b"CONNECT allowed.example:443 HTTP/1.1\r\nX-Large: " + b"x" * 17000 + b"\r\n\r\n")
        await writer.drain()
        assert (await asyncio.wait_for(reader.read(), 1)).startswith(b"HTTP/1.1 502")
        writer.close()
    connect.assert_not_awaited()
