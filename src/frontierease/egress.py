"""Destination-scoped HTTPS CONNECT transport for agents with isolated networking.

The host owns DNS and the outbound socket. An isolated child reaches this Unix
socket through its private loopback bridge and retains end-to-end TLS validation.
Only explicit DNS destinations on port 443 are eligible for a tunnel.
"""

from __future__ import annotations

import asyncio
import ipaddress
import contextlib
import math
import re
import socket
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager
from pathlib import Path

_HOST = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z")
_HEADER = re.compile(rb"[!#$%&'*+.^_`|~0-9A-Za-z-]+\Z")
_MAX_HEADERS = 16384
_MAX_CONNECTIONS = 64
_MAX_CLIENT_HELLO = 65536
EventObserver = Callable[[str, str], None]


def validate_egress_host(host: str) -> str:
    """Accept canonical, exact DNS names while rejecting address literals and patterns."""
    if not isinstance(host, str) or not host.isascii() or len(host) > 253 or host != host.lower():
        raise ValueError("Invalid egress hostname")
    if len(host.split(".")) < 2 or not all(_HOST.fullmatch(label) for label in host.split(".")):
        raise ValueError("Invalid egress hostname")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return host
    raise ValueError("Address literals are forbidden for agent egress")


def _connect_host(header: bytes) -> str:
    lines = header[:-4].split(b"\r\n")
    request = lines[0].split(b" ")
    if len(request) != 3 or request[0] != b"CONNECT" or request[2] != b"HTTP/1.1":
        raise ValueError("Only HTTPS CONNECT is supported")
    authority = request[1].decode("ascii")
    if not authority.endswith(":443"):
        raise ValueError("Only HTTPS port 443 is permitted")
    host = validate_egress_host(authority[:-4])
    seen: set[bytes] = set()
    for line in lines[1:]:
        name, separator, value = line.partition(b":")
        key = name.lower()
        value = value.strip(b" \t")
        if (
            not separator
            or not _HEADER.fullmatch(name)
            or key in seen
            or any(byte < 32 or byte == 127 for byte in value)
        ):
            raise ValueError("Invalid proxy headers")
        seen.add(key)
        if key == b"host" and value != request[1]:
            raise ValueError("Conflicting proxy destination")
        if key == b"content-length" and value != b"0":
            raise ValueError("CONNECT bodies are forbidden")
        if key in {b"transfer-encoding", b"expect", b"upgrade", b"proxy-authorization", b"authorization"}:
            raise ValueError("Unsupported proxy headers")
    return host


def _client_hello_host(message: bytes) -> str:
    """Read the clear TLS ClientHello authority and reject encrypted-name extensions."""
    offset = 0

    def take(count: int) -> bytes:
        nonlocal offset
        if offset + count > len(message):
            raise ValueError("Truncated TLS ClientHello")
        value = message[offset : offset + count]
        offset += count
        return value

    def size(count: int) -> int:
        return int.from_bytes(take(count), "big")

    if take(2) != b"\x03\x03":
        raise ValueError("TLS 1.2 or later is required")
    take(32)  # Random bytes have no authority semantics.
    session_length = size(1)
    if session_length > 32:
        raise ValueError("Invalid TLS session identifier")
    take(session_length)
    cipher_length = size(2)
    if cipher_length < 2 or cipher_length % 2:
        raise ValueError("Invalid TLS cipher suites")
    take(cipher_length)
    if take(size(1)) != b"\x00":
        raise ValueError("TLS compression is forbidden")
    extension_length = size(2)
    if len(message) - offset != extension_length:
        raise ValueError("Invalid TLS extensions")
    seen: set[int] = set()
    host = ""
    while offset < len(message):
        kind = size(2)
        content = take(size(2))
        if kind in seen or kind in {0xFE0D, 0xFFCE}:
            raise ValueError("Opaque or duplicated TLS extensions are forbidden")
        seen.add(kind)
        if kind == 0:
            if (
                len(content) < 5
                or int.from_bytes(content[:2], "big") != len(content) - 2
                or content[2] != 0
                or int.from_bytes(content[3:5], "big") != len(content) - 5
            ):
                raise ValueError("A single TLS server name is required")
            host = validate_egress_host(content[5:].decode("ascii"))
    if not host:
        raise ValueError("TLS server name is required")
    return host


async def _read_client_hello(reader: asyncio.StreamReader, host: str) -> bytes:
    """Bound and validate the first TLS handshake while preserving the original wire bytes."""
    wire = bytearray()
    handshake = bytearray()
    expected: int | None = None
    while expected is None or len(handshake) < expected:
        header = await reader.readexactly(5)
        length = int.from_bytes(header[3:5], "big")
        if header[0] != 22 or header[1:3] not in {b"\x03\x01", b"\x03\x02", b"\x03\x03"}:
            raise ValueError("A TLS ClientHello is required")
        if not 0 < length <= 16384 or len(wire) + 5 + length > _MAX_CLIENT_HELLO:
            raise ValueError("TLS ClientHello exceeds limit")
        content = await reader.readexactly(length)
        wire.extend(header + content)
        handshake.extend(content)
        if len(handshake) >= 4 and expected is None:
            if handshake[0] != 1:
                raise ValueError("A TLS ClientHello is required")
            expected = 4 + int.from_bytes(handshake[1:4], "big")
            if expected > _MAX_CLIENT_HELLO:
                raise ValueError("TLS ClientHello exceeds limit")
    if expected != len(handshake) or _client_hello_host(bytes(handshake[4:])) != host:
        raise ValueError("TLS authority differs from CONNECT destination")
    return bytes(wire)


async def _public_addresses(host: str) -> list[str]:
    records = await asyncio.get_running_loop().getaddrinfo(host, 443, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
    addresses = list(dict.fromkeys(str(record[4][0]) for record in records))
    parsed = [ipaddress.ip_address(address) for address in addresses]
    if not parsed or any(not address.is_global or address.is_multicast for address in parsed):
        raise ValueError("Egress destination resolved outside the public network")
    return addresses


async def _open_public_connection(host: str) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    addresses = await _public_addresses(host)
    for address in addresses[:4]:
        try:
            return await asyncio.open_connection(address, 443)
        except OSError:
            continue
    raise OSError("Egress connection could not be established")


@asynccontextmanager
async def scoped_proxy(
    allowed_hosts: Sequence[str],
    runtime: Path,
    *,
    connect_timeout_seconds: float = 10.0,
    inactivity_timeout_seconds: float = 240.0,
    max_connections: int = 8,
    on_event: EventObserver | None = None,
) -> AsyncIterator[Path]:
    """Serve a private CONNECT socket and close all owned tunnels on context exit.

    This enforces destination DNS names and globally routable addresses. It does
    not terminate TLS or inspect an agent's encrypted messages. The clear TLS
    ClientHello must name the same authority, without encrypted SNI. The caller must
    retain its network namespace and expose this socket only to its own sandbox.
    """
    hosts = frozenset(validate_egress_host(host) for host in allowed_hosts)
    if len(hosts) > 64:
        raise ValueError("Too many egress destinations")
    if type(max_connections) is not int or not 1 <= max_connections <= _MAX_CONNECTIONS:
        raise ValueError("Invalid egress concurrency limit")
    if any(
        type(value) not in (int, float) or not math.isfinite(value) or not 0 < value <= 86400
        for value in (connect_timeout_seconds, inactivity_timeout_seconds)
    ):
        raise ValueError("Invalid egress timeout")
    connections: set[asyncio.Task[None]] = set()
    peers: set[asyncio.StreamWriter] = set()
    closing = False

    def observe(event: str, host: str) -> None:
        if on_event is not None:
            on_event(event, host)

    async def connected(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        assert task is not None
        upstream: asyncio.StreamWriter | None = None
        transfers: list[asyncio.Task[None]] = []
        host = ""
        tunnel_started = False
        activity = asyncio.Event()
        last_progress = asyncio.get_running_loop().time()
        try:
            async with asyncio.timeout(connect_timeout_seconds):
                header = await reader.readuntil(b"\r\n\r\n")
                if len(header) > _MAX_HEADERS:
                    raise ValueError("Proxy headers exceed limit")
                host = _connect_host(header)
                if host not in hosts:
                    observe("denied", host)
                    writer.write(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                    await writer.drain()
                    return
                # Accept the local CONNECT framing so the client can send its TLS
                # ClientHello. Outbound DNS and sockets wait for authority validation.
                writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                await writer.drain()
                tunnel_started = True
                hello = await _read_client_hello(reader, host)
                remote, upstream = await _open_public_connection(host)
                upstream.write(hello)
                await upstream.drain()
                last_progress = asyncio.get_running_loop().time()
            observe("connected", host)

            async def copy(source: asyncio.StreamReader, destination: asyncio.StreamWriter) -> None:
                nonlocal last_progress
                while chunk := await source.read(65536):
                    async with asyncio.timeout(inactivity_timeout_seconds):
                        destination.write(chunk)
                        await destination.drain()
                    last_progress = asyncio.get_running_loop().time()
                    activity.set()

            async def inactive() -> None:
                while True:
                    remaining = inactivity_timeout_seconds - (asyncio.get_running_loop().time() - last_progress)
                    if remaining <= 0:
                        raise TimeoutError("Egress tunnel made no progress")
                    activity.clear()
                    async with asyncio.timeout(remaining):
                        await activity.wait()

            transfers = [
                asyncio.create_task(copy(reader, upstream)),
                asyncio.create_task(copy(remote, writer)),
                asyncio.create_task(inactive()),
            ]
            done, _ = await asyncio.wait(transfers, return_when=asyncio.FIRST_COMPLETED)
            for finished in done:
                finished.result()
        except (OSError, ValueError, TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            if host:
                observe("failed", host)
            if not tunnel_started:
                with contextlib.suppress(OSError):
                    writer.write(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
        finally:
            for transfer in transfers:
                transfer.cancel()
            await asyncio.gather(*transfers, return_exceptions=True)
            writer.close()
            if upstream is not None:
                upstream.close()
            connections.discard(task)
            peers.discard(writer)

    def accepted(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if closing or len(connections) >= max_connections:
            writer.close()
            return
        peers.add(writer)
        task = asyncio.create_task(connected(reader, writer))
        connections.add(task)

    path = runtime / "egress.sock"
    server = await asyncio.start_unix_server(accepted, path=str(path), limit=_MAX_HEADERS)
    path.chmod(0o600)
    try:
        yield path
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
        path.unlink(missing_ok=True)
