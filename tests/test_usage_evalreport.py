"""Tests for multidimensional evaluation reports, worker comparisons, and CLI."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from frontierease.usage.evalreport import (
    build_eval_report,
    build_worker_comparison,
    build_workflow_rows,
    main,
    render_csv,
    render_text,
)
from frontierease.usage.evalstore import EvaluationStore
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


def _sha(ch: str) -> str:
    return ch * 64


def test_empty_store(tmp_path: Path) -> None:
    db = tmp_path / "usage.sqlite3"
    store = EvaluationStore(db)
    UsageLedger(db)

    rows = build_workflow_rows(store, [])
    assert rows == []

    report = build_eval_report(rows, group_by="workflow")
    assert report == {"group_by": "workflow", "groups": {}, "n_workflows": 0}
    assert len(render_text(report).splitlines()) <= 40
    assert render_csv(report).strip() == "group,metric,value,n_known,basis"

    comp = build_worker_comparison(rows)
    assert comp["profiles"] == []
    assert comp["pareto"]["non_dominated"] == []
    assert comp["pareto"]["note"] == "descriptive, not a routing recommendation"
    assert len(render_text(comp).splitlines()) <= 40
    assert "descriptive, not a routing recommendation" in render_csv(comp)


def test_corrected_result_never_first_pass_and_separate_quality(tmp_path: Path) -> None:
    db = tmp_path / "usage.sqlite3"
    store = EvaluationStore(db)
    ledger = UsageLedger(db)

    cfg = WorkerConfigKey(provider="openai", model="gpt-5", runtime="codex")
    store.add_workflow(
        WorkflowRecord(
            workflow_id="wf-1",
            caller="claude_code",
            project_id="proj-a",
            task_category="implementation",
            complexity="M",
            contract_sha256=_sha("a"),
            worker_config=cfg,
            arm="frontierease",
            recorded_at="2026-12-05T10:00:00+00:00",
        )
    )
    store.add_disposition(
        ResultDisposition(
            task_id="t-1",
            workflow_id="wf-1",
            disposition="accepted",
            technical_success=True,
            artifact_correct=True,
            first_pass=True,
            recorded_at="2026-12-05T10:05:00+00:00",
        )
    )
    store.add_interventions([
        Intervention(
            kind="primary_correction",
            task_id="t-1",
            workflow_id="wf-1",
            attribution="worker_defect",
            input_tokens=120,
            output_tokens=40,
            duration_ms=500.0,
            cost_usd=0.02,
        ),
        Intervention(
            kind="worker_retry",
            task_id="t-1",
            workflow_id="wf-1",
            attribution="worker_defect",
        ),
    ])
    store.add_quality([
        QualityObservation(
            subject="worker_result",
            dimension="functional_correctness",
            workflow_id="wf-1",
            task_id="t-1",
            value=0.5,
            passed=1,
            total=2,
            mandatory=True,
            gate_passed=False,
            basis="measured",
            evidence_source="unit_test",
        ),
        QualityObservation(
            subject="final_result",
            dimension="functional_correctness",
            workflow_id="wf-1",
            task_id="t-1",
            value=1.0,
            passed=2,
            total=2,
            mandatory=True,
            gate_passed=True,
            basis="measured",
            evidence_source="unit_test",
        ),
    ])
    ledger.add([
        UsageEvent(
            source="claude_otel",
            caller="claude_code",
            role="caller",
            session_id="s-1",
            request_id="req-1",
            workflow_id="wf-1",
            input_tokens=500,
            output_tokens=100,
            cost_usd=0.05,
            cost_kind="client_estimate",
            timestamp="2026-12-05T10:01:00+00:00",
        ),
        UsageEvent(
            source="frontierease_task",
            caller="other",
            role="worker",
            task_id="t-1",
            request_id="req-w1",
            input_tokens=800,
            output_tokens=200,
            cost_usd=0.01,
            cost_kind="metered",
            timestamp="2026-12-05T10:02:00+00:00",
        ),
    ])

    rows = build_workflow_rows(store, ledger.events())
    assert len(rows) == 1
    row = rows[0]
    assert row["disposition"]["artifact_correct"] is True
    assert row["disposition"]["first_pass_derived"] is False
    assert row["interventions"] == 2
    assert row["retries"] == 1
    assert row["quality_worker_result"]["functional_correctness"]["value"] == 0.5
    assert row["quality_final_result"]["functional_correctness"]["value"] == 1.0
    assert row["mandatory_gates_ok"]["worker_result"] is False
    assert row["mandatory_gates_ok"]["final_result"] is True
    assert row["premium"]["total_tokens"] == 600
    assert row["worker"]["total_tokens"] == 1000
    assert row["cost"]["client_reported_usd"]["value"] == pytest.approx(0.05)
    assert row["cost"]["metered_usd"]["value"] == pytest.approx(0.01)
    assert row["cost"]["api_equivalent"]["value"] is None

    report = build_eval_report(rows, group_by="period")
    grp = report["groups"]["2026-12-05"]
    assert grp["verified_success"]["rate"] == pytest.approx(1.0)
    assert grp["first_pass"]["rate"] == pytest.approx(0.0)
    assert grp["quality_worker_result"]["functional_correctness"]["mean"] == pytest.approx(0.5)
    assert grp["quality_final_result"]["functional_correctness"]["mean"] == pytest.approx(1.0)
    assert grp["mandatory_gate_failures"]["worker_result"] == 1
    assert grp["mandatory_gate_failures"]["final_result"] == 0
    assert grp["timing"]["workflow_wall_s"]["median"] is None
    assert grp["timing"]["workflow_wall_s"]["n"] == 0
    assert grp["energy_j"]["total"] is None


def test_unknown_stays_none_and_orphan_workflow(tmp_path: Path) -> None:
    db = tmp_path / "usage.sqlite3"
    store = EvaluationStore(db)
    store.add_requirements([
        RequirementResult(
            contract_sha256=_sha("b"),
            requirement_id="R1",
            mandatory=True,
            satisfied=None,
            workflow_id="wf-orphan",
            task_id="t-orphan",
        )
    ])

    rows = build_workflow_rows(store, [])
    assert len(rows) == 1
    row = rows[0]
    assert row["workflow_id"] == "wf-orphan"
    assert row["caller"] is None
    assert row["premium"]["total_tokens"] is None
    assert row["worker"]["total_tokens"] is None
    assert row["requirement_completeness_worker"] is None
    assert row["requirement_completeness_final"] is None
    assert row["energy_j"] is None
    assert row["coverage"] == {"has_quality": False, "has_timing": False, "has_usage": False}


def test_concurrent_worker_spans_not_summed_into_wall_time(tmp_path: Path) -> None:
    db = tmp_path / "usage.sqlite3"
    store = EvaluationStore(db)
    store.add_workflow(WorkflowRecord(workflow_id="wf-par", recorded_at="2026-12-05T12:00:00+00:00"))
    store.add_spans([
        TimeSpan(kind="worker_execution", start_ms=1000.0, end_ms=5000.0, workflow_id="wf-par", task_id="t1"),
        TimeSpan(kind="worker_execution", start_ms=1000.0, end_ms=5000.0, workflow_id="wf-par", task_id="t2"),
    ])

    rows = build_workflow_rows(store, [])
    timing = rows[0]["timing"]
    assert timing["workflow_wall_ms"] == pytest.approx(4000.0)
    assert timing["worker_execution"]["union_ms"] == pytest.approx(4000.0)
    assert timing["worker_execution"]["sum_ms"] == pytest.approx(8000.0)
    assert timing["worker_execution"]["effective_parallelism"] == pytest.approx(2.0)


def test_gate_failure_excludes_from_pareto_and_determinism(tmp_path: Path) -> None:
    db = tmp_path / "usage.sqlite3"
    store = EvaluationStore(db)
    ledger = UsageLedger(db)

    good_cfg = WorkerConfigKey(provider="p", model="good-model", runtime="r")
    bad_cfg = WorkerConfigKey(provider="p", model="bad-gate-model", runtime="r")
    none_cfg = WorkerConfigKey(provider="p", model="none-gate-model", runtime="r")

    for wf_id, cfg, gate_passed in (
        ("wf-good", good_cfg, True),
        ("wf-bad", bad_cfg, False),
        ("wf-none", none_cfg, None),
    ):
        store.add_workflow(
            WorkflowRecord(
                workflow_id=wf_id,
                task_category="implementation",
                complexity="S",
                worker_config=cfg,
                recorded_at="2026-12-05T12:00:00+00:00",
            )
        )
        store.add_disposition(
            ResultDisposition(
                task_id=f"t-{wf_id}",
                workflow_id=wf_id,
                disposition="accepted",
                technical_success=True,
                artifact_correct=True,
            )
        )
        store.add_spans([
            TimeSpan(kind="workflow", start_ms=0.0, end_ms=2000.0, workflow_id=wf_id),
        ])
        if gate_passed is not None:
            store.add_quality([
                QualityObservation(
                    subject="final_result",
                    dimension="security_findings",
                    workflow_id=wf_id,
                    mandatory=True,
                    gate_passed=gate_passed,
                    basis="measured",
                    evidence_source="static_security",
                )
            ])
        ledger.add([
            UsageEvent(
                source="claude_otel",
                caller="claude_code",
                role="caller",
                request_id=f"r-{wf_id}",
                workflow_id=wf_id,
                input_tokens=100,
                output_tokens=50,
            )
        ])

    events = ledger.events()
    rows = build_workflow_rows(store, events)
    comp1 = build_worker_comparison(rows)
    comp2 = build_worker_comparison(list(reversed(rows)))

    assert json.dumps(comp1, sort_keys=True) == json.dumps(comp2, sort_keys=True)
    assert comp1["pareto"]["note"] == "descriptive, not a routing recommendation"
    non_dom_labels = comp1["pareto"]["non_dominated_labels"]
    assert len(non_dom_labels) == 1
    assert "good-model" in non_dom_labels[0]
    assert all("bad-gate-model" not in lbl for lbl in non_dom_labels)
    assert all("none-gate-model" not in lbl for lbl in non_dom_labels)


def test_csv_injection_guard_and_cli(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    db = tmp_path / "usage.sqlite3"
    store = EvaluationStore(db)
    UsageLedger(db)
    store.add_workflow(
        WorkflowRecord(
            workflow_id="=cmd|'/C calc'!A0",
            caller="+evil",
            project_id="@proj",
            task_category="-cat",
            recorded_at="2026-12-05T12:00:00+00:00",
        )
    )

    rows = build_workflow_rows(store, [])
    report = build_eval_report(rows, group_by="workflow")
    csv_text = render_csv(report)
    assert "'=cmd|'/C calc'!A0" in csv_text

    assert main(["quality", "--ledger", str(db), "--by", "caller", "--json"]) == 0
    out_json = json.loads(capsys.readouterr().out)
    assert out_json["group_by"] == "caller"
    assert "+evil" in out_json["groups"]

    assert main(["workers", "--ledger", str(db), "--csv"]) == 0
    workers_csv = capsys.readouterr().out
    assert "'-cat" in workers_csv

    assert main(["timing", "--ledger", str(db), "--workflow", "=cmd|'/C calc'!A0", "--json"]) == 0
    timing_json = json.loads(capsys.readouterr().out)
    assert timing_json["workflow_id"] == "=cmd|'/C calc'!A0"

    assert main(["quality", "--ledger", str(tmp_path / "missing.sqlite3")]) == 2
    assert main(["quality", "--ledger", str(db), "--json", "--csv"]) == 2
    assert main(["unknown-cmd"]) == 2
