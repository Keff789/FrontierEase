"""Per-endpoint TLS policy; no environment trust overrides or automatic fallback."""

from __future__ import annotations

import hashlib
import hmac
import re
import ssl
import warnings

import httpx

from .config import ResolvedEndpoint
from .errors import BackendError


def _check_peer_pin(certificate: bytes | None, expected: str) -> None:
    if not certificate or not hmac.compare_digest(hashlib.sha256(certificate).hexdigest(), expected):
        raise ssl.SSLCertVerificationError("certificate_pin_mismatch")


def _pin_handshake(context: ssl.SSLContext, expected: str) -> None:
    """Check the actual peer before a TLS connection can send application data.

    HTTPX/AnyIO and asyncio use SSLObject with memory BIOs. SSLSocket covers
    synchronous users of this same context. Checking only the PEM on disk, or
    making a separate preflight connection, would leave the real request unpinned.
    """

    class PinnedSSLObject(ssl.SSLObject):
        def do_handshake(self) -> None:
            super().do_handshake()
            _check_peer_pin(self.getpeercert(binary_form=True), expected)

    class PinnedSSLSocket(ssl.SSLSocket):
        def do_handshake(self, block: bool = False) -> None:
            super().do_handshake(block=block)
            _check_peer_pin(self.getpeercert(binary_form=True), expected)

    context.sslobject_class = PinnedSSLObject
    context.sslsocket_class = PinnedSSLSocket


def endpoint_ssl_context(endpoint: ResolvedEndpoint) -> ssl.SSLContext:
    """Build fresh trust for exactly the selected route; never modify globals.

    A custom PEM replaces default roots for this route. Pinning additionally
    checks the actual leaf while retaining certificate name/date verification.
    Insecure development is explicitly selected per endpoint. An additional
    environment gate is enforced only when the operator configured one.
    """
    if not endpoint.base_url.startswith("https://") and (
        endpoint.tls_mode != "verify" or endpoint.ca_file is not None or endpoint.certificate_sha256 is not None
    ):
        raise BackendError("invalid_endpoint")
    if endpoint.tls_mode == "insecure-development":
        if endpoint.ca_file is not None or endpoint.certificate_sha256 is not None:
            raise BackendError("invalid_tls_configuration")
        if endpoint.insecure_tls_consent is False:
            raise BackendError("insecure_tls_consent_required")
        warnings.warn(
            "Insecure development TLS is enabled for the selected endpoint; certificate verification is disabled.",
            RuntimeWarning,
            stacklevel=2,
        )
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        return context
    pin = endpoint.certificate_sha256
    if endpoint.tls_mode == "pinned" and (
        endpoint.ca_file is None or pin is None or not re.fullmatch(r"[a-f0-9]{64}", pin)
    ):
        raise BackendError("invalid_certificate_pin")
    try:
        # HTTPX's default uses certifi, explicitly excluding SSL_CERT_FILE/DIR.
        context = (
            ssl.create_default_context(cafile=str(endpoint.ca_file))
            if endpoint.ca_file is not None
            else httpx.create_ssl_context(trust_env=False)
        )
    except (OSError, ValueError):
        raise BackendError("invalid_ca_file") from None
    if endpoint.tls_mode == "pinned" and pin is not None:
        # A supplied leaf may be issued by a CA absent from the default store.
        # Trust stops at the supplied PEM and the actual leaf must match its pin.
        context.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
        _pin_handshake(context, pin)
    return context
