"""Bounded OpenAI-compatible inference with explicit data-egress permission."""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any, Literal, TypedDict

import httpx

from .completion import StreamCompletion, completion_text
from .config import AppConfig, ResolvedEndpoint, resolve_endpoint, resolve_model_name
from .diagnostics import record_inference_http, record_timeout
from .errors import BackendError
from .measurements import normalize_usage, utc_now
from .telemetry import TaskMetrics, TaskMetricsValues
from .tls import endpoint_ssl_context

_MAX_RESPONSE_BYTES = 2_097_152
_MAX_PROMPT_CHARS = 1_048_576


class AskResult(TypedDict):
    result: str
    model: str
    provider: str
    endpoint: str | None
    metrics: TaskMetricsValues


def _usage_metrics(usage: object) -> TaskMetricsValues:
    normalized = {
        sample.metric: sample for sample in normalize_usage(usage, source_id="inference_api", observed_at=utc_now())
    }
    metrics: TaskMetricsValues = {}
    fields: tuple[
        Literal["input_tokens", "output_tokens", "total_tokens", "reasoning_tokens", "cache_read_tokens"], ...
    ] = (
        "input_tokens",
        "output_tokens",
        "total_tokens",
        "reasoning_tokens",
        "cache_read_tokens",
    )
    for name in fields:
        value = normalized[name].value
        if type(value) is int:
            metrics[name] = value
    return metrics


async def _request(endpoint: ResolvedEndpoint, payload: dict[str, Any]) -> dict[str, Any]:
    headers = {"Content-Type": "application/json"}
    if endpoint.api_key:
        headers["Authorization"] = f"Bearer {endpoint.api_key}"
    connect_timeout = endpoint.connect_timeout_seconds or endpoint.timeout_seconds
    read_timeout = endpoint.read_timeout_seconds or endpoint.timeout_seconds
    inactivity_timeout = endpoint.inactivity_timeout_seconds or endpoint.timeout_seconds
    # Never consult HTTP(S)_PROXY, ALL_PROXY, SSL_CERT_FILE, netrc or SDK defaults.
    # Redirects are rejected before a second request can leave the selected route.
    async with httpx.AsyncClient(
        verify=endpoint_ssl_context(endpoint),
        trust_env=False,
        follow_redirects=False,
        timeout=httpx.Timeout(
            connect=connect_timeout, read=read_timeout, write=inactivity_timeout, pool=connect_timeout
        ),
        limits=httpx.Limits(max_connections=1, max_keepalive_connections=0),
    ) as client:
        record_inference_http("attempt")
        async with client.stream(
            "POST", endpoint.base_url + "/chat/completions", headers=headers, json=payload
        ) as response:
            record_inference_http("headers")
            if 300 <= response.status_code < 400:
                raise BackendError("redirect_rejected")
            if response.status_code in {401, 403}:
                raise BackendError("authentication_failed")
            if response.status_code == 429:
                raise BackendError("rate_limited")
            if not 200 <= response.status_code < 300:
                raise BackendError("backend_http_error")
            streaming = payload.get("stream") is True
            if (
                streaming
                and response.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "text/event-stream"
            ):
                raise BackendError("invalid_response")
            assembler = StreamCompletion() if streaming else None
            chunks = []
            size = 0
            body = response.aiter_bytes()
            body_limit = min(read_timeout, inactivity_timeout)
            while True:
                # HTTPX's read timer also covers headers and every socket read.
                # HTTPX skips empty decoded chunks, so this timer resets on byte progress.
                # The explicit body timer makes overlapping limits deterministic,
                # including with in-memory transports that do not enforce I/O timeouts.
                try:
                    async with asyncio.timeout(body_limit):
                        chunk = await anext(body)
                except StopAsyncIteration:
                    break
                except TimeoutError:
                    if read_timeout <= inactivity_timeout:
                        record_timeout("api", "read", read_timeout)
                        raise BackendError("read_timeout") from None
                    record_timeout("api", "inactivity", inactivity_timeout)
                    raise BackendError("inactivity_timeout") from None
                size += len(chunk)
                if size > _MAX_RESPONSE_BYTES:
                    raise BackendError("response_too_large")
                if assembler is not None:
                    assembler.feed(chunk)
                    if assembler.done:
                        break
                else:
                    chunks.append(chunk)
            record_inference_http("completed")
            if assembler is not None:
                return assembler.finish()
            try:
                data = json.loads(b"".join(chunks))
            except (ValueError, UnicodeError):
                raise BackendError("invalid_response") from None
            if not isinstance(data, dict):
                raise BackendError("invalid_response")
            return data


async def ask(
    config: AppConfig, model_id: str, prompt: str, *, allow_external: bool = False, stream: bool = False
) -> AskResult:
    """Consult a model without tool access; no retries or fallback routes."""
    if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > _MAX_PROMPT_CHARS:
        raise BackendError("invalid_prompt")
    if type(stream) is not bool:
        raise BackendError("invalid_arguments")
    model = config.models.get(model_id)
    if model is None:
        raise BackendError("unknown_model")
    if "ask" not in model.allowed_tasks:
        raise BackendError("task_not_allowed")
    endpoint = resolve_endpoint(config, model_id, allow_external=allow_external)
    payload: dict[str, Any] = {
        "model": resolve_model_name(model),
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": model.max_output_tokens,
        "stream": stream,
    }
    if stream and model.stream_include_usage:
        payload["stream_options"] = {"include_usage": True}
    if model.thinking is not None:
        payload["thinking"] = {"type": model.thinking}
    if model.reasoning_effort is not None:
        payload["reasoning_effort"] = model.reasoning_effort
    task_limit = min(config.timeout_seconds, endpoint.timeout_seconds)
    started = time.perf_counter()
    try:
        async with asyncio.timeout(task_limit):
            data = await _request(endpoint, payload)
    except TimeoutError:
        record_timeout("api", "task", task_limit)
        raise BackendError(
            "task_timeout", metrics=TaskMetrics(backend_roundtrip_ms=(time.perf_counter() - started) * 1000)
        ) from None
    except (httpx.ConnectTimeout, httpx.PoolTimeout):
        record_timeout("api", "connect", endpoint.connect_timeout_seconds or endpoint.timeout_seconds)
        raise BackendError(
            "connect_timeout", metrics=TaskMetrics(backend_roundtrip_ms=(time.perf_counter() - started) * 1000)
        ) from None
    except httpx.ReadTimeout:
        record_timeout("api", "read", endpoint.read_timeout_seconds or endpoint.timeout_seconds)
        raise BackendError(
            "read_timeout", metrics=TaskMetrics(backend_roundtrip_ms=(time.perf_counter() - started) * 1000)
        ) from None
    except httpx.WriteTimeout:
        record_timeout("api", "inactivity", endpoint.inactivity_timeout_seconds or endpoint.timeout_seconds)
        raise BackendError(
            "inactivity_timeout", metrics=TaskMetrics(backend_roundtrip_ms=(time.perf_counter() - started) * 1000)
        ) from None
    except httpx.TimeoutException:
        # A transport that reports no phase cannot establish which timer fired.
        raise BackendError(
            "backend_timeout", metrics=TaskMetrics(backend_roundtrip_ms=(time.perf_counter() - started) * 1000)
        ) from None
    except httpx.HTTPError:
        raise BackendError(
            "backend_unreachable", metrics=TaskMetrics(backend_roundtrip_ms=(time.perf_counter() - started) * 1000)
        ) from None
    except BackendError as exc:
        raise BackendError(
            exc.code, metrics=TaskMetrics(backend_roundtrip_ms=(time.perf_counter() - started) * 1000)
        ) from None
    metrics = _usage_metrics(data.get("usage"))
    metrics["backend_roundtrip_ms"] = (time.perf_counter() - started) * 1000
    try:
        result = completion_text(data)
    except BackendError as exc:
        raise BackendError(exc.code, metrics=TaskMetrics(**metrics)) from None
    return {
        "result": result,
        "model": model_id,
        "provider": model.provider,
        "endpoint": model.endpoint,
        "metrics": metrics,
    }
