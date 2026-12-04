"""Per-route TLS acceptance uses temporary synthetic certificates and loopback."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import socket
import ssl
import sys
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from infersplice.api import ask
from infersplice.cli import _endpoint_relay
from infersplice.config import AppConfig, EndpointConfig, ResolvedEndpoint, load_config, resolve_endpoint
from infersplice.errors import BackendError
from infersplice.tls import endpoint_ssl_context


@dataclass(frozen=True)
class Certificate:
    pem: Path
    key: Path
    fingerprint: str


def certificate(tmp_path, *, hostname="127.0.0.1", expired=False, issuer=None):
    """Generate private test material only in pytest's temporary directory."""
    key = ec.generate_private_key(ec.SECP256R1())
    common_name = "InferSplice synthetic issued leaf" if issuer is not None else "InferSplice synthetic TLS test"
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
    issuer_name = subject
    issuer_key = key
    if issuer is not None:
        issuer_name = x509.load_pem_x509_certificate(issuer.pem.read_bytes()).subject
        issuer_key = serialization.load_pem_private_key(issuer.key.read_bytes(), password=None)
    now = datetime.now(timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer_name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=2))
        .not_valid_after(now - timedelta(hours=1) if expired else now + timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address(hostname))]), critical=False)
        .add_extension(
            x509.BasicConstraints(ca=issuer is None, path_length=0 if issuer is None else None), critical=True
        )
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=issuer is None,
                crl_sign=issuer is None,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(issuer_key.public_key()), critical=False)
        .sign(issuer_key, hashes.SHA256())
    )
    pem = tmp_path / "synthetic-server.pem"
    private = tmp_path / "synthetic-server.key"
    pem.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    private.write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    private.chmod(0o600)
    return Certificate(pem, private, cert.fingerprint(hashes.SHA256()).hex())


def config(url, **tls):
    return AppConfig.model_validate(
        {
            "providers": {"synthetic": {}},
            "endpoints": {"selected": {"provider": "synthetic", "base_url": url, **tls}},
            "models": {"selected": {"name": "synthetic-model", "provider": "synthetic", "endpoint": "selected"}},
        }
    )


@asynccontextmanager
async def https_server(cert):
    requests = []
    connections = set()
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert.pem, cert.key)

    async def connected(reader, writer):
        task = asyncio.current_task()
        connections.add(task)
        try:
            header = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 2)
            requests.append(header)
            headers = dict(line.split(b": ", 1) for line in header.split(b"\r\n")[1:] if line)
            await asyncio.wait_for(reader.readexactly(int(headers.get(b"Content-Length", 0))), 2)
            body = json.dumps({"choices": [{"message": {"content": "synthetic TLS success"}}]}).encode()
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: "
                + str(len(body)).encode()
                + b"\r\nConnection: close\r\n\r\n"
                + body
            )
            await writer.drain()
        except (OSError, asyncio.IncompleteReadError, asyncio.TimeoutError):
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass
            connections.discard(task)

    server = await asyncio.start_server(connected, "127.0.0.1", 0, ssl=context)
    port = server.sockets[0].getsockname()[1]
    try:
        yield f"https://127.0.0.1:{port}/v1", requests
    finally:
        server.close()
        await server.wait_closed()
        for task in tuple(connections):
            task.cancel()
        await asyncio.gather(*tuple(connections), return_exceptions=True)


async def relay_response(endpoint, runtime):
    async with _endpoint_relay(endpoint, runtime) as path:
        reader, writer = await asyncio.open_unix_connection(str(path))
        try:
            writer.write(b"POST /v1/chat/completions HTTP/1.1\r\nHost: synthetic\r\nContent-Length: 0\r\n\r\n")
            await writer.drain()
            return await asyncio.wait_for(reader.read(), 3)
        finally:
            writer.close()
            await writer.wait_closed()


@pytest.mark.asyncio
async def test_custom_ca_is_selected_per_route_and_environment_trust_is_ignored(tmp_path, monkeypatch):
    cert = certificate(tmp_path)
    monkeypatch.setenv("SELECTED_TLS_CA", str(cert.pem))
    monkeypatch.setenv("SSL_CERT_FILE", str(cert.pem))
    monkeypatch.setenv("SSL_CERT_DIR", str(tmp_path))
    async with https_server(cert) as (url, requests):
        normal = config(url)
        trusted = config(url, ca_file_env="SELECTED_TLS_CA")
        with pytest.raises(BackendError, match="backend_unreachable"):
            await ask(normal, "selected", "synthetic")
        assert requests == []
        assert (await ask(trusted, "selected", "synthetic"))["result"] == "synthetic TLS success"
        # A previous trusted invocation does not change any other route's roots.
        with pytest.raises(BackendError, match="backend_unreachable"):
            await ask(normal, "selected", "synthetic")
        assert len(requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("expired,hostname", [(False, "127.0.0.2"), (True, "127.0.0.1")])
@pytest.mark.parametrize("mode", ["verify", "pinned"])
async def test_trust_never_disables_name_or_date_validation(tmp_path, monkeypatch, expired, hostname, mode):
    cert = certificate(tmp_path, hostname=hostname, expired=expired)
    monkeypatch.setenv("SELECTED_TLS_CA", str(cert.pem))
    monkeypatch.setenv("SELECTED_TLS_PIN", cert.fingerprint)
    tls = {"tls_mode": mode, "ca_file_env": "SELECTED_TLS_CA"}
    if mode == "pinned":
        tls["certificate_sha256_env"] = "SELECTED_TLS_PIN"
    async with https_server(cert) as (url, requests):
        with pytest.raises(BackendError, match="backend_unreachable"):
            await ask(config(url, **tls), "selected", "synthetic")
        assert requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize("matches", [True, False])
async def test_actual_httpx_handshake_pin_checked_before_headers(tmp_path, monkeypatch, matches):
    cert = certificate(tmp_path)
    monkeypatch.setenv("SELECTED_TLS_CA", str(cert.pem))
    monkeypatch.setenv("SELECTED_TLS_PIN", cert.fingerprint if matches else "0" * 64)
    async with https_server(cert) as (url, requests):
        selected = config(
            url, tls_mode="pinned", ca_file_env="SELECTED_TLS_CA", certificate_sha256_env="SELECTED_TLS_PIN"
        )
        if matches:
            assert (await ask(selected, "selected", "synthetic"))["result"] == "synthetic TLS success"
            assert len(requests) == 1
        else:
            with pytest.raises(BackendError, match="backend_unreachable"):
                await ask(selected, "selected", "synthetic")
            assert requests == []


@pytest.mark.asyncio
async def test_pinned_issued_leaf_is_trust_anchor_without_its_issuer(tmp_path, monkeypatch):
    root = tmp_path / "issuer"
    root.mkdir()
    issuer = certificate(root)
    cert = certificate(tmp_path, issuer=issuer)
    monkeypatch.setenv("SELECTED_TLS_CA", str(cert.pem))
    monkeypatch.setenv("SELECTED_TLS_PIN", cert.fingerprint)
    async with https_server(cert) as (url, requests):
        selected = config(
            url, tls_mode="pinned", ca_file_env="SELECTED_TLS_CA", certificate_sha256_env="SELECTED_TLS_PIN"
        )
        assert (await ask(selected, "selected", "synthetic"))["result"] == "synthetic TLS success"
        assert len(requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("matches", [True, False])
async def test_synchronous_socket_checks_actual_handshake_pin(tmp_path, monkeypatch, matches):
    cert = certificate(tmp_path)
    monkeypatch.setenv("SELECTED_TLS_CA", str(cert.pem))
    monkeypatch.setenv("SELECTED_TLS_PIN", cert.fingerprint if matches else "0" * 64)
    async with https_server(cert) as (url, requests):
        endpoint = resolve_endpoint(
            config(url, tls_mode="pinned", ca_file_env="SELECTED_TLS_CA", certificate_sha256_env="SELECTED_TLS_PIN"),
            "selected",
        )
        context = endpoint_ssl_context(endpoint)
        port = int(url.split(":")[2].split("/")[0])

        def request():
            with socket.create_connection(("127.0.0.1", port), timeout=2) as raw:
                with context.wrap_socket(raw, server_hostname="127.0.0.1") as connection:
                    connection.sendall(
                        b"POST /v1/chat/completions HTTP/1.1\r\nHost: synthetic\r\nContent-Length: 0\r\n\r\n"
                    )
                    return connection.recv(4096)

        if matches:
            assert b"200 OK" in await asyncio.to_thread(request)
            assert len(requests) == 1
        else:
            with pytest.raises(ssl.SSLCertVerificationError, match="certificate_pin_mismatch"):
                await asyncio.to_thread(request)
            assert requests == []


@pytest.mark.skipif(sys.platform == "win32", reason="Host relay requires Unix sockets")
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode,failure",
    [
        ("verify", None),
        ("verify", "untrusted"),
        ("verify", "hostname"),
        ("verify", "expired"),
        ("pinned", None),
        ("pinned", "hostname"),
        ("pinned", "expired"),
        ("pinned", "pin"),
    ],
)
async def test_host_relay_uses_same_secure_handshake(tmp_path, monkeypatch, mode, failure):
    cert = certificate(
        tmp_path, hostname="127.0.0.2" if failure == "hostname" else "127.0.0.1", expired=failure == "expired"
    )
    monkeypatch.setenv("SELECTED_TLS_CA", str(cert.pem))
    monkeypatch.setenv("SELECTED_TLS_PIN", "0" * 64 if failure == "pin" else cert.fingerprint)
    async with https_server(cert) as (url, requests):
        tls = {"tls_mode": mode}
        if failure != "untrusted" or mode == "pinned":
            tls["ca_file_env"] = "SELECTED_TLS_CA"
        if mode == "pinned":
            tls["certificate_sha256_env"] = "SELECTED_TLS_PIN"
        endpoint = resolve_endpoint(config(url, **tls), "selected")
        response = await relay_response(endpoint, tmp_path)
        if failure is None:
            assert b"200 OK" in response and b"synthetic TLS success" in response
            assert len(requests) == 1
        else:
            assert response == b""
            assert requests == []


def test_ca_reference_is_lazy_missing_invalid_and_redacted(tmp_path, monkeypatch):
    data = config("https://127.0.0.1/v1", ca_file_env="SELECTED_TLS_CA").model_dump()
    path = tmp_path / "operator.json"
    path.write_text(json.dumps(data))
    selected = load_config(path)
    with pytest.raises(BackendError, match="missing_ca_file"):
        resolve_endpoint(selected, "selected")
    for value in ("relative.pem", str(tmp_path), str(tmp_path / "absent.pem")):
        monkeypatch.setenv("SELECTED_TLS_CA", value)
        with pytest.raises(BackendError, match="invalid_ca_file") as raised:
            resolve_endpoint(selected, "selected")
        assert value not in str(raised.value)
    invalid = tmp_path / "not-a-certificate.pem"
    invalid.write_text("synthetic invalid PEM contents")
    monkeypatch.setenv("SELECTED_TLS_CA", str(invalid))
    endpoint = resolve_endpoint(selected, "selected")
    assert str(invalid) not in repr(endpoint)
    with pytest.raises(BackendError, match="invalid_ca_file"):
        endpoint_ssl_context(endpoint)


@pytest.mark.parametrize(
    "options",
    [
        {"ca_file_env": "not an env name"},
        {"tls_mode": "pinned"},
        {"certificate_sha256_env": "TLS_PIN"},
        {"verify_ssl": False, "tls_mode": "verify", "insecure_tls_consent_env": "CONSENT"},
        {"verify_ssl": False, "tls_mode": "pinned", "ca_file_env": "CA", "certificate_sha256_env": "PIN"},
        {"verify_ssl": True, "tls_mode": "insecure-development", "insecure_tls_consent_env": "CONSENT"},
        {"tls_mode": "insecure-development", "insecure_tls_consent_env": "CONSENT", "ca_file_env": "CA"},
        {"verify_ssl": False, "ca_file_env": "CA"},
        {"tls_mode": "insecure-development", "certificate_sha256_env": "PIN"},
    ],
)
def test_ambiguous_or_incomplete_tls_settings_rejected(options):
    with pytest.raises(ValueError):
        EndpointConfig(provider="synthetic", base_url="https://127.0.0.1/v1", **options)


@pytest.mark.parametrize(
    "options",
    [
        {"ca_file_env": "CA"},
        {"verify_ssl": False},
        {"tls_mode": "insecure-development"},
        {"tls_mode": "pinned", "ca_file_env": "CA", "certificate_sha256_env": "PIN"},
    ],
)
def test_plain_http_cannot_declare_tls_override(monkeypatch, options):
    with pytest.raises(ValueError):
        config("http://127.0.0.1/v1", **options)
    selected = config("${SELECTED_TLS_URL}", **options)
    monkeypatch.setenv("SELECTED_TLS_URL", "http://127.0.0.1/v1")
    with pytest.raises(BackendError, match="invalid_endpoint"):
        resolve_endpoint(selected, "selected")


@pytest.mark.parametrize("value,code", [(None, "missing_certificate_pin"), ("bad-pin", "invalid_certificate_pin")])
def test_pin_reference_must_be_explicit_valid_sha256(tmp_path, monkeypatch, value, code):
    cert = certificate(tmp_path)
    monkeypatch.setenv("SELECTED_TLS_CA", str(cert.pem))
    if value is not None:
        monkeypatch.setenv("SELECTED_TLS_PIN", value)
    else:
        monkeypatch.delenv("SELECTED_TLS_PIN", raising=False)
    selected = config(
        "https://127.0.0.1/v1",
        tls_mode="pinned",
        ca_file_env="SELECTED_TLS_CA",
        certificate_sha256_env="SELECTED_TLS_PIN",
    )
    with pytest.raises(BackendError, match=code):
        resolve_endpoint(selected, "selected")


def test_context_builder_rejects_unresolved_pin_or_failed_optional_insecure_gate():
    endpoint = ResolvedEndpoint("synthetic", "https://127.0.0.1/v1", None, "local", 1)
    with pytest.raises(BackendError, match="invalid_certificate_pin"):
        endpoint_ssl_context(replace(endpoint, tls_mode="pinned"))
    with pytest.raises(BackendError, match="insecure_tls_consent_required"):
        endpoint_ssl_context(replace(endpoint, tls_mode="insecure-development", insecure_tls_consent=False))


@pytest.mark.parametrize("options", [{"ca_file": Path("/synthetic/ca.pem")}, {"certificate_sha256": "0" * 64}])
def test_context_builder_rejects_insecure_custom_trust_conflicts(options):
    endpoint = ResolvedEndpoint("synthetic", "https://127.0.0.1/v1", None, "local", 1)
    with pytest.raises(BackendError, match="invalid_tls_configuration"):
        endpoint_ssl_context(replace(endpoint, tls_mode="insecure-development", **options))


def test_context_builder_rejects_insecure_plain_http():
    endpoint = ResolvedEndpoint("synthetic", "http://127.0.0.1/v1", None, "local", 1)
    with pytest.raises(BackendError, match="invalid_endpoint"):
        endpoint_ssl_context(replace(endpoint, tls_mode="insecure-development"))


@pytest.mark.asyncio
@pytest.mark.parametrize("option", [{"verify_ssl": False}, {"tls_mode": "insecure-development"}])
async def test_standalone_explicit_insecure_option_works_on_loopback_without_extra_environment(tmp_path, option):
    cert = certificate(tmp_path, hostname="127.0.0.2", expired=True)
    async with https_server(cert) as (url, requests):
        data = config(url).model_dump()
        # The private operator file contains only the chosen option. No
        # secondary consent/trust field or environment reference is supplied.
        data["endpoints"]["selected"] = {"provider": "synthetic", "base_url": url, **option}
        path = tmp_path / "operator.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        selected = load_config(path)
        assert selected.endpoints["selected"].insecure_tls_consent_env is None
        assert resolve_endpoint(selected, "selected").insecure_tls_consent is None
        with pytest.warns(RuntimeWarning, match="Insecure development TLS") as recorded:
            assert (await ask(selected, "selected", "synthetic"))["result"] == "synthetic TLS success"
        assert url not in str(recorded[0].message)
        with pytest.raises(BackendError, match="backend_unreachable"):
            await ask(config(url), "selected", "synthetic")
        assert len(requests) == 1


@pytest.mark.asyncio
async def test_optional_insecure_environment_gate_is_enforced_when_configured(tmp_path, monkeypatch):
    cert = certificate(tmp_path, hostname="127.0.0.2", expired=True)
    async with https_server(cert) as (url, requests):
        selected = config(url, verify_ssl=False, insecure_tls_consent_env="SELECTED_DEV_TLS_CONSENT")
        assert selected.endpoints["selected"].tls_mode == "insecure-development"
        for value in (None, "false", "TRUE", "1"):
            if value is None:
                monkeypatch.delenv("SELECTED_DEV_TLS_CONSENT", raising=False)
            else:
                monkeypatch.setenv("SELECTED_DEV_TLS_CONSENT", value)
            with pytest.raises(BackendError, match="insecure_tls_consent_required"):
                await ask(selected, "selected", "synthetic")
        assert requests == []
        monkeypatch.setenv("SELECTED_DEV_TLS_CONSENT", "true")
        with pytest.warns(RuntimeWarning, match="Insecure development TLS") as recorded:
            assert (await ask(selected, "selected", "synthetic"))["result"] == "synthetic TLS success"
        assert url not in str(recorded[0].message)
        with pytest.raises(BackendError, match="backend_unreachable"):
            await ask(config(url), "selected", "synthetic")
        assert len(requests) == 1


@pytest.mark.skipif(sys.platform == "win32", reason="Host relay requires Unix sockets")
@pytest.mark.asyncio
@pytest.mark.parametrize("extra_gate", [False, True])
async def test_insecure_host_relay_honors_explicit_mode_and_optional_gate(tmp_path, monkeypatch, extra_gate):
    cert = certificate(tmp_path, hostname="127.0.0.2", expired=True)
    monkeypatch.setenv("SELECTED_DEV_TLS_CONSENT", "true")
    async with https_server(cert) as (url, requests):
        options = {"tls_mode": "insecure-development"}
        if extra_gate:
            options["insecure_tls_consent_env"] = "SELECTED_DEV_TLS_CONSENT"
        endpoint = resolve_endpoint(config(url, **options), "selected")
        with pytest.warns(RuntimeWarning, match="Insecure development TLS"):
            assert b"200 OK" in await relay_response(endpoint, tmp_path)
        assert await relay_response(resolve_endpoint(config(url), "selected"), tmp_path) == b""
        assert len(requests) == 1
