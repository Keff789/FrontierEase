"""Tests for EvaluationStore, validation, first-pass derivation, mandatory gates, and shared UsageLedger DB."""

from __future__ import annotations

import os
import sqlite3
import stat
from pathlib import Path

import pytest

from frontierease.usage.evalstore import EvaluationStore, derive_first_pass, mandatory_gates_ok
from frontierease.usage.evaluation import (
    Intervention,
    QualityObservation,
    RequirementResult,
    ResultDisposition,
    TimeSpan,
    WorkerConfigKey,
    WorkflowRecord,
)
from frontierease.usage.events import UsageEvent
from frontierease.usage.ledger import UsageLedger

_VALID_SHA = "a" * 64


def test_file_modes_and_eval_meta(tmp_path: Path) -> None:
    db_dir = tmp_path / "secure"
    db_path = db_dir / "usage.sqlite3"
    store = EvaluationStore(db_path)

    assert stat.S_IMODE(os.stat(db_dir).st_mode) == 0o700
    assert stat.S_IMODE(os.stat(db_path).st_mode) == 0o600

    with sqlite3.connect(db_path) as conn:
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        user_ver = conn.execute("PRAGMA user_version").fetchone()[0]
        meta_ver = conn.execute("SELECT value FROM eval_meta WHERE key = 'schema_version'").fetchone()[0]
    assert mode.lower() == "wal"
    assert user_ver == 0
    assert meta_ver == "1"
    assert store.workflows() == []


def test_shared_file_with_usage_ledger(tmp_path: Path) -> None:
    db_path = tmp_path / "usage.sqlite3"
    ledger = UsageLedger(db_path)
    store = EvaluationStore(db_path)

    event = UsageEvent(
        source="frontierease_task",
        caller="codex",
        role="worker",
        request_id="req-1",
        workflow_id="wf-1",
        task_id="task-1",
        input_tokens=100,
        output_tokens=50,
    )
    wf = WorkflowRecord(
        workflow_id="wf-1",
        caller="codex",
        project_id="proj-1",
        task_category="implementation",
        complexity="M",
        contract_sha256=_VALID_SHA,
        worker_config=WorkerConfigKey(provider="openai", model="gpt-5", environment="hosted"),
        arm="frontierease",
        recorded_at="2026-12-05T10:00:00Z",
    )

    assert ledger.add([event]) == (1, 0)
    assert store.add_workflow(wf) == (1, 0)

    assert ledger.events() == [event]
    assert store.workflows(workflow_id="wf-1") == [wf]

    with sqlite3.connect(db_path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
        assert conn.execute("SELECT value FROM eval_meta WHERE key = 'schema_version'").fetchone()[0] == "1"


def test_dedupe_and_idempotent_readd_all_tables(tmp_path: Path) -> None:
    store = EvaluationStore(tmp_path / "usage.sqlite3")

    wf = WorkflowRecord(workflow_id="wf-1", worker_config=WorkerConfigKey(model="m1"))
    assert store.add_workflow(wf) == (1, 0)
    assert store.add_workflow(wf) == (0, 1)

    q = QualityObservation(
        subject="worker_result",
        dimension="unit_tests",
        workflow_id="wf-1",
        task_id="t-1",
        passed=3,
        total=4,
        basis="measured",
        evidence_source="unit_test",
        evaluator="pytest",
        scope="tests/a.py",
    )
    assert store.add_quality([q, q]) == (1, 1)
    assert store.add_quality([q]) == (0, 1)

    disp = ResultDisposition(task_id="t-1", workflow_id="wf-1", disposition="not_evaluated")
    assert store.add_disposition(disp) == (1, 0)
    assert store.add_disposition(disp) == (0, 1)

    iv = Intervention(kind="worker_retry", task_id="t-1", workflow_id="wf-1", actor="w1", recorded_at="t0")
    assert store.add_interventions([iv, iv]) == (1, 1)
    assert store.add_interventions([iv]) == (0, 1)

    sp = TimeSpan(kind="worker_execution", start_ms=10.0, end_ms=25.0, workflow_id="wf-1", task_id="t-1", worker="w1")
    assert store.add_spans([sp, sp]) == (1, 1)
    assert store.add_spans([sp]) == (0, 1)

    req = RequirementResult(
        contract_sha256=_VALID_SHA,
        requirement_id="R1",
        mandatory=True,
        satisfied=True,
        task_id="t-1",
        workflow_id="wf-1",
    )
    assert store.add_requirements([req, req]) == (1, 1)
    assert store.add_requirements([req]) == (0, 1)


def test_unknown_stays_none_never_zero(tmp_path: Path) -> None:
    store = EvaluationStore(tmp_path / "usage.sqlite3")

    wf = WorkflowRecord(workflow_id="wf-none")
    q = QualityObservation(subject="worker_result", dimension="code_quality", workflow_id="wf-none")
    disp = ResultDisposition(task_id="t-none", workflow_id="wf-none")
    iv = Intervention(kind="independent_verification", workflow_id="wf-none")
    req = RequirementResult(contract_sha256=_VALID_SHA, requirement_id="R-none", mandatory=False, satisfied=None)

    store.add_workflow(wf)
    store.add_quality([q])
    store.add_disposition(disp)
    store.add_interventions([iv])
    store.add_requirements([req])

    got_wf = store.workflows(workflow_id="wf-none")[0]
    assert got_wf.worker_config.context_limit is None
    assert got_wf.worker_config.output_limit is None
    assert got_wf.complexity is None

    got_q = store.quality(workflow_id="wf-none")[0]
    assert got_q.value is None
    assert got_q.passed is None
    assert got_q.total is None
    assert got_q.gate_passed is None

    got_d = store.dispositions(workflow_id="wf-none")[0]
    assert got_d.technical_success is None
    assert got_d.artifact_correct is None
    assert got_d.first_pass is None

    got_iv = store.interventions(workflow_id="wf-none")[0]
    assert got_iv.input_tokens is None
    assert got_iv.output_tokens is None
    assert got_iv.duration_ms is None
    assert got_iv.cost_usd is None

    got_req = store.requirements(contract_sha256=_VALID_SHA)[0]
    assert got_req.satisfied is None


def test_replace_disposition(tmp_path: Path) -> None:
    store = EvaluationStore(tmp_path / "usage.sqlite3")

    initial = ResultDisposition(task_id="t-1", workflow_id="wf-1", disposition="not_evaluated")
    assert store.add_disposition(initial) == (1, 0)

    updated = ResultDisposition(
        task_id="t-1",
        workflow_id="wf-1",
        disposition="accepted",
        technical_success=True,
        artifact_correct=True,
        first_pass=True,
        recorded_at="2026-12-05T12:00:00Z",
    )
    store.replace_disposition(updated)

    rows = store.dispositions(workflow_id="wf-1", task_id="t-1")
    assert rows == [updated]


def test_derive_first_pass_rules(tmp_path: Path) -> None:
    store = EvaluationStore(tmp_path / "usage.sqlite3")

    assert derive_first_pass("t-missing", store) is None

    store.add_disposition(ResultDisposition(task_id="t-uneval", disposition="not_evaluated"))
    assert derive_first_pass("t-uneval", store) is None

    store.add_disposition(
        ResultDisposition(task_id="t-clean", disposition="accepted", technical_success=True, artifact_correct=True)
    )
    store.add_interventions([Intervention(kind="independent_verification", task_id="t-clean", recorded_at="t1")])
    assert derive_first_pass("t-clean", store) is True

    store.add_disposition(
        ResultDisposition(task_id="t-failed", disposition="rejected", technical_success=True, artifact_correct=False)
    )
    assert derive_first_pass("t-failed", store) is False

    for idx, kind in enumerate(
        (
            "worker_retry",
            "worker_self_correction",
            "other_worker_correction",
            "primary_correction",
            "human_intervention",
        )
    ):
        tid = f"t-corr-{idx}"
        store.add_disposition(
            ResultDisposition(task_id=tid, disposition="accepted", technical_success=True, artifact_correct=True)
        )
        store.add_interventions([Intervention(kind=kind, task_id=tid, recorded_at="t1")])  # type: ignore[arg-type]
        assert derive_first_pass(tid, store) is False


def test_mandatory_gates_ok_rules() -> None:
    non_mandatory = [QualityObservation(subject="final_result", dimension="code_quality", value=1.0, mandatory=False)]
    assert mandatory_gates_ok(non_mandatory) is None
    assert mandatory_gates_ok([]) is None

    passing = [
        QualityObservation(subject="final_result", dimension="security_findings", mandatory=True, gate_passed=True),
        QualityObservation(subject="final_result", dimension="acceptance_tests", mandatory=True, gate_passed=True),
    ]
    assert mandatory_gates_ok(passing) is True

    failing = [
        QualityObservation(subject="final_result", dimension="functional_correctness", value=0.99, mandatory=False),
        QualityObservation(subject="final_result", dimension="acceptance_tests", mandatory=True, gate_passed=True),
        QualityObservation(subject="final_result", dimension="security_findings", mandatory=True, gate_passed=False),
    ]
    assert mandatory_gates_ok(failing) is False


def test_validation_errors_no_value_echo(tmp_path: Path) -> None:
    store = EvaluationStore(tmp_path / "usage.sqlite3")

    secret_bad = "bad_secret_enum_value"
    with pytest.raises(ValueError) as exc_info:
        store.add_quality([QualityObservation(subject=secret_bad, dimension="d")])  # type: ignore[arg-type]
    assert secret_bad not in str(exc_info.value)

    with pytest.raises(ValueError):
        store.add_quality([QualityObservation(subject="worker_result", dimension="d", value=float("nan"))])

    with pytest.raises(ValueError):
        store.add_quality([QualityObservation(subject="worker_result", dimension="d", passed=5, total=3)])

    with pytest.raises(ValueError):
        store.add_interventions([Intervention(kind="worker_retry", input_tokens=-1)])

    with pytest.raises(ValueError):
        store.add_interventions([Intervention(kind="worker_retry", output_tokens=2**63)])

    with pytest.raises(ValueError):
        store.add_interventions([Intervention(kind="worker_retry", duration_ms=-0.1)])

    with pytest.raises(ValueError):
        store.add_interventions([Intervention(kind="worker_retry", cost_usd=float("inf"))])

    with pytest.raises(ValueError):
        store.add_spans([TimeSpan(kind="workflow", start_ms=20.0, end_ms=10.0)])

    long_val = "x" * 257
    with pytest.raises(ValueError) as long_exc:
        store.add_workflow(WorkflowRecord(workflow_id=long_val))
    assert long_val not in str(long_exc.value)

    ctrl_val = "wf\nwith\tcontrol"
    with pytest.raises(ValueError) as ctrl_exc:
        store.add_workflow(WorkflowRecord(workflow_id=ctrl_val))
    assert ctrl_val not in str(ctrl_exc.value)

    with pytest.raises(ValueError):
        store.add_requirements(
            [RequirementResult(contract_sha256="A" * 64, requirement_id="R1", mandatory=True, satisfied=True)]
        )

    with pytest.raises(ValueError):
        store.add_requirements(
            [RequirementResult(contract_sha256="abc", requirement_id="R1", mandatory=True, satisfied=True)]
        )
