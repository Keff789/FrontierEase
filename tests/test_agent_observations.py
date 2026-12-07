import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from frontierease import agent_observations, cli
from frontierease.config import AgentConfig, AppConfig
from frontierease.service import Service
from frontierease.telemetry import TaskMetrics, TelemetryStore
from frontierease.usage.evaluation import Disposition, ResultDisposition, WorkflowRecord
from frontierease.usage.evalstore import EvaluationStore
from tests.test_infersplice_continuation import arguments, make_service


@pytest.mark.parametrize(
    "hint",
    [
        "x" * 161,
        "two\nlines",
        "a\tb",
        "control\x85",
        "format\u202e",
        "HTTPS://example.test",
        "file:/tmp/x",
        "www.example.test",
        "mailto:a@example.test",
        "//example.test/path",
    ],
)
def test_invalid_agent_hint(hint: str) -> None:
    with pytest.raises(ValidationError, match="hint"):
        AgentConfig(backend="codex", hint=hint)


def test_optional_printable_hint() -> None:
    assert AgentConfig(backend="codex").hint is None
    hint = "É" * 160
    assert AgentConfig(backend="codex", hint=hint).hint == hint


def test_observations_filter_origin_age_and_agent_and_cache_missing_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = [100.0]
    monkeypatch.setattr(agent_observations, "monotonic", lambda: clock[0])
    config = AppConfig(
        agents={
            "first": AgentConfig(backend="codex", hint="For review"),
            "second": AgentConfig(backend="codex"),
            "legacy": AgentConfig(backend="codex"),
        }
    )
    telemetry = TelemetryStore(tmp_path / "telemetry.sqlite3")
    service = Service(config, telemetry)
    usage_path = tmp_path / "usage.sqlite3"

    def listing() -> dict[str, dict[str, Any]]:
        return {agent["id"]: agent for agent in service.list_agents()["agents"]}

    assert listing()["first"]["observed"] is None
    assert listing()["first"]["hint"] == "For review"
    assert listing()["second"]["hint"] is None
    assert not usage_path.exists()
    store = EvaluationStore(usage_path)

    def add(
        agent_id: str | None,
        status: str,
        duration_ms: float,
        *,
        disposition: Disposition = "not_evaluated",
        benchmark: bool = False,
        age_days: int = 0,
        has_workflow: bool = True,
        metrics: TaskMetrics | None = None,
        error_class: str | None = None,
    ) -> None:
        task = telemetry.start_task(backend="codex", model="shared-model", agent_id=agent_id)
        telemetry.finish_task(task.task_id, status=status, metrics=metrics, error_class=error_class)
        ended = datetime.now(timezone.utc) - timedelta(days=age_days)
        with closing(sqlite3.connect(telemetry.path)) as db, db:
            db.execute(
                "UPDATE tasks SET duration_ms=?, ended_at=? WHERE task_id=?",
                (duration_ms, ended.isoformat(), task.task_id),
            )
        if has_workflow:
            store.add_workflow(WorkflowRecord(workflow_id=task.task_id, arm="frontierease" if benchmark else None))
        store.add_disposition(
            ResultDisposition(task_id=task.task_id, workflow_id=task.task_id, disposition=disposition)
        )

    add(
        "first",
        "completed",
        6000,
        disposition="accepted",
        metrics=TaskMetrics(output_tokens=100, backend_roundtrip_ms=5000),
    )
    add("first", "failed", 8000, disposition="partially_accepted")
    add("first", "timed_out", 20000)
    add("first", "completed", 90000, benchmark=True)
    add("first", "completed", 90000, age_days=31)
    add("first", "completed", 90000, has_workflow=False)
    add("second", "completed", 11000, metrics=TaskMetrics(output_tokens=100))
    add("second", "failed", 0, error_class="external_denied")  # policy refusal, not a worker outcome
    add(None, "completed", 90000)
    telemetry.start_task(backend="codex", agent_id="first")

    clock[0] = 159.99
    assert listing()["first"]["observed"] is None
    clock[0] = 160.0
    agents = listing()
    assert agents["first"]["observed"] == {
        "n": 3,
        "technical_success": "1/3",
        "accepted": "1/2",
        "median_duration_s": 8.0,
        "median_output_tokens_per_s": 20.0,
        "timeouts": 1,
        "basis": "observed, descriptive",
    }
    assert agents["second"]["observed"]["technical_success"] == "1/1"
    assert agents["second"]["observed"]["accepted"] is None
    assert agents["second"]["observed"]["median_output_tokens_per_s"] is None
    assert agents["legacy"]["observed"] is None
    add("first", "timed_out", 30000)
    assert listing()["first"]["observed"]["timeouts"] == 1
    clock[0] += 60
    assert listing()["first"]["observed"]["timeouts"] == 2


def test_unreadable_evaluation_stores_do_not_break_discovery(tmp_path: Path) -> None:
    service = make_service(tmp_path)
    (tmp_path / "usage.sqlite3").write_text("not a database")
    assert service.list_agents()["agents"][0]["observed"] is None


async def test_delegation_links_observations_to_agent_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FRONTIEREASE_AUTO_EVALUATION", "1")
    service = make_service(tmp_path)
    monkeypatch.setattr(cli, "run_agent", AsyncMock(return_value=cli.AgentResult("synthetic answer", None, {})))
    response = await service.execute("delegate", arguments(tmp_path))
    assert response["ok"]
    assert service.review_task({"task_id": response["task_id"], "caller_evaluation": "accepted"})["ok"]
    observed = service.list_agents()["agents"][0]["observed"]
    assert observed["technical_success"] == observed["accepted"] == "1/1"
