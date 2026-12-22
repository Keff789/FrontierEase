import asyncio
import json
import subprocess
import sys
from types import SimpleNamespace

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.shared.memory import create_connected_server_and_client_session

from infersplice import mcp_server

from infersplice.cli import AgentResult
from infersplice.config import AppConfig
from infersplice.errors import BackendError
from infersplice.service import Service
from infersplice.telemetry import TaskMetrics, TelemetryStore


def make_service(tmp_path, *, max_parallel=1, **overrides):
    data = {
        "workspaces": [str(tmp_path)],
        "allow_write": True,
        "max_parallel": max_parallel,
        "providers": {"official": {"protocol": "cli"}},
        "agents": {"review": {"backend": "codex", "models": ["test"]}},
        "models": {"test": {"name": "default", "provider": "official"}},
        **overrides,
    }
    return Service(AppConfig.model_validate(data), TelemetryStore(tmp_path / "test.sqlite3"))


@pytest.mark.asyncio
async def test_limits_recursion_consent_and_verified_metrics(tmp_path, monkeypatch):
    svc = make_service(tmp_path)
    started, release = asyncio.Event(), asyncio.Event()

    async def runner(*args, **kwargs):
        started.set()
        await release.wait()
        return AgentResult("answer", "0.172.0", {"input_tokens": 3})

    monkeypatch.setattr("infersplice.cli.run_agent", runner)
    args = {"agent": "review", "prompt": "private text", "workspace": str(tmp_path)}
    assert (await svc.execute("delegate", args))["error"]["code"] == "external_denied"
    args["allow_external"] = True
    assert (await svc.execute("delegate", {**args, "confidential": True}))["error"]["code"] == "external_denied"
    first = asyncio.create_task(svc.execute("delegate", args))
    await asyncio.wait_for(started.wait(), 2)
    assert (await svc.execute("delegate", args))["error"]["code"] == "busy"
    release.set()
    result = await first
    assert result["ok"] and result["metrics"]["input_tokens"] == 3
    assert svc.telemetry.get_task(result["task_id"]).agent_version == "0.172.0"
    monkeypatch.setenv("INFERSPLICE_DELEGATION_DEPTH", "1")
    assert (await svc.execute("delegate", args))["error"]["code"] == "recursive_delegation"


@pytest.mark.asyncio
@pytest.mark.parametrize("disabled", ["agent", "model"])
async def test_task_permissions_deny_before_execution(tmp_path, disabled):
    svc = make_service(tmp_path)
    (svc.config.agents["review"] if disabled == "agent" else svc.config.models["test"]).allowed_tasks.clear()
    response = await svc.execute(
        "delegate", {"agent": "review", "allow_external": True, "workspace": str(tmp_path), "prompt": "x"}
    )
    assert response["error"]["code"] == "task_not_allowed"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "choice,code",
    [
        ({"message": {"content": None, "reasoning_content": "synthetic-reasoning-marker"}}, "invalid_response"),
        ({"message": {"content": "synthetic-output-marker"}, "finish_reason": "length"}, "response_truncated"),
    ],
)
async def test_failed_api_usage_survives_task_finalization_and_export(tmp_path, monkeypatch, choice, code):
    svc = make_service(
        tmp_path,
        providers={"api": {}},
        endpoints={"endpoint": {"provider": "api", "base_url": "http://127.0.0.1:8000/v1"}},
        models={"test": {"name": "synthetic-model", "provider": "api", "endpoint": "endpoint"}},
        agents={},
    )

    async def request(endpoint, payload):
        return {"choices": [choice], "usage": {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10}}

    clock = iter((10.0, 10.125))
    monkeypatch.setattr("infersplice.api.time", SimpleNamespace(perf_counter=lambda: next(clock)))
    monkeypatch.setattr("infersplice.api._request", request)
    response = await svc.execute("ask", {"model": "test", "prompt": "synthetic-input-marker"})
    assert response["ok"] is False
    assert response["error"]["code"] == code
    assert "result" not in response
    record = TelemetryStore(svc.telemetry.path).get_task(response["task_id"])
    assert record.status == "failed"
    assert record.error_class == code
    assert record.metrics == TaskMetrics(input_tokens=7, output_tokens=3, total_tokens=10, backend_roundtrip_ms=125.0)
    assert response["metrics"] == record.to_dict()["metrics"]
    output = tmp_path / "failed-task.jsonl"
    svc.telemetry.export_jsonl(output)
    exported = output.read_text()
    assert json.loads(exported)["metrics"]["total_tokens"] == 10
    for marker in ("synthetic-input-marker", "synthetic-output-marker", "synthetic-reasoning-marker"):
        assert marker not in exported
        assert marker not in json.dumps(response)


def test_backend_error_accepts_only_validated_metrics_and_keeps_exception_text_safe():
    metrics = TaskMetrics(input_tokens=7, output_tokens=0, backend_roundtrip_ms=1.5)
    error = BackendError("invalid_response", metrics=metrics)
    assert error.metrics is metrics
    assert error.args == ("invalid_response",)
    assert str(error) == "invalid_response"
    with pytest.raises(TypeError, match="metrics must be TaskMetrics"):
        BackendError("invalid_response", metrics={"source": "synthetic-input-marker"})


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid_output", [None, "synthetic-invalid-token-count", -1, True])
async def test_failed_native_tool_keeps_safe_usage_version_and_classification(tmp_path, monkeypatch, invalid_output):
    svc = make_service(
        tmp_path,
        providers={"local": {}},
        endpoints={"selected": {"provider": "local", "base_url": "http://127.0.0.1:19000/v1"}},
        models={"test": {"name": "fixture-model", "provider": "local", "endpoint": "selected"}},
        agents={
            "review": {"backend": "opencode", "locality": "local", "models": ["test"], "executable": sys.executable}
        },
    )
    second_output = 1 if invalid_output is None else invalid_output
    events = [
        {
            "type": "tool_use",
            "part": {
                "state": {
                    "status": "error",
                    "input": {"filePath": "/synthetic-private-workspace/source.py"},
                    "error": "synthetic-private-tool-error",
                }
            },
        },
        {"type": "step_finish", "part": {"tokens": {"input": 7, "output": 3, "total": 10}, "cost": 0.01}},
        {"type": "text", "part": {"text": "synthetic-private-happy-final-claim"}},
        {"type": "step_finish", "part": {"tokens": {"input": 2, "output": second_output, "total": 3}, "cost": 0.005}},
    ]

    async def process(argv, **kwargs):
        if argv[-1] == "--version":
            return 0, "1.2.21\n", ""
        if argv[-1] == "/bin/true":
            return 0, "", ""
        return 0, "\n".join(json.dumps(event) for event in events), "synthetic-private-stderr"

    monkeypatch.setattr("infersplice.cli._run_process", process)
    response = await svc.execute(
        "delegate", {"agent": "review", "prompt": "synthetic-private-prompt", "workspace": str(tmp_path)}
    )
    assert response["ok"] is False
    detail = {"tool_error_categories": ["other"]}  # a category, never the tool's own error text
    assert response["error"] == {"code": "cli_failed", "source": "tool_event", "detail": detail}
    assert response["agent_version"] == "1.2.21"
    assert response["metrics"]["input_tokens"] == 9
    assert response["metrics"]["output_tokens"] == (4 if invalid_output is None else None)
    assert response["metrics"]["total_tokens"] == (13 if invalid_output is None else None)
    assert response["metrics"]["cost_usd"] == pytest.approx(0.015)
    assert response["metrics"]["backend_roundtrip_ms"] >= 0
    assert response["metrics"]["inference_ms"] is None
    record = TelemetryStore(svc.telemetry.path).get_task(response["task_id"])
    assert record.status == "failed" and record.error_class == "cli_tool_error"
    assert record.agent_version == "1.2.21"
    assert record.to_dict()["metrics"] == response["metrics"]
    output = tmp_path / "failed-native.jsonl"
    svc.telemetry.export_jsonl(output)
    assert "synthetic-private" not in output.read_text()
    assert "synthetic-private" not in json.dumps(response)


@pytest.mark.parametrize(
    "field,value", [("failure_source", "synthetic-private-text"), ("agent_version", "/synthetic-private/path")]
)
def test_native_failure_fields_reject_unstructured_text(field, value):
    with pytest.raises(ValueError) as error:
        BackendError("cli_failed", **{field: value})
    assert "synthetic-private" not in str(error.value)


@pytest.mark.asyncio
async def test_stdio_protocol_and_sanitized_error_without_provider(tmp_path):
    params = StdioServerParameters(
        command=sys.executable,
        args=["-I", "-m", "infersplice"],
        cwd=tmp_path,
        env={"HOME": str(tmp_path), "XDG_STATE_HOME": str(tmp_path / "state")},
    )
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        assert (await session.initialize()).serverInfo.name == "FrontierEase"
        assert {t.name for t in (await session.list_tools()).tools} == {
            "ask",
            "delegate",
            "delegate_async",
            "delegate_blocking",
            "wait_job",
            "wait_jobs",
            "cancel_job",
            "job_result",
            "health_check",
            "probe_endpoint",
            "list_agents",
            "list_models",
            "list_providers",
            "report_feedback",
            "review_task",
            "report_issue",
        }
        for name, key in [("list_providers", "providers"), ("list_models", "models"), ("list_agents", "agents")]:
            result = await session.call_tool(name, {})
            assert json.loads(result.content[0].text)[key] == []
        health = await session.call_tool("health_check", {})
        assert json.loads(health.content[0].text)["ok"]
        unknown = await session.call_tool("ask", {"model": "unconfigured", "prompt": "private-check-123"})
        assert unknown.isError and json.loads(unknown.content[0].text)["error"]["code"] == "unknown_model"
        invalid = await session.call_tool("delegate", {"command": "private-check-123"})
        assert invalid.isError and "private-check" not in invalid.content[0].text
    db = TelemetryStore(tmp_path / "state/frontierease/telemetry.sqlite3")
    assert len(db.list_tasks()) == 1
    assert "private-check" not in repr(db.list_tasks())


def test_server_import_avoids_upstream_dotenv_initialization(tmp_path):
    code = "import sys; import infersplice.__main__; assert 'utils.env' not in sys.modules"
    subprocess.run([sys.executable, "-I", "-c", code], cwd=tmp_path, check=True, timeout=10)


@pytest.mark.asyncio
async def test_review_task_mcp_records_atomically_and_enforces_owner_and_schema(tmp_path):
    svc = make_service(tmp_path)
    other_svc = make_service(tmp_path)
    own = svc.telemetry.start_task(backend="mock", owner_id=svc._owner_id)
    svc.telemetry.finish_task(own.task_id, status="completed")
    foreign = other_svc.telemetry.start_task(backend="mock", owner_id=other_svc._owner_id)
    other_svc.telemetry.finish_task(foreign.task_id, status="completed")
    ownerless = svc.telemetry.start_task(backend="mock")
    svc.telemetry.finish_task(ownerless.task_id, status="completed")

    server = mcp_server.make_server(svc)
    async with create_connected_server_and_client_session(server) as client:
        invalid_cases = [
            {"task_id": own.task_id},
            {"task_id": own.task_id, "verifier_verdict": "passed"},
            {"task_id": own.task_id, "final_quality": "invalid_value"},
            {"task_id": own.task_id, "retries": True},
            {"task_id": own.task_id, "rework": -1},
        ]
        for payload in invalid_cases:
            res = await client.call_tool("review_task", payload)
            assert res.isError
            assert json.loads(res.content[0].text) == {"ok": False, "error": {"code": "invalid_arguments"}}

        for bad_id in ("f" * 32, foreign.task_id, ownerless.task_id):
            res = await client.call_tool("review_task", {"task_id": bad_id, "final_quality": "accepted"})
            assert res.isError
            assert json.loads(res.content[0].text) == {"ok": False, "error": {"code": "unknown_task"}}

        ok = await client.call_tool(
            "review_task",
            {
                "task_id": own.task_id,
                "caller_evaluation": "partially_accepted",
                "requirement_completeness": "partial",
                "independent_tests": "passed",
                "corrective_actor": "primary_agent",
                "final_quality": "accepted",
                "retries": 1,
                "rework": 2,
            },
        )
        assert not ok.isError
        body = json.loads(ok.content[0].text)
        assert body["ok"] is True and body["authority"] == "caller_reported"
        assert {item["dimension"]: item["value"] for item in body["recorded"]} == {
            "caller_evaluation": "partially_accepted",
            "requirement_completeness": "partial",
            "independent_tests": "passed",
            "corrective_actor": "primary_agent",
            "final_quality": "accepted",
            "retries": 1,
            "rework": 2,
        }

        second = svc.telemetry.start_task(backend="mock", owner_id=svc._owner_id)
        svc.telemetry.finish_task(second.task_id, status="completed")
        rf = await client.call_tool(
            "report_feedback",
            {"task_id": second.task_id, "dimension": "caller_evaluation", "value": "accepted"},
        )
        assert not rf.isError

        # Conflicting dimension in a batch must roll back every dimension in that call.
        conflict = await client.call_tool(
            "review_task",
            {
                "task_id": second.task_id,
                "final_quality": "rejected",
                "caller_evaluation": "rejected",
            },
        )
        assert conflict.isError
        assert json.loads(conflict.content[0].text) == {"ok": False, "error": {"code": "feedback_rejected"}}
        second_dims = [r.dimension for r in svc.telemetry.list_feedback() if r.task_id == second.task_id]
        assert second_dims == ["caller_evaluation"]
