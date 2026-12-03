"""Deterministic capability-probe contracts; no real inference or DNS traffic."""

import asyncio
import json
import ssl
from dataclasses import replace

import httpx
import pytest

from infersplice.config import ResolvedEndpoint
from infersplice.errors import BackendError
from scripts.probe_model import MAX_RESPONSE_BYTES, ProbeSettings, _tool_call, main, prepare_probe, probe


def _settings(**changes):
    return ProbeSettings(
        ResolvedEndpoint("synthetic", "https://example.invalid/v1", "private-synthetic-key", "external", 10),
        "private-synthetic-model",
        **changes,
    )


def _config(path):
    value = {
        "providers": {"synthetic": {"protocol": "openai-compatible"}},
        "endpoints": {
            "selected": {"provider": "synthetic", "base_url": "https://example.invalid/v1", "locality": "external"}
        },
        "models": {"chosen": {"name": "private-synthetic-model", "provider": "synthetic", "endpoint": "selected"}},
    }
    path.write_text(json.dumps(value), encoding="utf-8")
    return value


def _answer(content="INFERSPLICE_PROBE_OK", **message):
    return {"choices": [{"message": {"role": "assistant", "content": content, **message}, "finish_reason": "stop"}]}


def _call(identifier="private-synthetic-call-id", arguments='{"a":17,"b":25}'):
    return {"id": identifier, "type": "function", "function": {"name": "infersplice_probe_add", "arguments": arguments}}


def test_config_requires_external_consent_and_preserves_production_validation(tmp_path):
    path = tmp_path / "operator.json"
    value = _config(path)
    with pytest.raises(BackendError, match="external_permission_required"):
        prepare_probe(path, "chosen", allow_external=False)
    settings = prepare_probe(path, "chosen", allow_external=True, timeout=9, max_output_tokens=32)
    assert settings.timeout == 9 and settings.max_output_tokens == 32
    assert "private-synthetic-model" not in repr(settings)
    value["endpoints"]["selected"].update(locality="local", base_url="http://127.0.0.1:1234/v1")
    path.write_text(json.dumps(value), encoding="utf-8")
    with pytest.raises(BackendError, match="external_https_endpoint_required"):
        prepare_probe(path, "chosen", allow_external=True)


@pytest.mark.parametrize("limits", [{"timeout": float("nan")}, {"timeout": 121}, {"max_output_tokens": 513}])
def test_probe_limits_are_bounded(tmp_path, limits):
    path = tmp_path / "operator.json"
    _config(path)
    with pytest.raises(BackendError, match="invalid_probe_limits"):
        prepare_probe(path, "chosen", allow_external=True, **limits)


@pytest.mark.asyncio
async def test_all_capabilities_and_tool_result_correlation_without_output_disclosure():
    requests = []

    def endpoint(request):
        body = json.loads(request.content)
        requests.append(body)
        assert str(request.url) == "https://example.invalid/v1/chat/completions"
        assert body["max_tokens"] == 64
        if body["stream"]:
            frames = [
                {"choices": [{"delta": {"content": "INFERSPLICE_"}, "finish_reason": None}]},
                {"choices": [{"delta": {"content": "PROBE_OK"}, "finish_reason": "stop"}]},
            ]
            raw = "".join(f"data: {json.dumps(frame)}\r\n\r\n" for frame in frames) + "data: [DONE]\r\n\r\n"
            return httpx.Response(200, headers={"Content-Type": "text/event-stream; charset=utf-8"}, content=raw)
        if "tools" in body:
            return httpx.Response(200, json=_answer(None, tool_calls=[_call()]))
        if any(message["role"] == "tool" for message in body["messages"]):
            messages = body["messages"]
            assert messages[1]["tool_calls"][0]["id"] == messages[2]["tool_call_id"] == "private-synthetic-call-id"
            assert messages[2]["content"] == "42"
            return httpx.Response(200, json=_answer("42"))
        if "Compute" in body["messages"][0]["content"]:
            return httpx.Response(200, json=_answer("42", reasoning_content="private-synthetic-reasoning"))
        return httpx.Response(200, json=_answer())

    async with httpx.AsyncClient(transport=httpx.MockTransport(endpoint)) as client:
        result = await probe(_settings(), client=client)
    assert len(requests) == 5
    assert result["ok"] is True
    assert [case["status"] for case in result["cases"]] == ["observed"] * 4
    assert result["cases"][3]["continuation"]["status"] == "observed"
    encoded = json.dumps(result)
    assert "private-synthetic" not in encoded and "example.invalid" not in encoded
    assert '"arguments":' not in encoded and '"messages":' not in encoded


@pytest.mark.asyncio
async def test_explicit_unsupported_and_absent_metadata_have_distinct_statuses():
    def endpoint(request):
        body = json.loads(request.content)
        if body["stream"]:
            return httpx.Response(
                400, json={"error": {"code": "unsupported_parameter", "param": "stream", "message": "private text"}}
            )
        if "tools" in body:
            return httpx.Response(
                400, json={"error": {"code": "other_error", "param": "tools", "message": "private text"}}
            )
        return httpx.Response(200, json=_answer("42"))

    async with httpx.AsyncClient(transport=httpx.MockTransport(endpoint)) as client:
        result = await probe(_settings(), ("streaming", "reasoning", "tools"), client=client)
    assert [case["status"] for case in result["cases"]] == ["unsupported", "unobserved", "unobserved"]
    assert result["cases"][1]["reason"] == "no_reasoning_metadata"
    assert "private text" not in json.dumps(result)


@pytest.mark.parametrize(
    "arguments",
    ['{"a":17,"a":17,"b":25}', '{"a":true,"b":25}', '{"a":17,"b":26}', '{"a":17,"b":25,"extra":0}', "[]", "invalid"],
)
def test_invalid_tool_arguments_never_execute_or_continue(arguments):
    assert _tool_call({"tool_calls": [_call(arguments=arguments)]}) is None
    assert _tool_call({"tool_calls": [_call(identifier="")]}) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,body,reason",
    [
        (302, b"", "redirect_rejected"),
        (401, b"private error", "authentication_failed"),
        (200, b"x" * (MAX_RESPONSE_BYTES + 1), "response_too_large"),
    ],
)
async def test_fatal_transport_errors_are_bounded_redacted_and_stop_later_requests(status, body, reason):
    requests = []

    def endpoint(request):
        requests.append(request)
        return httpx.Response(status, headers={"Location": "https://other.invalid/private"}, content=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(endpoint)) as client:
        result = await probe(_settings(), client=client)
    assert len(requests) == 1
    assert result["cases"][0]["reason"] == reason
    assert all(case["reason"] == "not_run" for case in result["cases"][1:])
    assert result["ok"] is False and "private" not in json.dumps(result)


@pytest.mark.asyncio
async def test_total_deadline_stops_probe_without_retry():
    requests = []

    async def endpoint(request):
        requests.append(request)
        await asyncio.sleep(1)
        return httpx.Response(200, json=_answer())

    async with httpx.AsyncClient(transport=httpx.MockTransport(endpoint)) as client:
        result = await probe(_settings(timeout=0.01), client=client)
    assert len(requests) == 1 and result["cases"][0]["reason"] == "probe_timeout"
    assert result["cases"][0]["timeout_phase"] == "probe_total"
    assert result["cases"][0]["timeout_limit_seconds"] == 0.01


@pytest.mark.asyncio
async def test_phase_limits_are_selected_per_request_and_capped_by_probe_budget():
    requests = []

    def endpoint(request):
        requests.append(request)
        return httpx.Response(200, json=_answer())

    settings = _settings(timeout=2)
    settings = replace(
        settings,
        endpoint=replace(
            settings.endpoint, connect_timeout_seconds=0.5, read_timeout_seconds=3, inactivity_timeout_seconds=1.5
        ),
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(endpoint)) as client:
        result = await probe(settings, ("text",), client=client)
    assert result["cases"][0]["status"] == "observed"
    assert requests[0].extensions["timeout"] == {"connect": 0.5, "read": 2, "write": 1.5, "pool": 0.5}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error,phase",
    [
        (httpx.ConnectTimeout, "connect"),
        (httpx.PoolTimeout, "connect"),
        (httpx.ReadTimeout, "read"),
        (httpx.WriteTimeout, "inactivity"),
    ],
)
async def test_transport_timeout_phase_is_reported_without_private_error_text(error, phase):
    requests = []

    def endpoint(request):
        requests.append(request)
        raise error("PRIVATE_TRANSPORT_SENTINEL", request=request)

    settings = _settings(timeout=1)
    settings = replace(
        settings,
        endpoint=replace(
            settings.endpoint, connect_timeout_seconds=2, read_timeout_seconds=3, inactivity_timeout_seconds=4
        ),
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(endpoint)) as client:
        result = await probe(settings, client=client)
    evidence = result["cases"][0]
    assert len(requests) == 1 and evidence["reason"] == f"{phase}_timeout"
    assert evidence["timeout_phase"] == phase
    assert evidence["timeout_configured_seconds"] == {"connect": 2, "read": 3, "inactivity": 4}[phase]
    assert evidence["timeout_limit_seconds"] == 1
    assert "PRIVATE_TRANSPORT_SENTINEL" not in json.dumps(result)


class _DelayedBody(httpx.AsyncByteStream):
    def __init__(self, chunks, delay):
        self.chunks, self.delay = chunks, delay

    async def __aiter__(self):
        for chunk in self.chunks:
            await asyncio.sleep(self.delay)
            yield chunk


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["text", "streaming"])
@pytest.mark.parametrize("phase", ["read", "inactivity"])
async def test_body_no_progress_uses_configured_phase_for_json_and_sse(case, phase):
    def endpoint(request):
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream" if case == "streaming" else "application/json"},
            stream=_DelayedBody([b"private body"], 1),
        )

    settings = _settings(timeout=2)
    settings = replace(
        settings,
        endpoint=replace(
            settings.endpoint,
            read_timeout_seconds=0.01 if phase == "read" else 1,
            inactivity_timeout_seconds=0.01 if phase == "inactivity" else 1,
        ),
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(endpoint)) as client:
        result = await probe(settings, (case,), client=client)
    evidence = result["cases"][0]
    assert evidence["reason"] == f"{phase}_timeout" and evidence["timeout_phase"] == phase
    assert evidence["timeout_limit_seconds"] == evidence["timeout_configured_seconds"] == 0.01
    assert "private body" not in json.dumps(result)


@pytest.mark.asyncio
async def test_streaming_byte_progress_resets_inactivity_without_extending_total_budget():
    frame = json.dumps({"choices": [{"delta": {"content": "INFERSPLICE_PROBE_OK"}, "finish_reason": "stop"}]})
    chunks = [b": synthetic heartbeat\n\n"] * 3 + [f"data: {frame}\n\ndata: [DONE]\n\n".encode()]

    def endpoint(request):
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, stream=_DelayedBody(chunks, 0.03))

    settings = _settings(timeout=2)
    settings = replace(
        settings, endpoint=replace(settings.endpoint, read_timeout_seconds=1, inactivity_timeout_seconds=0.08)
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(endpoint)) as client:
        result = await probe(settings, ("streaming",), client=client)
        total_expired = await probe(replace(settings, timeout=0.1), ("streaming",), client=client)
    assert result["cases"][0]["status"] == "observed"
    assert result["elapsed_ms"] > 80
    assert total_expired["cases"][0]["timeout_phase"] == "probe_total"


def test_missing_configuration_is_reported_without_private_path(tmp_path, capsys):
    assert main(["--config", str(tmp_path / "private-operator.json"), "--model", "chosen", "--allow-external"]) == 1
    output = capsys.readouterr().out
    assert json.loads(output) == {"ok": False, "error": "config_not_found"}
    assert str(tmp_path) not in output


@pytest.mark.parametrize(
    "arguments",
    [
        ["--max-output-tokens", "PROBE_PRIVATE_SENTINEL"],
        ["--timeout", "PROBE_PRIVATE_SENTINEL"],
        ["--cases", "PROBE_PRIVATE_SENTINEL"],
        ["--unexpected-private-flag", "PROBE_PRIVATE_SENTINEL"],
        ["--model"],
        ["--config"],
    ],
)
def test_invalid_cli_arguments_never_echo_operator_values(arguments, capsys):
    with pytest.raises(SystemExit) as exc:
        main(["--config", "/synthetic/private-config.json", "--model", "PROBE_PRIVATE_MODEL", *arguments])
    assert exc.value.code == 2
    output = capsys.readouterr()
    assert output.out == ""
    assert json.loads(output.err) == {"ok": False, "error": "invalid_arguments"}
    assert "PROBE_PRIVATE" not in output.err and "private-config" not in output.err


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["verify", "insecure-development"])
async def test_real_client_factory_uses_only_explicit_tls_policy_for_streamed_requests(monkeypatch, mode):
    original = httpx.AsyncClient
    captured = {}
    requests = []

    def endpoint(request):
        requests.append(request)
        return httpx.Response(200, headers={"Content-Type": "application/json"}, json=_answer())

    def factory(**kwargs):
        captured.update(kwargs)
        return original(**kwargs, transport=httpx.MockTransport(endpoint))

    monkeypatch.setattr("scripts.probe_model.httpx.AsyncClient", factory)
    monkeypatch.setenv("SSL_CERT_FILE", "/synthetic/untrusted/environment.pem")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:9")
    settings = _settings()
    if mode == "insecure-development":
        settings = replace(settings, endpoint=replace(settings.endpoint, tls_mode=mode))
        with pytest.warns(RuntimeWarning, match="Insecure development TLS"):
            result = await probe(settings, ("streaming",))
    else:
        result = await probe(settings, ("streaming",))
    assert result["cases"][0]["reason"] == "non_sse_response"
    assert len(requests) == 1 and json.loads(requests[0].content)["stream"] is True
    assert captured["trust_env"] is False and captured["follow_redirects"] is False
    context = captured["verify"]
    assert isinstance(context, ssl.SSLContext)
    assert context.check_hostname is (mode == "verify")
    assert context.verify_mode == (ssl.CERT_REQUIRED if mode == "verify" else ssl.CERT_NONE)
    assert requests[0].headers["Authorization"] == "Bearer private-synthetic-key"


def test_invalid_selected_ca_is_rejected_before_probe(tmp_path, monkeypatch):
    path = tmp_path / "operator.json"
    value = _config(path)
    value["endpoints"]["selected"]["ca_file_env"] = "PROBE_TEST_CA"
    path.write_text(json.dumps(value), encoding="utf-8")
    ca_file = tmp_path / "not-a-certificate.pem"
    ca_file.write_text("synthetic invalid trust material", encoding="utf-8")
    monkeypatch.setenv("PROBE_TEST_CA", str(ca_file))
    with pytest.raises(BackendError, match="invalid_ca_file"):
        prepare_probe(path, "chosen", allow_external=True)
