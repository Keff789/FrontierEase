"""Distinct timeout budgets use only in-memory HTTP transport and blocked coroutines."""

import asyncio
import json

import httpx
import pytest
from pydantic import ValidationError

from infersplice.api import ask
from infersplice.config import AppConfig, resolve_endpoint
from infersplice.diagnostics import capture_timeouts
from infersplice.errors import BackendError
from infersplice.service import Service
from infersplice.telemetry import TaskMetrics, TelemetryStore

_ASYNC_CLIENT = httpx.AsyncClient
_RESPONSE = {"choices": [{"message": {"content": "synthetic answer"}}]}


def config(*, total=1.0, global_total=None, **phases):
    return AppConfig.model_validate(
        {
            "timeout_seconds": total if global_total is None else global_total,
            "providers": {"test": {}},
            "endpoints": {
                "endpoint": {
                    "provider": "test",
                    "base_url": "http://127.0.0.1:8000/v1",
                    "timeout_seconds": total,
                    **phases,
                }
            },
            "models": {"test": {"name": "synthetic-model", "provider": "test", "endpoint": "endpoint"}},
        }
    )


def transport(monkeypatch, handler):
    options = []

    def factory(**kwargs):
        options.append(kwargs)
        return _ASYNC_CLIENT(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr("infersplice.api.httpx.AsyncClient", factory)
    return options


class StalledBody(httpx.AsyncByteStream):
    def __init__(self, *, first_chunk=True):
        self.first_chunk = first_chunk
        self.closed = False

    async def __aiter__(self):
        if self.first_chunk:
            yield b'{"choices":'
        await asyncio.Event().wait()

    async def aclose(self):
        self.closed = True


def test_unset_phase_limits_inherit_large_legacy_task_budget():
    selected = resolve_endpoint(config(total=3600.0), "test")
    assert selected.timeout_seconds == 3600.0
    assert selected.connect_timeout_seconds == 3600.0
    assert selected.read_timeout_seconds == 3600.0
    assert selected.inactivity_timeout_seconds == 3600.0
    selected = resolve_endpoint(
        config(connect_timeout_seconds=3.0, read_timeout_seconds=4.0, inactivity_timeout_seconds=5.0), "test"
    )
    assert (selected.connect_timeout_seconds, selected.read_timeout_seconds, selected.inactivity_timeout_seconds) == (
        3,
        4,
        5,
    )


@pytest.mark.parametrize("field", ["connect_timeout_seconds", "read_timeout_seconds", "inactivity_timeout_seconds"])
@pytest.mark.parametrize("value", [0, -1, True, "30", float("nan"), float("inf"), 3600.1])
def test_invalid_phase_budgets_are_rejected(field, value):
    with pytest.raises(ValidationError):
        config(**{field: value})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exception,code,phase,limit",
    [
        (httpx.ConnectTimeout, "connect_timeout", "connect", 0.1),
        (httpx.PoolTimeout, "connect_timeout", "connect", 0.1),
        (httpx.ReadTimeout, "read_timeout", "read", 0.2),
        (httpx.WriteTimeout, "inactivity_timeout", "inactivity", 0.3),
    ],
)
async def test_transport_timeout_phase_is_preserved_and_observed(monkeypatch, exception, code, phase, limit):
    def handler(request):
        raise exception("synthetic-content-marker", request=request)

    options = transport(monkeypatch, handler)
    with capture_timeouts() as capture, pytest.raises(BackendError) as raised:
        await ask(
            config(connect_timeout_seconds=0.1, read_timeout_seconds=0.2, inactivity_timeout_seconds=0.3),
            "test",
            "synthetic question",
        )
    assert raised.value.code == code
    assert str(raised.value) == code
    assert raised.value.metrics.backend_roundtrip_ms >= 0
    assert raised.value.metrics.input_tokens is None
    assert len(capture.events) == 1
    assert (capture.events[0].source, capture.events[0].phase, capture.events[0].limit_seconds) == ("api", phase, limit)
    assert options[0]["timeout"] == httpx.Timeout(connect=0.1, read=0.2, write=0.3, pool=0.1)


@pytest.mark.asyncio
async def test_unclassified_transport_timeout_does_not_invent_a_phase(monkeypatch):
    def handler(request):
        raise httpx.TimeoutException("synthetic marker", request=request)

    transport(monkeypatch, handler)
    with capture_timeouts() as capture, pytest.raises(BackendError, match="backend_timeout") as raised:
        await ask(config(), "test", "synthetic question")
    assert raised.value.metrics.backend_roundtrip_ms >= 0
    assert capture.events == []


@pytest.mark.asyncio
@pytest.mark.parametrize("first_chunk", [True, False])
@pytest.mark.parametrize(
    "read,idle,code,phase",
    [
        (0.02, 0.2, "read_timeout", "read"),
        (0.2, 0.02, "inactivity_timeout", "inactivity"),
        (0.02, 0.02, "read_timeout", "read"),
    ],
)
async def test_stalled_body_uses_shorter_phase_budget_and_closes(monkeypatch, first_chunk, read, idle, code, phase):
    stream = StalledBody(first_chunk=first_chunk)
    transport(monkeypatch, lambda request: httpx.Response(200, stream=stream))
    with capture_timeouts() as capture, pytest.raises(BackendError) as raised:
        await ask(config(read_timeout_seconds=read, inactivity_timeout_seconds=idle), "test", "synthetic question")
    assert raised.value.code == code
    assert raised.value.metrics.backend_roundtrip_ms >= 0
    assert stream.closed
    assert len(capture.events) == 1
    assert (capture.events[0].phase, capture.events[0].limit_seconds) == (phase, min(read, idle))


@pytest.mark.asyncio
async def test_delayed_headers_do_not_consume_connection_or_body_idle_budget(monkeypatch):
    async def handler(request):
        await asyncio.sleep(0.04)
        return httpx.Response(200, json=_RESPONSE)

    transport(monkeypatch, handler)
    with capture_timeouts() as capture:
        result = await ask(
            config(connect_timeout_seconds=0.01, read_timeout_seconds=0.3, inactivity_timeout_seconds=0.01),
            "test",
            "synthetic question",
        )
    assert result["result"] == "synthetic answer"
    assert capture.events == []


@pytest.mark.asyncio
async def test_continuing_body_progress_can_exceed_individual_phase_limits(monkeypatch):
    class ProgressBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            wire = json.dumps(_RESPONSE).encode()
            for byte in wire:
                await asyncio.sleep(0.004)
                yield bytes([byte])

    transport(monkeypatch, lambda request: httpx.Response(200, stream=ProgressBody()))
    with capture_timeouts() as capture:
        result = await ask(
            config(total=2.0, connect_timeout_seconds=0.02, read_timeout_seconds=0.15, inactivity_timeout_seconds=0.15),
            "test",
            "synthetic question",
        )
    assert result["result"] == "synthetic answer"
    assert result["metrics"]["backend_roundtrip_ms"] > 150
    assert capture.events == []


@pytest.mark.asyncio
@pytest.mark.parametrize("global_total,endpoint_total", [(0.02, 1.0), (1.0, 0.02)])
async def test_task_deadline_uses_smaller_global_or_endpoint_budget(monkeypatch, global_total, endpoint_total):
    async def blocked(endpoint, payload):
        await asyncio.Event().wait()

    monkeypatch.setattr("infersplice.api._request", blocked)
    with capture_timeouts() as capture, pytest.raises(BackendError) as raised:
        await ask(config(total=endpoint_total, global_total=global_total), "test", "synthetic question")
    assert raised.value.code == "task_timeout"
    assert raised.value.metrics.backend_roundtrip_ms >= 0
    assert raised.value.metrics.total_tokens is None
    assert len(capture.events) == 1
    assert (capture.events[0].phase, capture.events[0].limit_seconds) == ("task", 0.02)


@pytest.mark.asyncio
@pytest.mark.parametrize("code", ["connect_timeout", "read_timeout", "inactivity_timeout", "task_timeout", "timeout"])
async def test_service_marks_distinct_deadlines_timed_out_with_metrics(tmp_path, monkeypatch, code):
    async def failed(*args, **kwargs):
        raise BackendError(code, metrics=TaskMetrics(backend_roundtrip_ms=1.0))

    monkeypatch.setattr("infersplice.api.ask", failed)
    service = Service(config(), TelemetryStore(tmp_path / "tasks.sqlite3"))
    response = await service.execute("ask", {"model": "test", "prompt": "synthetic question"})
    task = service.telemetry.get_task(response["task_id"])
    assert task.status == "timed_out"
    assert task.error_class == code
    assert task.metrics.backend_roundtrip_ms == 1.0
    assert task.metrics.total_tokens is None


@pytest.mark.asyncio
async def test_service_keeps_api_task_deadline_diagnostics_and_metrics(tmp_path, monkeypatch):
    async def blocked(endpoint, payload):
        await asyncio.Event().wait()

    monkeypatch.setattr("infersplice.api._request", blocked)
    service = Service(config(total=0.02), TelemetryStore(tmp_path / "tasks.sqlite3"))
    response = await service.execute("ask", {"model": "test", "prompt": "synthetic question"})
    task = service.telemetry.get_task(response["task_id"])
    assert response["error"]["code"] == "task_timeout"
    assert task.status == "timed_out"
    assert task.metrics.backend_roundtrip_ms >= 0
    report = service.telemetry.timeout_report(task_id=task.task_id)
    assert report["tasks_with_timeout_events"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy_error", [False, True])
async def test_public_delegation_deadline_has_one_stable_classification(tmp_path, monkeypatch, legacy_error):
    async def blocked(*args, **kwargs):
        if legacy_error:
            raise BackendError("timeout")
        await asyncio.Event().wait()

    monkeypatch.setattr("infersplice.cli.run_agent", blocked)
    selected = AppConfig.model_validate(
        {
            "timeout_seconds": 0.02,
            "workspaces": [str(tmp_path)],
            "providers": {"cli": {"protocol": "cli"}},
            "models": {"model": {"name": "default", "provider": "cli"}},
            "agents": {"agent": {"backend": "codex", "models": ["model"], "timeout_seconds": 1.0}},
        }
    )
    service = Service(selected, TelemetryStore(tmp_path / "tasks.sqlite3"))
    response = await service.execute(
        "delegate",
        {
            "agent": "agent",
            "workspace": str(tmp_path),
            "prompt": "synthetic question",
            "allow_external": True,
        },
    )
    assert response["error"]["code"] == "task_timeout"
    assert service.telemetry.get_task(response["task_id"]).status == "timed_out"
    report = service.telemetry.timeout_report(task_id=response["task_id"])
    assert report["signatures"] == [{"source": "task", "phase": "task", "limit_seconds": 0.02, "events": 1}]
