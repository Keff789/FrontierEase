"""Live service hooks mirror real delegations into the evaluation store without extra model calls."""

import asyncio

import pytest

from frontierease.cli import AgentResult
from frontierease.config import AppConfig
from frontierease.service import Service
from frontierease.telemetry import TelemetryStore
from frontierease.usage.autoeval import sync_telemetry
from frontierease.usage.evalstore import EvaluationStore
from frontierease.usage.timing import summarize_timing


def make_service(tmp_path, *, max_parallel=2):
    data = {
        "workspaces": [str(tmp_path)],
        "allow_write": True,
        "max_parallel": max_parallel,
        "providers": {"official": {"protocol": "cli"}},
        "agents": {"review": {"backend": "codex", "models": ["test"], "max_parallel": 2}},
        "models": {"test": {"name": "default", "provider": "official"}},
    }
    return Service(AppConfig.model_validate(data), TelemetryStore(tmp_path / "telemetry.sqlite3"))


def store_of(svc):
    return EvaluationStore(svc.telemetry.path.parent / "usage.sqlite3")


def args(tmp_path, **extra):
    return {"agent": "review", "prompt": "p", "workspace": str(tmp_path), "allow_external": True, **extra}


@pytest.mark.asyncio
async def test_completed_and_failed_delegations_are_recorded_once(tmp_path, monkeypatch):
    svc = make_service(tmp_path)
    outcomes = iter([AgentResult("ok", "1.0", {"input_tokens": 3, "queue_ms": 5.0}), RuntimeError("boom")])

    async def runner(*_args, **_kwargs):
        outcome = next(outcomes)
        if isinstance(outcome, Exception):
            raise outcome
        # Outlast the reported 5 ms queue wait so the execution span is non-empty on fast machines.
        await asyncio.sleep(0.05)
        return outcome

    monkeypatch.setattr("frontierease.cli.run_agent", runner)
    ok = await svc.execute("delegate", args(tmp_path))
    failed = await svc.execute("delegate", args(tmp_path))
    store = store_of(svc)
    by_task = {d.task_id: d for d in store.dispositions()}
    assert by_task[ok["task_id"]].technical_success is True
    assert by_task[ok["task_id"]].disposition == "not_evaluated"
    assert by_task[ok["task_id"]].first_pass is None  # technical success alone proves nothing
    assert by_task[failed["task_id"]].technical_success is False
    kinds = {(s.task_id, s.kind) for s in store.spans()}
    assert (ok["task_id"], "worker_execution") in kinds
    before = (len(store.spans()), len(store.dispositions()), len(store.workflows()))
    # A process restart followed by a full backfill adds nothing.
    sync_telemetry(TelemetryStore(svc.telemetry.path), store)
    assert (len(store.spans()), len(store.dispositions()), len(store.workflows())) == before


@pytest.mark.asyncio
async def test_review_marks_corrected_results_never_first_pass(tmp_path, monkeypatch):
    svc = make_service(tmp_path)

    async def runner(*_args, **_kwargs):
        return AgentResult("ok", "1.0", {})

    monkeypatch.setattr("frontierease.cli.run_agent", runner)
    task_id = (await svc.execute("delegate", args(tmp_path)))["task_id"]
    svc.review_task({"task_id": task_id, "caller_evaluation": "accepted", "corrective_actor": "primary_agent",
                     "independent_tests": "passed", "requirement_completeness": "partial"})
    store = store_of(svc)
    disposition = store.dispositions(task_id=task_id)[0]
    assert disposition.disposition == "accepted" and disposition.first_pass is False
    assert [i.kind for i in store.interventions(task_id=task_id)] == ["primary_correction"]
    quality = {(q.subject, q.dimension): q.value for q in store.quality(task_id=task_id)}
    assert quality[("final_result", "acceptance_tests")] == 1.0
    assert quality[("worker_result", "requirement_completeness")] == 0.5


@pytest.mark.asyncio
async def test_concurrent_jobs_overlap_without_summing_and_waits_are_spans(tmp_path, monkeypatch):
    svc = make_service(tmp_path)
    both, release = asyncio.Barrier(2), asyncio.Event()

    async def runner(*_args, **_kwargs):
        await both.wait()
        await asyncio.sleep(0.05)
        return AgentResult("ok", "1.0", {})

    monkeypatch.setattr("frontierease.cli.run_agent", runner)
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    first, second = await asyncio.gather(svc.execute("delegate", args(tmp_path, workspace=str(tmp_path / "a"))),
                                         svc.execute("delegate", args(tmp_path, workspace=str(tmp_path / "b"))))
    release.set()
    store = store_of(svc)
    spans = [s for s in store.spans() if s.kind == "worker_execution"]
    assert {s.task_id for s in spans} == {first["task_id"], second["task_id"]}
    summary = summarize_timing(spans)
    assert summary["view_side"] == "server"
    assert summary["worker_execution"]["sum_ms"] > summary["worker_execution"]["union_ms"]
    assert summary["workflow_wall_ms"] == summary["worker_execution"]["union_ms"]
    svc.record_blocking_wait([first["task_id"], first["task_id"]], 1000.0, 2000.0)
    waits = [s for s in store.spans() if s.kind == "primary_blocking_wait"]
    assert len(waits) == 1 and waits[0].workflow_id == first["task_id"]


@pytest.mark.asyncio
async def test_cancelled_job_and_continuation_workflow(tmp_path, monkeypatch):
    svc = make_service(tmp_path)
    started = asyncio.Event()

    async def runner(*_args, **_kwargs):
        started.set()
        await asyncio.sleep(60)

    monkeypatch.setattr("frontierease.cli.run_agent", runner)
    job = asyncio.create_task(svc.execute("delegate", args(tmp_path)))
    await asyncio.wait_for(started.wait(), 2)
    job.cancel()
    with pytest.raises(asyncio.CancelledError):
        await job
    store = store_of(svc)
    cancelled = [d for d in store.dispositions() if d.technical_success is False]
    assert len(cancelled) == 1
    # A continuation handle keeps later turns in the first task's workflow, even when the turn fails.
    svc._handle_workflow["a" * 48] = "f" * 32
    result = await svc.execute("delegate", args(tmp_path, session_handle="a" * 48))
    assert result["ok"] is False
    assert store.dispositions(task_id=result["task_id"])[0].workflow_id == "f" * 32


@pytest.mark.asyncio
async def test_auto_evaluation_can_be_disabled(tmp_path, monkeypatch):
    monkeypatch.setenv("FRONTIEREASE_AUTO_EVALUATION", "0")
    svc = make_service(tmp_path)

    async def runner(*_args, **_kwargs):
        return AgentResult("ok", "1.0", {})

    monkeypatch.setattr("frontierease.cli.run_agent", runner)
    await svc.execute("delegate", args(tmp_path))
    assert not (tmp_path / "usage.sqlite3").exists()


@pytest.mark.asyncio
async def test_clean_reviewed_result_is_first_pass_and_failed_tests_are_not(tmp_path, monkeypatch):
    svc = make_service(tmp_path)

    async def runner(*_args, **_kwargs):
        return AgentResult("ok", "1.0", {})

    monkeypatch.setattr("frontierease.cli.run_agent", runner)
    clean = (await svc.execute("delegate", args(tmp_path)))["task_id"]
    broken = (await svc.execute("delegate", args(tmp_path)))["task_id"]
    svc.review_task({"task_id": clean, "caller_evaluation": "accepted", "independent_tests": "passed",
                     "corrective_actor": "none", "rework": 0})
    svc.review_task({"task_id": broken, "caller_evaluation": "rejected", "independent_tests": "failed"})
    store = store_of(svc)
    assert store.dispositions(task_id=clean)[0].first_pass is True
    failed = store.dispositions(task_id=broken)[0]
    assert failed.artifact_correct is False and failed.first_pass is False
