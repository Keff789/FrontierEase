"""Independent SSE wire fixtures exercise generic direct inference with no sockets."""

import asyncio
import json

import httpx
import pytest

from infersplice import api
from infersplice.config import AppConfig
from infersplice.diagnostics import capture_timeouts
from infersplice.errors import BackendError

_REAL_CLIENT = httpx.AsyncClient


class WireBody(httpx.AsyncByteStream):
    def __init__(self, chunks, *, delay=0):
        self.chunks = chunks
        self.delay = delay
        self.closed = False

    async def __aiter__(self):
        for chunk in self.chunks:
            if self.delay:
                await asyncio.sleep(self.delay)
            yield chunk

    async def aclose(self):
        self.closed = True


def config(**model_overrides):
    return AppConfig.model_validate(
        {
            "providers": {"local": {}},
            "endpoints": {"chosen": {"provider": "local", "base_url": "http://127.0.0.1:8000/v1"}},
            "models": {
                "model": {
                    "name": "operator-model",
                    "provider": "local",
                    "endpoint": "chosen",
                    **model_overrides,
                }
            },
        }
    )


def event(delta=None, *, finish=None, index=0, usage=None):
    body = {"choices": [{"index": index, "delta": delta or {}, "finish_reason": finish}]}
    if usage is not None:
        body["usage"] = usage
    return "data: " + json.dumps(body, ensure_ascii=False) + "\r\n\r\n"


def install(monkeypatch, stream, *, content_type="text/event-stream", check=None):
    def respond(request):
        if check:
            check(json.loads(request.content))
        return httpx.Response(200, headers={"Content-Type": content_type}, stream=stream)

    def factory(**kwargs):
        assert kwargs["trust_env"] is False and kwargs["follow_redirects"] is False
        return _REAL_CLIENT(transport=httpx.MockTransport(respond), **kwargs)

    monkeypatch.setattr(api.httpx, "AsyncClient", factory)


async def test_streamed_utf8_and_reasoning_are_separate_from_final_answer(monkeypatch):
    usage = {
        "prompt_tokens": 9,
        "completion_tokens": 4,
        "total_tokens": 13,
        "completion_tokens_details": {"reasoning_tokens": 2},
    }
    wire = (
        ": keepalive\r\n\r\n"
        + event({"role": "assistant", "reasoning_content": "synthetic private trace"})
        + event({"thinking": "synthetic hidden phase"})
        + event({"content": "Grüße "})
        + event({"content": "from the fixture"})
        + event(finish="stop")
        + "data: "
        + json.dumps({"choices": [], "usage": usage})
        + "\r\n\r\n"
        + "data: [DONE]\r\n\r\n"
    ).encode()
    body = WireBody([wire[i : i + 1] for i in range(len(wire))])

    def payload(value):
        assert value["stream"] is True
        assert value["stream_options"] == {"include_usage": True}
        assert value["thinking"] == {"type": "enabled"}
        assert value["model"] == "operator-model"

    install(monkeypatch, body, check=payload)
    with capture_timeouts() as trace:
        result = await api.ask(config(thinking="enabled", stream_include_usage=True), "model", "synthetic", stream=True)
    assert result["result"] == "Grüße from the fixture"
    assert "private trace" not in repr(result) and "hidden phase" not in repr(result)
    assert {k: result["metrics"][k] for k in ("input_tokens", "output_tokens", "total_tokens", "reasoning_tokens")} == {
        "input_tokens": 9,
        "output_tokens": 4,
        "total_tokens": 13,
        "reasoning_tokens": 2,
    }
    assert (trace.http_attempts, trace.http_headers, trace.http_completed) == (1, 1, 1)
    assert body.closed


@pytest.mark.parametrize(
    "wire,code",
    [
        (event({"content": "partial"}) + event(finish="length") + "data: [DONE]\n\n", "response_truncated"),
        (event({"content": "partial"}) + event(finish="stop"), "response_truncated"),
        (event({"content": "partial"}) + "data: [DONE]\n\n", "response_truncated"),
        (event({"reasoning_content": "trace only"}) + event(finish="stop") + "data: [DONE]\n\n", "empty_answer"),
        (
            event({"tool_calls": [{"index": 0, "id": "fixture", "function": {"name": "x"}}]})
            + event(finish="tool_calls")
            + "data: [DONE]\n\n",
            "unexpected_tool_call",
        ),
        (event({"content": "filtered"}) + event(finish="content_filter") + "data: [DONE]\n\n", "response_filtered"),
        ("data: {invalid}\n\n", "invalid_response"),
        ('data: {"error": {"message": "private detail"}}\n\n', "invalid_response"),
        (event({"content": ["bad"]}), "invalid_response"),
        (event({"content": "ok"}, finish="stop") + event({"content": "late"}) + "data: [DONE]\n\n", "invalid_response"),
    ],
)
async def test_failed_or_incomplete_stream_never_returns_partial_text(monkeypatch, wire, code):
    body = WireBody([wire.encode()])
    install(monkeypatch, body)
    with pytest.raises(BackendError, match="^" + code + "$") as caught:
        await api.ask(config(), "model", "synthetic", stream=True)
    assert caught.value.metrics.backend_roundtrip_ms >= 0
    assert body.closed


async def test_streamed_failure_preserves_reported_usage(monkeypatch):
    wire = (
        event({"content": "unfinished"}) + event(finish="length", usage={"completion_tokens": 12}) + "data: [DONE]\n\n"
    )
    install(monkeypatch, WireBody([wire.encode()]))
    with pytest.raises(BackendError, match="response_truncated") as error:
        await api.ask(config(), "model", "synthetic", stream=True)
    assert error.value.metrics.output_tokens == 12


async def test_streamed_primary_index_is_independent_of_alternative_order(monkeypatch):
    wire = event({"content": "alternate"}, index=1) + event({"content": "primary"}, finish="stop") + "data: [DONE]"
    install(monkeypatch, WireBody([wire.encode()]))
    assert (await api.ask(config(), "model", "synthetic", stream=True))["result"] == "primary"


@pytest.mark.parametrize("wire", [b"data: \xff\n\n", b"data: \xe2"])
async def test_streamed_invalid_utf8_fails_redacted(monkeypatch, wire):
    install(monkeypatch, WireBody([wire]))
    with pytest.raises(BackendError, match="invalid_response"):
        await api.ask(config(), "model", "synthetic", stream=True)


async def test_reasoning_bytes_count_toward_stream_response_budget(monkeypatch):
    monkeypatch.setattr(api, "_MAX_RESPONSE_BYTES", 128)
    install(monkeypatch, WireBody([event({"reasoning_content": "x" * 256}).encode()]))
    with pytest.raises(BackendError, match="response_too_large"):
        await api.ask(config(), "model", "synthetic", stream=True)


async def test_stream_uses_inactivity_limit_and_closes_without_output(monkeypatch):
    body = WireBody([event({"content": "late"}, finish="stop").encode()], delay=0.1)
    install(monkeypatch, body)
    cfg = config()
    endpoint = cfg.endpoints["chosen"].model_copy(
        update={"read_timeout_seconds": 1.0, "inactivity_timeout_seconds": 0.02}
    )
    cfg = cfg.model_copy(update={"endpoints": {"chosen": endpoint}})
    with capture_timeouts() as trace, pytest.raises(BackendError, match="inactivity_timeout"):
        await api.ask(cfg, "model", "synthetic", stream=True)
    assert len(trace.events) == 1 and trace.events[0].phase == "inactivity"
    assert body.closed


async def test_stream_rejects_non_sse_response(monkeypatch):
    install(monkeypatch, WireBody([b"{}"]), content_type="application/json")
    with pytest.raises(BackendError, match="invalid_response"):
        await api.ask(config(), "model", "synthetic", stream=True)


async def test_non_streaming_preserves_private_reasoning_and_opt_in_thinking(monkeypatch):
    body = WireBody(
        [
            json.dumps(
                {"choices": [{"message": {"content": "answer", "thinking": "private"}, "finish_reason": "stop"}]}
            ).encode()
        ]
    )

    def payload(value):
        assert value["thinking"] == {"type": "disabled"}
        assert value["stream"] is False

    install(monkeypatch, body, content_type="application/json", check=payload)
    result = await api.ask(config(thinking="disabled"), "model", "synthetic")
    assert result["result"] == "answer" and "private" not in repr(result)


async def test_consultation_cancelled_as_backend_finishes_has_no_success_reply(monkeypatch):
    async def completing_request(_endpoint, _payload):
        await asyncio.sleep(0)
        caller.cancel()
        return {"choices": [{"message": {"content": "Fixture"}, "finish_reason": "stop"}]}

    monkeypatch.setattr(api, "_request", completing_request)
    caller = asyncio.create_task(api.ask(config(), "model", "Synthetic", stream=True))
    with pytest.raises(asyncio.CancelledError):
        await caller
