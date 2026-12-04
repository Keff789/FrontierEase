"""Opt-in bounded synthetic capability probes against one configured HTTPS model."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import ssl
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NoReturn

import httpx

from frontierease.config import ResolvedEndpoint, load_config, resolve_endpoint, resolve_model_name
from frontierease.errors import BackendError
from frontierease.tls import endpoint_ssl_context

CASES = ("text", "streaming", "reasoning", "tools")
MAX_RESPONSE_BYTES = 262_144
MAX_STREAM_EVENTS = 512
MAX_STREAM_LINE_BYTES = 32_768
_TEXT_MARKER = "INFERSPLICE_PROBE_OK"
_TEXT_PROMPT = f"Reply with exactly {_TEXT_MARKER}."
_TOOL_NAME = "infersplice_probe_add"
_TOOL_PROMPT = f"Call {_TOOL_NAME} exactly once with a=17 and b=25."
_REASONING_FIELDS = ("reasoning", "reasoning_content", "reasoning_details", "thinking")
_FINISH_REASONS = {"stop", "length", "tool_calls", "function_call", "content_filter"}
_TOOL = {
    "type": "function",
    "function": {
        "name": _TOOL_NAME,
        "description": "Add two synthetic integers. No filesystem, network or other actions.",
        "parameters": {
            "type": "object",
            "properties": {"a": {"type": "integer"}, "b": {"type": "integer"}},
            "required": ["a", "b"],
            "additionalProperties": False,
        },
    },
}


class _RedactedArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        # argparse's default diagnostics repeat rejected operator values.
        self.exit(2, '{"error": "invalid_arguments", "ok": false}\n')


@dataclass(frozen=True)
class ProbeSettings:
    endpoint: ResolvedEndpoint = field(repr=False)
    model_name: str = field(repr=False)
    timeout: float = 45
    max_output_tokens: int = 64
    reasoning_effort: str | None = None
    tls_context: ssl.SSLContext | None = field(default=None, repr=False)


def prepare_probe(
    path: Path, model_id: str, *, allow_external: bool, timeout: float = 45, max_output_tokens: int = 64
) -> ProbeSettings:
    """Use the production route validator; do not discover or rewrite endpoints."""
    if not path.is_absolute():
        raise BackendError("absolute_config_required")
    if not 0 < timeout <= 120 or not 1 <= max_output_tokens <= 512:
        raise BackendError("invalid_probe_limits")
    config = load_config(path)
    model = config.models.get(model_id)
    if model is None or model.endpoint is None:
        raise BackendError("api_model_required")
    endpoint = config.endpoints[model.endpoint]
    if endpoint.locality != "external":
        raise BackendError("external_https_endpoint_required")
    if "ask" not in model.allowed_tasks:
        raise BackendError("task_not_allowed")
    resolved = resolve_endpoint(config, model_id, allow_external=allow_external)
    return ProbeSettings(
        endpoint=resolved,
        model_name=resolve_model_name(model),
        timeout=min(timeout, config.timeout_seconds, endpoint.timeout_seconds),
        max_output_tokens=min(max_output_tokens, model.max_output_tokens),
        reasoning_effort=model.reasoning_effort,
        tls_context=endpoint_ssl_context(resolved),
    )


def _result(case: str, status: str, reason: str | None = None, **evidence: Any) -> dict[str, Any]:
    return {"case": case, "status": status, **({"reason": reason} if reason else {}), **evidence}


def _phase_limits(settings: ProbeSettings) -> dict[str, float]:
    endpoint = settings.endpoint
    return {
        "connect": min(settings.timeout, endpoint.connect_timeout_seconds or endpoint.timeout_seconds),
        "read": min(settings.timeout, endpoint.read_timeout_seconds or endpoint.timeout_seconds),
        "inactivity": min(settings.timeout, endpoint.inactivity_timeout_seconds or endpoint.timeout_seconds),
    }


def _http_timeout(settings: ProbeSettings) -> httpx.Timeout:
    limits = _phase_limits(settings)
    return httpx.Timeout(
        connect=limits["connect"], read=limits["read"], write=limits["inactivity"], pool=limits["connect"]
    )


def _timeout_result(case: str, phase: str, settings: ProbeSettings) -> dict[str, Any]:
    configured = settings.timeout
    if phase != "probe_total":
        configured = getattr(settings.endpoint, f"{phase}_timeout_seconds") or settings.endpoint.timeout_seconds
    return _result(
        case,
        "error",
        "probe_timeout" if phase == "probe_total" else f"{phase}_timeout",
        timeout_phase=phase,
        timeout_configured_seconds=configured,
        timeout_limit_seconds=min(settings.timeout, configured),
    )


async def _read_bounded(response: httpx.Response, settings: ProbeSettings) -> bytes:
    chunks = []
    size = 0
    limits = _phase_limits(settings)
    phase = "read" if limits["read"] <= limits["inactivity"] else "inactivity"
    body = response.aiter_bytes()
    while True:
        try:
            # HTTPX skips empty decoded chunks; only byte progress resets this
            # timer. The outer probe deadline independently bounds the whole run.
            chunk = await asyncio.wait_for(body.__anext__(), limits[phase])
        except StopAsyncIteration:
            break
        except TimeoutError:
            raise BackendError(f"{phase}_timeout") from None
        size += len(chunk)
        if size > MAX_RESPONSE_BYTES:
            raise BackendError("response_too_large")
        chunks.append(chunk)
    return b"".join(chunks)


def _object(raw: bytes | str) -> dict[str, Any]:
    try:
        value = json.loads(raw)
    except (ValueError, UnicodeError, RecursionError):
        raise BackendError("invalid_response") from None
    if not isinstance(value, dict):
        raise BackendError("invalid_response")
    return value


def _rejection(case: str, status: int, raw: bytes) -> dict[str, Any]:
    """Only an explicit feature rejection establishes unsupported capability."""
    if 300 <= status < 400:
        raise BackendError("redirect_rejected")
    if status in {401, 403}:
        raise BackendError("authentication_failed")
    if status == 429:
        raise BackendError("rate_limited")
    if status == 501:
        return _result(case, "unsupported", "server_not_implemented", http_status=status)
    try:
        error = _object(raw).get("error", {})
    except BackendError:
        error = {}
    feature_params = {
        "text": set(),
        "streaming": {"stream"},
        "reasoning": {"reasoning_effort"},
        "tools": {"tools", "tool_choice"},
    }
    if (
        isinstance(error, dict)
        and isinstance(error.get("code"), str)
        and error.get("code") in {"unsupported_parameter", "unsupported_feature", "not_implemented"}
        and isinstance(error.get("param"), str)
        and error["param"] in feature_params[case]
    ):
        return _result(case, "unsupported", "explicit_feature_rejection", http_status=status)
    return _result(case, "unobserved", "request_rejected", http_status=status)


def _message(data: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
    try:
        choice = data["choices"][0]
        message = choice["message"]
        if not isinstance(message, dict):
            raise TypeError
        finish = choice.get("finish_reason")
        return message, finish if isinstance(finish, str) and finish in _FINISH_REASONS else None
    except (KeyError, IndexError, TypeError):
        raise BackendError("invalid_response") from None


def _reasoning_evidence(message: dict[str, Any], data: dict[str, Any]) -> dict[str, Any]:
    fields = [
        f"message.{name}"
        for name in _REASONING_FIELDS
        if isinstance(message.get(name), (str, list, dict)) and bool(message[name])
    ]
    usage = data.get("usage")
    details = usage.get("completion_tokens_details") if isinstance(usage, dict) else None
    tokens = details.get("reasoning_tokens") if isinstance(details, dict) else None
    if type(tokens) is not int or not 0 <= tokens <= 9_223_372_036_854_775_807:
        tokens = None
    return {"reasoning_fields": fields, "reasoning_tokens": tokens}


def _payload(settings: ProbeSettings, messages: list[dict[str, Any]], *, stream: bool = False) -> dict[str, Any]:
    value: dict[str, Any] = {
        "model": settings.model_name,
        "messages": messages,
        "max_tokens": settings.max_output_tokens,
        "stream": stream,
    }
    if settings.reasoning_effort is not None:
        value["reasoning_effort"] = settings.reasoning_effort
    return value


async def _json_request(
    client: httpx.AsyncClient, settings: ProbeSettings, case: str, payload: dict[str, Any]
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    async with client.stream(
        "POST", settings.endpoint.base_url + "/chat/completions", json=payload, timeout=_http_timeout(settings)
    ) as response:
        # Reject redirects before reading or issuing any subsequent request.
        if 300 <= response.status_code < 400:
            raise BackendError("redirect_rejected")
        raw = await _read_bounded(response, settings)
        if not 200 <= response.status_code < 300:
            return None, _rejection(case, response.status_code, raw)
        return _object(raw), None


async def _probe_text(client: httpx.AsyncClient, settings: ProbeSettings, case: str) -> dict[str, Any]:
    prompt = "Compute 17 + 25. Return exactly 42." if case == "reasoning" else _TEXT_PROMPT
    data, rejection = await _json_request(
        client, settings, case, _payload(settings, [{"role": "user", "content": prompt}])
    )
    if rejection is not None:
        return rejection
    if data is None:
        raise BackendError("invalid_response")
    message, finish = _message(data)
    evidence = _reasoning_evidence(message, data)
    answer_valid = message.get("content") == ("42" if case == "reasoning" else _TEXT_MARKER)
    if case == "reasoning":
        observed = bool(evidence["reasoning_fields"]) or (evidence["reasoning_tokens"] or 0) > 0
        return _result(
            case,
            "observed" if observed else "unobserved",
            None if observed else "no_reasoning_metadata",
            answer_valid=answer_valid,
            reasoning_option_sent=settings.reasoning_effort is not None,
            finish_reason=finish,
            **evidence,
        )
    return _result(
        case,
        "observed" if answer_valid else "unobserved",
        None if answer_valid else "unexpected_answer",
        finish_reason=finish,
        **evidence,
    )


async def _probe_streaming(client: httpx.AsyncClient, settings: ProbeSettings) -> dict[str, Any]:
    case = "streaming"
    payload = _payload(settings, [{"role": "user", "content": _TEXT_PROMPT}], stream=True)
    async with client.stream(
        "POST", settings.endpoint.base_url + "/chat/completions", json=payload, timeout=_http_timeout(settings)
    ) as response:
        if 300 <= response.status_code < 400:
            raise BackendError("redirect_rejected")
        if not 200 <= response.status_code < 300:
            return _rejection(case, response.status_code, await _read_bounded(response, settings))
        if response.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "text/event-stream":
            await _read_bounded(response, settings)
            return _result(case, "unobserved", "non_sse_response")
        raw = await _read_bounded(response, settings)
        raw = raw.replace(b"\r\n", b"\n")
        frames = raw.split(b"\n\n")
        if any(len(line) > MAX_STREAM_LINE_BYTES for line in raw.split(b"\n")):
            raise BackendError("stream_line_limit")
        events = text_chunks = 0
        text = ""
        done = False
        finish = None
        fields: set[str] = set()
        for frame in frames[:-1]:
            lines = [line[5:].lstrip(b" ") for line in frame.split(b"\n") if line.startswith(b"data:")]
            if not lines:
                continue
            events += 1
            if events > MAX_STREAM_EVENTS:
                raise BackendError("stream_event_limit")
            event = b"\n".join(lines)
            if event.strip() == b"[DONE]":
                done = True
                continue
            data = _object(event)
            choices = data.get("choices", [])
            if not isinstance(choices, list):
                raise BackendError("invalid_stream")
            if not choices:
                continue
            choice = choices[0]
            if not isinstance(choice, dict) or not isinstance(choice.get("delta"), dict):
                raise BackendError("invalid_stream")
            delta = choice["delta"]
            content = delta.get("content")
            if isinstance(content, str) and content:
                text_chunks += 1
                text += content
            for name in _REASONING_FIELDS:
                if isinstance(delta.get(name), (str, list, dict)) and delta[name]:
                    fields.add(f"delta.{name}")
            value = choice.get("finish_reason")
            if isinstance(value, str) and value in _FINISH_REASONS:
                finish = value

        # SSE events require a terminating blank line; an incomplete final
        # frame is not counted as a complete stream.
        valid = text == _TEXT_MARKER and text_chunks > 0 and (done or finish is not None) and not frames[-1].strip()
        return _result(
            case,
            "observed" if valid else "unobserved",
            None if valid else "incomplete_or_unexpected_stream",
            sse_events=events,
            text_chunks=text_chunks,
            done_seen=done,
            finish_reason=finish,
            reasoning_fields=sorted(fields),
        )


def _tool_call(message: dict[str, Any]) -> dict[str, Any] | None:
    calls = message.get("tool_calls")
    if not isinstance(calls, list) or len(calls) != 1 or not isinstance(calls[0], dict):
        return None
    call = calls[0]
    identifier = call.get("id")
    function = call.get("function")
    if (
        not isinstance(identifier, str)
        or not 1 <= len(identifier) <= 256
        or any(ord(char) < 33 or ord(char) > 126 for char in identifier)
        or call.get("type") != "function"
        or not isinstance(function, dict)
        or function.get("name") != _TOOL_NAME
        or not isinstance(function.get("arguments"), str)
        or len(function["arguments"]) > 2048
    ):
        return None

    def unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        value: dict[str, Any] = {}
        for key, item in pairs:
            if key in value:
                raise ValueError
            value[key] = item
        return value

    try:
        arguments = json.loads(function["arguments"], object_pairs_hook=unique_pairs)
    except (ValueError, RecursionError):
        return None
    if (
        not isinstance(arguments, dict)
        or set(arguments) != {"a", "b"}
        or type(arguments["a"]) is not int
        or type(arguments["b"]) is not int
        or arguments != {"a": 17, "b": 25}
    ):
        return None
    return {"id": identifier, "type": "function", "function": {"name": _TOOL_NAME, "arguments": json.dumps(arguments)}}


async def _probe_tools(client: httpx.AsyncClient, settings: ProbeSettings) -> dict[str, Any]:
    messages = [{"role": "user", "content": _TOOL_PROMPT}]
    payload = _payload(settings, messages)
    payload.update(tools=[_TOOL], tool_choice={"type": "function", "function": {"name": _TOOL_NAME}})
    data, rejection = await _json_request(client, settings, "tools", payload)
    if rejection is not None:
        return rejection
    if data is None:
        raise BackendError("invalid_response")
    message, finish = _message(data)
    call = _tool_call(message)
    if call is None:
        return _result("tools", "unobserved", "missing_or_invalid_tool_call", finish_reason=finish)
    continuation = _payload(
        settings,
        [
            {"role": "user", "content": _TOOL_PROMPT},
            {"role": "assistant", "content": None, "tool_calls": [call]},
            {"role": "tool", "tool_call_id": call["id"], "content": "42"},
            {"role": "user", "content": "Use the synthetic tool result and reply with exactly 42."},
        ],
    )
    data, rejection = await _json_request(client, settings, "tools", continuation)
    if rejection is not None:
        followup = {key: value for key, value in rejection.items() if key != "case"}
    else:
        if data is None:
            raise BackendError("invalid_response")
        message, finish = _message(data)
        valid = message.get("content") == "42" and not message.get("tool_calls")
        followup = {"status": "observed" if valid else "unobserved", "finish_reason": finish}
        if not valid:
            followup["reason"] = "unexpected_continuation"
    return _result("tools", "observed", call_id_valid=True, arguments_valid=True, continuation=followup)


async def probe(
    settings: ProbeSettings, cases: tuple[str, ...] = CASES, *, client: httpx.AsyncClient | None = None
) -> dict[str, Any]:
    """Send at most five requests; never retry, fall back or execute model tools."""
    if not cases or len(set(cases)) != len(cases) or any(case not in CASES for case in cases):
        raise BackendError("invalid_probe_cases")
    if client is None:
        headers = {"Content-Type": "application/json"}
        if settings.endpoint.api_key:
            headers["Authorization"] = f"Bearer {settings.endpoint.api_key}"
        async with httpx.AsyncClient(
            headers=headers,
            verify=settings.tls_context or endpoint_ssl_context(settings.endpoint),
            trust_env=False,
            follow_redirects=False,
            timeout=_http_timeout(settings),
            limits=httpx.Limits(max_connections=1, max_keepalive_connections=0),
        ) as owned:
            return await probe(settings, cases, client=owned)
    results = [_result(case, "unobserved", "not_run") for case in cases]
    current = 0
    started = time.monotonic()
    try:
        async with asyncio.timeout(settings.timeout):
            for current, case in enumerate(cases):
                if case == "streaming":
                    results[current] = await _probe_streaming(client, settings)
                elif case == "tools":
                    results[current] = await _probe_tools(client, settings)
                else:
                    results[current] = await _probe_text(client, settings, case)
    except TimeoutError:
        results[current] = _timeout_result(cases[current], "probe_total", settings)
    except (httpx.ConnectTimeout, httpx.PoolTimeout):
        results[current] = _timeout_result(cases[current], "connect", settings)
    except httpx.ReadTimeout:
        results[current] = _timeout_result(cases[current], "read", settings)
    except httpx.WriteTimeout:
        results[current] = _timeout_result(cases[current], "inactivity", settings)
    except httpx.TimeoutException:
        results[current] = _result(cases[current], "error", "transport_timeout", timeout_phase="unobserved")
    except BackendError as exc:
        if exc.code in {"read_timeout", "inactivity_timeout"}:
            results[current] = _timeout_result(cases[current], exc.code.removesuffix("_timeout"), settings)
        else:
            results[current] = _result(cases[current], "error", exc.code)
    except httpx.HTTPError:
        results[current] = _result(cases[current], "error", "backend_unreachable")
    return {
        "schema_version": 1,
        "transport": "direct_chat_completions",
        "ok": not any(result["status"] == "error" for result in results),
        "elapsed_ms": round((time.monotonic() - started) * 1000, 3),
        "cases": results,
    }


def main(argv: list[str] | None = None) -> int:
    parser = _RedactedArgumentParser(prog="probe_model.py", description=__doc__)
    parser.add_argument("--config", required=True, type=Path, help="Absolute private operator configuration path")
    parser.add_argument("--model", required=True, help="Exact configured model registry ID")
    parser.add_argument(
        "--allow-external", action="store_true", help="Authorize these non-confidential synthetic HTTPS requests"
    )
    parser.add_argument("--timeout", type=float, default=45, help="Total probe deadline, at most 120 seconds")
    parser.add_argument("--max-output-tokens", type=int, default=64, help="Per-response token budget, at most 512")
    parser.add_argument("--cases", nargs="+", choices=CASES, default=list(CASES))
    arguments = parser.parse_args(argv)
    logging.disable(logging.CRITICAL)
    try:
        settings = prepare_probe(
            arguments.config,
            arguments.model,
            allow_external=arguments.allow_external,
            timeout=arguments.timeout,
            max_output_tokens=arguments.max_output_tokens,
        )
        result = asyncio.run(probe(settings, tuple(arguments.cases)))
    except BackendError as exc:
        result = {"ok": False, "error": exc.code}
    except KeyboardInterrupt:
        return 130
    except Exception:
        result = {"ok": False, "error": "probe_failed"}
    print(json.dumps(result, sort_keys=True))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
