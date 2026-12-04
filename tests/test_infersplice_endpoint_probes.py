"""Endpoint catalogs remain bounded, scoped and distinct from verified inference."""

import asyncio
import json

import httpx
import pytest

from frontierease import endpoint_probes
from frontierease.config import AppConfig
from frontierease.diagnostics import capture_timeouts
from frontierease.errors import BackendError

_CLIENT = httpx.AsyncClient


def config(*, external=False, total=2, endpoint_extra=None):
    endpoint = {
        "provider": "test",
        "base_url": "https://synthetic.example/v1" if external else "http://127.0.0.1:8000/v1",
        "locality": "external" if external else "local",
        "timeout_seconds": total,
        **(endpoint_extra or {}),
    }
    return AppConfig.model_validate(
        {
            "timeout_seconds": total,
            "providers": {"test": {}},
            "endpoints": {
                "first": endpoint,
                "second": {**endpoint, "base_url": "http://127.0.0.1:9000/v1", "locality": "local"},
            },
            "models": {
                "configured": {"provider": "test", "endpoint": "first", "name": "namespace/served:one"},
                "missing": {"provider": "test", "endpoint": "first", "name": "not-listed"},
                "unresolved": {"provider": "test", "endpoint": "first", "name": "${PROBE_SYNTHETIC_MODEL}"},
                "other": {"provider": "test", "endpoint": "second", "name": "other"},
            },
        }
    )


def transport(monkeypatch, handler):
    options = []

    def client(**kwargs):
        options.append(kwargs.copy())
        return _CLIENT(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(endpoint_probes.httpx, "AsyncClient", client)
    return options


async def test_catalog_matches_only_configured_route_and_preserves_evidence(monkeypatch):
    requests = []
    response = {
        "data": [
            {
                "id": "namespace/served:one",
                "capabilities": {
                    "streaming": True,
                    "tool_calling": False,
                    "reasoning": {"status": "supported", "evidence": "verified", "evidence_ref": "untrusted"},
                },
                "context_window": 32768,
                "max_output_tokens": 512,
                "private-extra": "never expose",
            }
        ],
        "capabilities": {"token_usage": "supported"},
        "private-extra": "never expose",
    }

    def handler(request):
        requests.append(request)
        assert request.method == "GET" and str(request.url) == "http://127.0.0.1:8000/v1/models"
        assert "authorization" not in request.headers and not request.content
        return httpx.Response(200, json=response)

    monkeypatch.delenv("PROBE_SYNTHETIC_MODEL", raising=False)
    monkeypatch.setenv("ALL_PROXY", "http://sensitive-invalid-proxy")
    options = transport(monkeypatch, handler)
    cfg = config()
    before = cfg.model_dump()
    with capture_timeouts() as trace:
        result = await endpoint_probes.probe_endpoint(cfg, "first")
    assert result["availability"] == "reachable" and result["provider"] == "test"
    assert result["configured_models"] == [
        {"id": "configured", "served_model": "namespace/served:one", "status": "available"},
        {"id": "missing", "served_model": "not-listed", "status": "not_listed"},
        {"id": "unresolved", "status": "unresolved"},
    ]
    model = result["models"][0]
    assert model["capabilities"]["streaming"]["status"] == "supported"
    assert model["capabilities"]["reasoning"]["evidence"] == "backend_reported"
    assert model["capabilities"]["tool_calling"]["status"] == "unsupported"
    assert model["capabilities"]["vision"]["status"] == "unknown"
    assert model["context_window"] == {"value": 32768, "evidence": "backend_reported"}
    assert result["metrics"]["backend_roundtrip_ms"] >= 0
    assert "never expose" not in json.dumps(result)
    assert options[0]["trust_env"] is False and options[0]["follow_redirects"] is False
    assert cfg.model_dump() == before and len(requests) == 1
    assert (trace.http_attempts, trace.http_headers, trace.http_completed) == (0, 0, 0)


async def test_discovery_does_not_infer_capabilities_or_limits_from_name(monkeypatch):
    transport(
        monkeypatch,
        lambda _: httpx.Response(
            200, json={"data": [{"id": "tools-thinking-1m", "context_window": True, "max_output_tokens": -1}]}
        ),
    )
    result = await endpoint_probes.probe_endpoint(config(), "first")
    model = result["models"][0]
    assert all(cap["status"] == "unknown" and cap["evidence"] == "unknown" for cap in model["capabilities"].values())
    assert set(model) == {"id", "capabilities"}


async def test_catalog_explicit_capability_list_is_backend_reported(monkeypatch):
    transport(
        monkeypatch,
        lambda _: httpx.Response(200, json={"data": [{"id": "fixture", "capabilities": ["streaming", "arbitrary"]}]}),
    )
    result = await endpoint_probes.probe_endpoint(config(), "first")
    assert result["models"][0]["capabilities"]["streaming"]["evidence"] == "backend_reported"
    assert "arbitrary" not in result["models"][0]["capabilities"]


async def test_external_consent_and_optional_auth_are_scoped(monkeypatch):
    requests = []

    def handler(request):
        requests.append(request)
        assert request.headers["authorization"] == "Bearer synthetic-selected-key"
        return httpx.Response(200, json={"data": []})

    transport(monkeypatch, handler)
    cfg = config(external=True, endpoint_extra={"api_key_env": "PROBE_SYNTHETIC_KEY"})
    monkeypatch.setenv("PROBE_SYNTHETIC_KEY", "synthetic-selected-key")
    with pytest.raises(BackendError, match="external_permission_required"):
        await endpoint_probes.probe_endpoint(cfg, "first")
    assert not requests
    assert (await endpoint_probes.probe_endpoint(cfg, "first", allow_external=True))["ok"]
    assert len(requests) == 1


@pytest.mark.parametrize(
    "status,code",
    [
        (301, "redirect_rejected"),
        (401, "authentication_failed"),
        (403, "authentication_failed"),
        (429, "rate_limited"),
        (500, "backend_http_error"),
    ],
)
async def test_http_failures_never_expose_response_or_redirect(monkeypatch, status, code):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(
            status, content=b"sensitive-server-error", headers={"Location": "https://unselected.example/v1/models"}
        )

    transport(monkeypatch, handler)
    with pytest.raises(BackendError, match=f"^{code}$") as caught:
        await endpoint_probes.probe_endpoint(config(), "first")
    assert len(requests) == 1 and "sensitive" not in str(caught.value)
    assert caught.value.metrics.backend_roundtrip_ms >= 0


@pytest.mark.parametrize(
    "catalog",
    [
        [],
        {},
        {"data": {}},
        {"data": [None]},
        {"data": [{"id": "x\nsecret"}]},
        {"data": [{"id": "${SECRET}"}]},
        {"data": [{"id": "duplicate"}, {"id": "duplicate"}]},
        {"data": [{"id": "x" * 257}]},
        {"data": [{"id": str(i)} for i in range(257)]},
    ],
)
async def test_malformed_or_ambiguous_catalog_is_rejected(monkeypatch, catalog):
    transport(monkeypatch, lambda _: httpx.Response(200, json=catalog))
    with pytest.raises(BackendError, match="^invalid_response$"):
        await endpoint_probes.probe_endpoint(config(), "first")


async def test_response_byte_limit_is_enforced_before_parsing(monkeypatch):
    monkeypatch.setattr(endpoint_probes, "_MAX_CATALOG_BYTES", 16)
    transport(monkeypatch, lambda _: httpx.Response(200, content=b"x" * 17))
    with pytest.raises(BackendError, match="^response_too_large$"):
        await endpoint_probes.probe_endpoint(config(), "first")


@pytest.mark.parametrize(
    "error,code,phase",
    [
        (httpx.ConnectTimeout, "connect_timeout", "connect"),
        (httpx.ReadTimeout, "read_timeout", "read"),
        (httpx.WriteTimeout, "inactivity_timeout", "inactivity"),
        (httpx.ConnectError, "backend_unreachable", None),
    ],
)
async def test_transport_failure_has_redacted_code_and_observed_phase(monkeypatch, error, code, phase):
    def handler(request):
        raise error("sensitive-route-and-key", request=request)

    transport(monkeypatch, handler)
    with capture_timeouts() as trace, pytest.raises(BackendError, match=f"^{code}$"):
        await endpoint_probes.probe_endpoint(config(), "first")
    assert [event.phase for event in trace.events] == ([phase] if phase else [])


async def test_total_catalog_deadline_records_one_timer(monkeypatch):
    async def handler(_):
        await asyncio.sleep(10)
        return httpx.Response(200, json={"data": []})

    transport(monkeypatch, handler)
    with capture_timeouts() as trace, pytest.raises(BackendError, match="^task_timeout$"):
        await endpoint_probes.probe_endpoint(config(total=0.01), "first")
    assert len(trace.events) == 1 and trace.events[0].phase == "task"


async def test_probe_preserves_secure_tls_context_for_selected_endpoint(monkeypatch):
    marker = object()
    cfg = config(external=True)
    seen = []

    def tls(endpoint):
        seen.append(endpoint)
        return marker

    monkeypatch.setattr(endpoint_probes, "endpoint_ssl_context", tls)
    options = transport(monkeypatch, lambda _: httpx.Response(200, json={"data": []}))
    # The mock factory needs a real SSL argument for HTTPX after recording the marker.
    original = endpoint_probes.httpx.AsyncClient

    def factory(**kwargs):
        assert kwargs["verify"] is marker
        return original(**{**kwargs, "verify": True})

    monkeypatch.setattr(endpoint_probes.httpx, "AsyncClient", factory)
    assert (await endpoint_probes.probe_endpoint(cfg, "first", allow_external=True))["ok"]
    assert len(seen) == 1 and seen[0].tls_mode == "verify"
    assert len(options) == 1
