"""Tests for automatic telemetry-to-evaluation synchronization (sync_telemetry)."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from frontierease.feedback import Feedback
from frontierease.telemetry import TaskMetrics, TelemetryStore
from frontierease.usage.autoeval import sync_telemetry
from frontierease.usage.evalstore import EvaluationStore
from frontierease.usage.timing import sum_ms, summarize_timing, union_ms


def _set_task_times(db_path: Path, task_id: str, started_at: str, ended_at: str) -> None:
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "UPDATE tasks SET started_at = ?, ended_at = ? WHERE task_id = ?",
            (started_at, ended_at, task_id),
        )


def test_statuses_completed_failed_timed_out_cancelled_and_running(tmp_path: Path) -> None:
    tel = TelemetryStore(tmp_path / "telemetry.sqlite3")
    store = EvaluationStore(tmp_path / "eval.sqlite3")

    t_ok = tel.start_task(backend="codex", model="gpt-5", model_version="2026-01", agent_version="1.2.3")
    tel.finish_task(t_ok.task_id, status="completed")

    t_fail = tel.start_task(backend="codex", model="gpt-5")
    tel.finish_task(t_fail.task_id, status="failed", error_class="RuntimeError")

    t_to = tel.start_task(backend="codex", model="gpt-5")
    tel.finish_task(t_to.task_id, status="timed_out", error_class="TimeoutError")

    t_cancel = tel.start_task(backend="codex", model="gpt-5")
    tel.finish_task(t_cancel.task_id, status="cancelled")

    t_run = tel.start_task(backend="codex", model="gpt-5")

    counts = sync_telemetry(tel, store, caller="primary-agent", project_id="proj-alpha")

    assert counts["tasks"] == 4
    assert counts["dispositions"] == 4
    assert counts["skipped_running"] == 1
    assert counts["errors"] == 0

    assert store.workflows(workflow_id=t_run.task_id) == []
    assert store.dispositions(task_id=t_run.task_id) == []
    assert store.spans(task_id=t_run.task_id) == []

    ok_wf = store.workflows(workflow_id=t_ok.task_id)[0]
    assert ok_wf.caller == "primary-agent"
    assert ok_wf.project_id == "proj-alpha"
    assert ok_wf.arm is None
    assert ok_wf.worker_config.model == "gpt-5"
    assert ok_wf.worker_config.model_version == "2026-01"
    assert ok_wf.worker_config.runtime == "codex"
    assert ok_wf.worker_config.runtime_version == "1.2.3"

    d_ok = store.dispositions(task_id=t_ok.task_id)[0]
    assert d_ok.technical_success is True
    assert d_ok.disposition == "not_evaluated"
    assert d_ok.artifact_correct is None
    assert d_ok.first_pass is None

    for tid in (t_fail.task_id, t_to.task_id, t_cancel.task_id):
        disp = store.dispositions(task_id=tid)[0]
        assert disp.technical_success is False
        assert disp.disposition == "not_evaluated"
        assert disp.first_pass is False

    assert store.interventions(task_id=t_cancel.task_id) == []


def test_concurrent_overlapping_tasks_not_summed(tmp_path: Path) -> None:
    tel_path = tmp_path / "telemetry.sqlite3"
    tel = TelemetryStore(tel_path)
    store = EvaluationStore(tmp_path / "eval.sqlite3")

    root = tel.start_task(backend="codex", model="m1")
    child = tel.start_task(backend="codex", model="m2", parent_task_id=root.task_id)
    tel.finish_task(root.task_id, status="completed")
    tel.finish_task(child.task_id, status="completed")

    # Root runs 10:00:00 to 10:00:03 (3000 ms), child overlaps 10:00:01 to 10:00:02 (1000 ms).
    _set_task_times(tel_path, root.task_id, "2026-12-06T10:00:00+00:00", "2026-12-06T10:00:03+00:00")
    _set_task_times(tel_path, child.task_id, "2026-12-06T10:00:01+00:00", "2026-12-06T10:00:02+00:00")

    counts = sync_telemetry(tel, store)
    assert counts["tasks"] == 2
    assert len(store.workflows(workflow_id=root.task_id)) == 1

    spans = store.spans(workflow_id=root.task_id)
    assert len(spans) == 2
    assert all(sp.side == "server" and sp.kind == "worker_execution" for sp in spans)
    assert union_ms(spans) == 3000.0
    assert sum_ms(spans) == 4000.0

    summary = summarize_timing(spans, workflow_id=root.task_id)
    server_exec = summary["server"]["by_kind"]["worker_execution"]
    assert server_exec["count"] == 2
    assert server_exec["union_ms"] == 3000.0
    assert server_exec["total_ms"] == 4000.0


def test_repeated_sync_idempotent(tmp_path: Path) -> None:
    tel_path = tmp_path / "telemetry.sqlite3"
    tel = TelemetryStore(tel_path)
    store = EvaluationStore(tmp_path / "eval.sqlite3")

    task = tel.start_task(backend="codex", model="gpt-5")
    tel.finish_task(
        task.task_id,
        status="completed",
        metrics=TaskMetrics(queue_ms=50.0, cli_start_ms=100.0, inference_ms=200.0, retries=2),
    )
    _set_task_times(tel_path, task.task_id, "2026-12-06T10:00:00+00:00", "2026-12-06T10:00:01+00:00")
    tel.attach_feedback(task.task_id, Feedback("caller_evaluation", "accepted"))
    tel.attach_feedback(task.task_id, Feedback("verifier_verdict", "passed"))

    first = sync_telemetry(tel, store, caller="c1", project_id="p1")
    assert first["tasks"] == 1
    assert first["spans"] == 4
    assert first["interventions"] == 2
    assert first["dispositions"] == 1

    snapshot = (
        store.workflows(),
        store.spans(),
        store.interventions(),
        store.dispositions(),
    )

    second = sync_telemetry(tel, store, caller="c1", project_id="p1")
    assert second == {
        "tasks": 1,
        "spans": 0,
        "interventions": 0,
        "dispositions": 0,
        "skipped_running": 0,
        "errors": 0,
    }
    assert (
        store.workflows(),
        store.spans(),
        store.interventions(),
        store.dispositions(),
    ) == snapshot


def test_retries_create_distinct_interventions(tmp_path: Path) -> None:
    tel = TelemetryStore(tmp_path / "telemetry.sqlite3")
    store = EvaluationStore(tmp_path / "eval.sqlite3")

    task = tel.start_task(backend="codex", model="gpt-5")
    tel.finish_task(task.task_id, status="completed", metrics=TaskMetrics(retries=3))

    counts = sync_telemetry(tel, store)
    assert counts["interventions"] == 3

    ivs = store.interventions(task_id=task.task_id)
    assert len(ivs) == 3
    assert all(iv.kind == "worker_retry" for iv in ivs)
    assert all(iv.attribution == "unattributed" for iv in ivs)
    assert all(iv.actor is None for iv in ivs)

    disp = store.dispositions(task_id=task.task_id)[0]
    assert disp.first_pass is False

    # Re-sync must not duplicate any retry interventions.
    again = sync_telemetry(tel, store)
    assert again["interventions"] == 0
    assert len(store.interventions(task_id=task.task_id)) == 3


def test_feedback_accepted_rework_zero_and_verifier_rules(tmp_path: Path) -> None:
    tel = TelemetryStore(tmp_path / "telemetry.sqlite3")
    store = EvaluationStore(tmp_path / "eval.sqlite3")

    t_no_verifier = tel.start_task(backend="codex", model="gpt-5")
    tel.finish_task(t_no_verifier.task_id, status="completed")
    tel.attach_feedback(t_no_verifier.task_id, Feedback("caller_evaluation", "accepted"))
    tel.attach_feedback(t_no_verifier.task_id, Feedback("rework", 0))
    tel.attach_feedback(t_no_verifier.task_id, Feedback("improvement_area", "reasoning"))

    sync_telemetry(tel, store)
    d1 = store.dispositions(task_id=t_no_verifier.task_id)[0]
    assert d1.disposition == "accepted"
    assert d1.artifact_correct is None
    assert d1.first_pass is None
    assert store.interventions(task_id=t_no_verifier.task_id) == []

    tel.attach_feedback(t_no_verifier.task_id, Feedback("verifier_verdict", "passed"))
    sync_telemetry(tel, store)
    d1_after = store.dispositions(task_id=t_no_verifier.task_id)[0]
    assert d1_after.disposition == "accepted"
    assert d1_after.artifact_correct is True
    assert d1_after.first_pass is True


def test_feedback_with_rework_forces_first_pass_false(tmp_path: Path) -> None:
    tel = TelemetryStore(tmp_path / "telemetry.sqlite3")
    store = EvaluationStore(tmp_path / "eval.sqlite3")

    task = tel.start_task(backend="codex", model="gpt-5")
    tel.finish_task(task.task_id, status="completed")
    tel.attach_feedback(task.task_id, Feedback("caller_evaluation", "partially_accepted"))
    tel.attach_feedback(task.task_id, Feedback("verifier_verdict", "passed"))
    tel.attach_feedback(task.task_id, Feedback("rework", 2))
    tel.attach_feedback(task.task_id, Feedback("retries", 1))

    counts = sync_telemetry(tel, store)
    assert counts["interventions"] == 3

    ivs = store.interventions(task_id=task.task_id)
    reworks = [iv for iv in ivs if iv.kind == "primary_correction"]
    retries = [iv for iv in ivs if iv.kind == "worker_retry"]
    assert len(reworks) == 2
    assert all(iv.attribution == "primary_correction" for iv in reworks)
    assert len(retries) == 1
    assert retries[0].attribution == "unattributed"

    disp = store.dispositions(task_id=task.task_id)[0]
    assert disp.disposition == "partially_accepted"
    assert disp.artifact_correct is True
    assert disp.first_pass is False


def test_unknown_metrics_create_no_spans_and_no_zeros(tmp_path: Path) -> None:
    tel_path = tmp_path / "telemetry.sqlite3"
    tel = TelemetryStore(tel_path)
    store = EvaluationStore(tmp_path / "eval.sqlite3")

    task = tel.start_task(backend="llama", model=None)
    tel.finish_task(task.task_id, status="completed", metrics=TaskMetrics(backend_roundtrip_ms=250.0))
    _set_task_times(tel_path, task.task_id, "2026-12-06T10:00:00+00:00", "2026-12-06T10:00:01+00:00")

    counts = sync_telemetry(tel, store)
    assert counts["spans"] == 1
    assert counts["interventions"] == 0

    spans = store.spans(task_id=task.task_id)
    assert len(spans) == 1
    assert spans[0].kind == "worker_execution"
    assert spans[0].worker == "llama"
    assert spans[0].basis == "measured"


def test_span_positions_queue_startup_and_inference(tmp_path: Path) -> None:
    tel_path = tmp_path / "telemetry.sqlite3"
    tel = TelemetryStore(tel_path)
    store = EvaluationStore(tmp_path / "eval.sqlite3")

    task = tel.start_task(backend="codex", model="gpt-5")
    tel.finish_task(
        task.task_id,
        status="completed",
        metrics=TaskMetrics(queue_ms=100.0, cli_start_ms=250.0, inference_ms=400.0),
    )
    _set_task_times(tel_path, task.task_id, "2026-12-06T10:00:00+00:00", "2026-12-06T10:00:01+00:00")

    sync_telemetry(tel, store)
    by_kind = {sp.kind: sp for sp in store.spans(task_id=task.task_id)}
    assert set(by_kind) == {"worker_execution", "queue", "worker_startup", "inference"}

    exec_sp = by_kind["worker_execution"]
    start = by_kind["queue"].start_ms
    end = exec_sp.end_ms
    assert end - start == 1000.0
    # Execution excludes the measured queue wait, so serialized jobs never look parallel.
    assert exec_sp.start_ms == start + 100.0

    assert by_kind["queue"].end_ms == start + 100.0
    assert by_kind["queue"].basis == "measured"

    assert by_kind["worker_startup"].start_ms == start + 100.0
    assert by_kind["worker_startup"].end_ms == start + 350.0
    assert by_kind["worker_startup"].basis == "estimated"

    assert by_kind["inference"].start_ms == end - 400.0
    assert by_kind["inference"].end_ms == end
    assert by_kind["inference"].basis == "estimated"


def test_workflow_overrides_groups_session_continuation(tmp_path: Path) -> None:
    tel = TelemetryStore(tmp_path / "telemetry.sqlite3")
    store = EvaluationStore(tmp_path / "eval.sqlite3")

    t1 = tel.start_task(backend="codex", model="gpt-5")
    tel.finish_task(t1.task_id, status="completed")

    t2 = tel.start_task(backend="codex", model="gpt-5")
    tel.finish_task(t2.task_id, status="completed")

    counts = sync_telemetry(tel, store, workflow_overrides={t2.task_id: t1.task_id})
    assert counts["tasks"] == 2
    assert len(store.workflows()) == 1
    assert store.workflows()[0].workflow_id == t1.task_id

    spans = store.spans(workflow_id=t1.task_id)
    assert {sp.task_id for sp in spans} == {t1.task_id, t2.task_id}


def test_bad_record_does_not_abort_sync(tmp_path: Path) -> None:
    tel_path = tmp_path / "telemetry.sqlite3"
    tel = TelemetryStore(tel_path)
    store = EvaluationStore(tmp_path / "eval.sqlite3")

    bad = tel.start_task(backend="codex", model="gpt-5")
    tel.finish_task(bad.task_id, status="completed")
    _set_task_times(tel_path, bad.task_id, "not-an-iso-date", "2026-12-06T10:00:01+00:00")

    good = tel.start_task(backend="codex", model="gpt-5")
    tel.finish_task(good.task_id, status="completed")

    counts = sync_telemetry(tel, store)
    assert counts["errors"] == 1
    assert counts["tasks"] == 1
    assert len(store.dispositions(task_id=good.task_id)) == 1
