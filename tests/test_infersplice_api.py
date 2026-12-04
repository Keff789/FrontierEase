"""No sockets: requests are inspected with HTTPX's in-memory transport."""

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from infersplice.api import ask
from infersplice.config import AppConfig
from infersplice.diagnostics import capture_timeouts
from infersplice.errors import BackendError

_ASYNC_CLIENT = httpx.AsyncClient


def config(*, external=False, timeout=1.0, max_parallel=2):
    return AppConfig.model_validate(
        {
            "providers": {"test": {}},
            "endpoints": {
                "endpoint": {
                    "provider": "test",
                    "base_url": "https://api.test/v1" if external else "http://127.0.0.1:8000/v1",
                    "locality": "external" if external else "local",
                    "timeout_seconds": timeout,
                    "max_parallel": max_parallel,
                }
            },
            "models": {
                "test-model": {
                    "name": "served-model",
                    "provider": "test",
                    "endpoint": "endpoint",
                    "max_output_tokens": 32,
                }
            },
        }
    )


def install_transport(monkeypatch, handler):
    options = []

    def factory(**kwargs):
        options.append(kwargs.copy())
        assert kwargs["trust_env"] is False
        assert kwargs["follow_redirects"] is False
        return _ASYNC_CLIENT(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr("infersplice.api.httpx.AsyncClient", factory)
    return options


@pytest.mark.asyncio
async def test_local_ask_reuses_one_authoritative_route(monkeypatch):
    requests = []

    def handler(request):
        requests.append(request)
        body = json.loads(request.content)
        assert body == {
            "model": "served-model",
            "messages": [{"role": "user", "content": "synthetic question"}],
            "max_tokens": 32,
            "stream": False,
        }
        assert "authorization" not in request.headers
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "synthetic answer"}}],
                "usage": {
                    "prompt_tokens": 4,
                    "completion_tokens": 3,
                    "total_tokens": 7,
                    "completion_tokens_details": {"reasoning_tokens": 1},
                },
            },
        )

    monkeypatch.setenv("HTTP_PROXY", "http://forbidden.test")
    monkeypatch.setenv("OPENAI_API_KEY", "unrelated-credential")
    install_transport(monkeypatch, handler)
    with capture_timeouts() as observed:
        result = await ask(config(), "test-model", "synthetic question")
    assert (observed.http_attempts, observed.http_headers, observed.http_completed) == (1, 1, 1)
    assert result["result"] == "synthetic answer"
    assert result["metrics"]["input_tokens"] == 4
    assert result["metrics"]["reasoning_tokens"] == 1
    assert str(requests[0].url) == "http://127.0.0.1:8000/v1/chat/completions"
    assert len(requests) == 1


@pytest.mark.asyncio
async def test_external_requires_per_call_permission(monkeypatch):
    requests = []
    install_transport(
        monkeypatch,
        lambda request: (
            requests.append(request) or httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})
        ),
    )
    with pytest.raises(BackendError, match="external_permission_required"):
        await ask(config(external=True), "test-model", "synthetic")
    assert requests == []
    assert (await ask(config(external=True), "test-model", "synthetic", allow_external=True))["result"] == "ok"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,code",
    [
        (302, "redirect_rejected"),
        (307, "redirect_rejected"),
        (401, "authentication_failed"),
        (403, "authentication_failed"),
        (429, "rate_limited"),
        (500, "backend_http_error"),
    ],
)
async def test_http_errors_redacted_and_no_retry_or_fallback(monkeypatch, status, code):
    requests = []
    install_transport(
        monkeypatch,
        lambda request: (
            requests.append(request)
            or httpx.Response(
                status, headers={"Location": "https://forbidden.test/secret"}, text="sensitive server response"
            )
        ),
    )
    with pytest.raises(BackendError) as raised:
        await ask(config(), "test-model", "private prompt")
    assert raised.value.code == code
    assert "sensitive" not in str(raised.value)
    assert "private prompt" not in str(raised.value)
    assert raised.value.metrics.backend_roundtrip_ms >= 0
    assert raised.value.metrics.input_tokens is None
    assert raised.value.metrics.output_tokens is None
    assert len(requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "data", [[], {}, {"choices": []}, {"choices": [{"message": {"content": None}}]}, {"choices": "invalid"}]
)
async def test_malformed_api_response_is_controlled(monkeypatch, data):
    install_transport(monkeypatch, lambda request: httpx.Response(200, json=data))
    with pytest.raises(BackendError, match="invalid_response"):
        await ask(config(), "test-model", "synthetic")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "choice,code",
    [
        ({"message": {"content": None}}, "invalid_response"),
        ({"message": {"content": "synthetic fragment"}, "finish_reason": "length"}, "response_truncated"),
        ({"message": {"content": " "}}, "empty_answer"),
        ({"message": {"content": "synthetic fragment"}, "finish_reason": "tool_calls"}, "unexpected_tool_call"),
    ],
)
async def test_failed_completions_preserve_usage_and_elapsed_time_without_content(monkeypatch, choice, code):
    clock = iter((10.0, 10.125))
    monkeypatch.setattr("infersplice.api.time", SimpleNamespace(perf_counter=lambda: next(clock)))
    install_transport(
        monkeypatch,
        lambda request: httpx.Response(
            200,
            json={
                "choices": [choice],
                "usage": {
                    "prompt_tokens": 8,
                    "completion_tokens": 5,
                    "total_tokens": 13,
                    "completion_tokens_details": {"reasoning_tokens": 2},
                    "prompt_tokens_details": {"cached_tokens": 3},
                    "source": "synthetic-usage-content-marker",
                },
            },
        ),
    )
    with pytest.raises(BackendError) as raised:
        await ask(config(), "test-model", "synthetic-input-marker")
    assert raised.value.code == code
    metrics = raised.value.metrics
    assert metrics.input_tokens == 8
    assert metrics.output_tokens == 5
    assert metrics.total_tokens == 13
    assert metrics.reasoning_tokens == 2
    assert metrics.cache_read_tokens == 3
    assert metrics.backend_roundtrip_ms == 125.0
    assert metrics.cost_usd is None
    assert str(raised.value) == code
    assert "synthetic" not in repr(raised.value)
    assert "synthetic" not in repr(metrics)


@pytest.mark.asyncio
async def test_failed_completion_discards_invalid_usage_and_preserves_known_zero(monkeypatch):
    install_transport(
        monkeypatch,
        lambda request: httpx.Response(
            200,
            json={
                "choices": [],
                "usage": {
                    "prompt_tokens": True,
                    "completion_tokens": -1,
                    "total_tokens": 2**63,
                    "completion_tokens_details": {"reasoning_tokens": "synthetic-marker"},
                    "prompt_tokens_details": {"cached_tokens": 0},
                },
            },
        ),
    )
    with pytest.raises(BackendError, match="invalid_response") as raised:
        await ask(config(), "test-model", "synthetic")
    metrics = raised.value.metrics
    assert metrics.input_tokens is None
    assert metrics.output_tokens is None
    assert metrics.total_tokens is None
    assert metrics.reasoning_tokens is None
    assert metrics.cache_read_tokens == 0
    assert metrics.backend_roundtrip_ms >= 0


@pytest.mark.asyncio
async def test_invalid_json_and_oversized_response(monkeypatch):
    install_transport(monkeypatch, lambda request: httpx.Response(200, text="not-json secret"))
    with pytest.raises(BackendError, match="invalid_response") as raised:
        await ask(config(), "test-model", "synthetic")
    assert raised.value.metrics.backend_roundtrip_ms >= 0
    assert raised.value.metrics.input_tokens is None
    monkeypatch.setattr("infersplice.api._MAX_RESPONSE_BYTES", 16)
    install_transport(monkeypatch, lambda request: httpx.Response(200, content=b"x" * 32))
    with pytest.raises(BackendError, match="response_too_large") as raised:
        await ask(config(), "test-model", "synthetic")
    assert raised.value.metrics.backend_roundtrip_ms >= 0
    assert raised.value.metrics.output_tokens is None


@pytest.mark.asyncio
async def test_whole_request_deadline_and_transport_error(monkeypatch):
    async def slow(request):
        await asyncio.sleep(0.1)
        return httpx.Response(200, json={"choices": [{"message": {"content": "late"}}]})

    install_transport(monkeypatch, slow)
    with pytest.raises(BackendError, match="task_timeout"):
        await ask(config(timeout=0.01), "test-model", "synthetic")

    def unreachable(request):
        raise httpx.ConnectError("sensitive URL and prompt", request=request)

    install_transport(monkeypatch, unreachable)
    with pytest.raises(BackendError, match="backend_unreachable"):
        await ask(config(), "test-model", "synthetic")


@pytest.mark.asyncio
async def test_cancellation_propagates(monkeypatch):
    started = asyncio.Event()

    async def waiting(request):
        started.set()
        await asyncio.Event().wait()

    install_transport(monkeypatch, waiting)
    pending = asyncio.create_task(ask(config(), "test-model", "synthetic"))
    await started.wait()
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending


@pytest.mark.asyncio
async def test_empty_usage_does_not_invent_token_or_cost_metrics(monkeypatch):
    install_transport(
        monkeypatch,
        lambda request: httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "ok"}}],
                "usage": {"prompt_tokens": True, "completion_tokens": -1},
            },
        ),
    )
    result = await ask(config(), "test-model", "synthetic")
    assert set(result["metrics"]) == {"backend_roundtrip_ms"}


@pytest.mark.asyncio
async def test_selected_key_and_signed_64bit_usage_bounds(monkeypatch):
    data = config().model_dump()
    data["endpoints"]["endpoint"]["api_key_env"] = "SYNTHETIC_SELECTED_KEY"
    monkeypatch.setenv("SYNTHETIC_SELECTED_KEY", "selected-key")

    def handler(request):
        assert request.headers["authorization"] == "Bearer selected-key"
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "ok"}}],
                "usage": {"prompt_tokens": 9_223_372_036_854_775_807, "completion_tokens": 9_223_372_036_854_775_808},
            },
        )

    install_transport(monkeypatch, handler)
    result = await ask(AppConfig.model_validate(data), "test-model", "synthetic")
    assert result["metrics"]["input_tokens"] == 9_223_372_036_854_775_807
    assert "output_tokens" not in result["metrics"]


@pytest.mark.asyncio
async def test_prompt_unknown_model_and_task_policy(monkeypatch):
    def forbidden(request):
        raise AssertionError("must not dispatch")

    install_transport(monkeypatch, forbidden)
    with pytest.raises(BackendError, match="invalid_prompt"):
        await ask(config(), "test-model", " ")
    with pytest.raises(BackendError, match="unknown_model"):
        await ask(config(), "missing", "synthetic")
    data = config().model_dump()
    data["models"]["test-model"]["allowed_tasks"] = ["delegate"]
    with pytest.raises(BackendError, match="task_not_allowed"):
        await ask(AppConfig.model_validate(data), "test-model", "synthetic")
