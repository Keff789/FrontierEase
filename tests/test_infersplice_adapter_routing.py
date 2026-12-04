"""Contract checks for the transport-independent routing boundary."""

import pytest

from infersplice.config import AppConfig
from infersplice.errors import BackendError
from infersplice.service import Service
from infersplice.telemetry import TelemetryStore


@pytest.mark.asyncio
async def test_service_rejects_unknown_operation_without_starting_agent(tmp_path, monkeypatch):
    config = AppConfig.model_validate(
        {
            "workspaces": [str(tmp_path)],
            "providers": {"runtime": {"protocol": "cli"}},
            "models": {"example": {"provider": "runtime", "name": "default"}},
            "agents": {"review": {"backend": "codex", "models": ["example"]}},
        }
    )
    store = TelemetryStore(tmp_path / "journal")
    service = Service(config, store)

    async def unexpected_agent(*args, **kwargs):
        pytest.fail("Unknown operations must never start an agent")

    monkeypatch.setattr("infersplice.cli.run_agent", unexpected_agent)
    with pytest.raises(BackendError, match="^unknown_operation$"):
        await service.execute(
            "unrecognized",
            {"agent": "review", "workspace": str(tmp_path), "prompt": "synthetic", "allow_external": True},
        )
    assert store.list_tasks() == []


@pytest.mark.asyncio
async def test_capability_matching_validates_evidence_and_respects_ask_boundary(tmp_path, monkeypatch):
    support = {"status": "supported", "evidence": "verified", "evidence_ref": "fixture-v1"}
    config = AppConfig.model_validate(
        {
            "providers": {"api": {"capabilities": {"chat": {"status": "supported", "evidence": "configured"}}}},
            "endpoints": {"default": {"provider": "api", "base_url": "http://127.0.0.1:8000/v1"}},
            "models": {
                "rich": {
                    "name": "rich",
                    "provider": "api",
                    "endpoint": "default",
                    "capabilities": {"tool_calling": support, "chat": support},
                },
                "basic": {"name": "basic", "provider": "api", "endpoint": "default", "tool_calling": False},
            },
        }
    )
    service = Service(config, TelemetryStore(tmp_path / "journal"))
    calls = []

    async def consult(config, model_id, prompt, *, allow_external):
        calls.append(model_id)
        return {"result": "synthetic", "metrics": {}}

    monkeypatch.setattr("infersplice.api.ask", consult)
    model = service.list_models()["models"][0]
    assert model["capabilities"]["chat"]["evidence"] == "configured"
    assert model["capabilities"]["vision"]["status"] == "unknown"
    required = await service.execute(
        "ask",
        {
            "model": "rich",
            "prompt": "synthetic",
            "required_capabilities": {"tool_calling": {}},
        },
    )
    assert required["error"]["code"] == "capability_unavailable"
    strict = await service.execute(
        "ask",
        {
            "model": "rich",
            "prompt": "synthetic",
            "required_capabilities": {"chat": {"minimum_evidence": "verified"}},
        },
    )
    assert strict["capability_match"]["required"]["chat"]["reason"] == "insufficient_evidence"
    optional = await service.execute(
        "ask",
        {
            "model": "basic",
            "prompt": "synthetic",
            "optional_capabilities": {"tool_calling": {}, "hardware_metrics": {}},
        },
    )
    assert optional["ok"] and set(optional["capability_match"]["degraded"]) == {"tool_calling", "hardware_metrics"}
    assert calls == ["basic"]


def test_diagnostics_keeps_reported_hypotheses_separate_from_observed_http(tmp_path):
    from infersplice.diagnostics import capture_timeouts, record_inference_http

    store = TelemetryStore(tmp_path / "journal")
    service = Service(AppConfig(), store)
    legacy = store.start_task(backend="external")
    store.finish_task(legacy.task_id, status="completed")
    task = store.start_task(backend="openai-compatible", owner_id=service._owner_id)
    with capture_timeouts() as trace:
        record_inference_http("attempt")
        record_inference_http("headers")
        store.finish_task(task.task_id, status="failed", error_class="invalid_response", diagnostics=trace)
    feedback = service.report_feedback({"task_id": task.task_id, "dimension": "caller_evaluation", "value": "rejected"})
    assert feedback["authority"] == "caller_reported"
    service.report_issue(
        {
            "task_id": task.task_id,
            "category": "transport_failure",
            "basis": "hypothesis",
            "component": "adapter",
        }
    )
    report = store.diagnostics_report()
    assert report["reported_issues"][0]["basis"] == "hypothesis"
    assert report["failure_classes"] == {"invalid_response": 1}
    assert report["inference_http"]["tasks_without_observed_http"] == 1
    assert report["inference_http"]["headers"] == 1 and report["inference_http"]["completed"] == 0
    assert store.diagnostics_report(task_id=legacy.task_id)["inference_http"] is None
    samples = store.measurement_records(root_task_id=task.root_task_id)
    assert samples and all(row["correlation"]["task_id"] == task.task_id for row in samples)
