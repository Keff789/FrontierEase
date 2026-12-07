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
    assert report["group_by"] == "workflow"
    assert report["groups"] == {}
    assert report["n_workflows"] == 0
    assert report["origin_counts"] == {"benchmark": 0, "production": 0}
    assert report["coverage"]["workflows"] == 0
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


def test_origin_split_and_production_savings(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    db = tmp_path / "usage.sqlite3"
    store = EvaluationStore(db)
    UsageLedger(db)
    cfg = WorkerConfigKey(provider="openai", model="gpt-5", runtime="codex", reasoning_effort="medium")

    store.add_workflow(
        WorkflowRecord(
            workflow_id="wf-prod",
            caller="claude_code",
            task_category="implementation",
            complexity="M",
            worker_config=cfg,
            arm=None,
            recorded_at="2026-12-06T10:00:00+00:00",
        )
    )
    store.add_workflow(
        WorkflowRecord(
            workflow_id="wf-bench",
            caller="claude_code",
            task_category="implementation",
            complexity="M",
            worker_config=cfg,
            arm="frontierease",
            recorded_at="2026-12-06T11:00:00+00:00",
        )
    )
    for wf_id in ("wf-prod", "wf-bench"):
        store.add_disposition(
            ResultDisposition(
                task_id=f"t-{wf_id}",
                workflow_id=wf_id,
                disposition="accepted",
                technical_success=True,
                artifact_correct=True,
            )
        )
        store.add_spans([TimeSpan(kind="worker_execution", start_ms=0.0, end_ms=1000.0, workflow_id=wf_id)])

    rows = build_workflow_rows(store, [])
    by_id = {r["workflow_id"]: r for r in rows}
    assert by_id["wf-prod"]["origin"] == "production"
    assert by_id["wf-bench"]["origin"] == "benchmark"

    assert main(["quality", "--ledger", str(db), "--origin", "production", "--json"]) == 0
    prod_q = json.loads(capsys.readouterr().out)
    assert prod_q["origin_counts"] == {"benchmark": 0, "production": 1}
    assert prod_q["savings"] == {"claim": "none", "reason": "no comparable baseline"}

    assert main(["quality", "--ledger", str(db), "--origin", "benchmark", "--json"]) == 0
    bench_q = json.loads(capsys.readouterr().out)
    assert bench_q["origin_counts"] == {"benchmark": 1, "production": 0}
    assert "savings" not in bench_q

    assert main(["workers", "--ledger", str(db), "--origin", "all", "--json"]) == 0
    all_w = json.loads(capsys.readouterr().out)
    assert all_w["origin_counts"] == {"benchmark": 1, "production": 1}
    assert len(all_w["profiles"]) == 2
    assert {p["origin"] for p in all_w["profiles"]} == {"benchmark", "production"}

    assert main(["timing", "--ledger", str(db), "--origin", "production", "--json"]) == 0
    prod_t = json.loads(capsys.readouterr().out)
    assert prod_t["origin_counts"] == {"benchmark": 0, "production": 1}
    assert prod_t["workflow_wall_ms"] == pytest.approx(1000.0)


def test_period_filter_with_now(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    db = tmp_path / "usage.sqlite3"
    store = EvaluationStore(db)
    UsageLedger(db)

    store.add_workflow(WorkflowRecord(workflow_id="wf-prev-week", recorded_at="2026-11-29T23:59:59+00:00"))
    store.add_workflow(WorkflowRecord(workflow_id="wf-monday", recorded_at="2026-11-30T00:00:00+00:00"))
    store.add_workflow(WorkflowRecord(workflow_id="wf-today", recorded_at="2026-12-06T09:00:00+00:00"))
    store.add_workflow(WorkflowRecord(workflow_id="wf-no-ts", recorded_at=None))

    now = "2026-12-06T15:00:00Z"
    assert main(["quality", "--ledger", str(db), "--period", "today", "--now", now, "--json"]) == 0
    today_q = json.loads(capsys.readouterr().out)
    assert list(today_q["groups"].keys()) == ["wf-today"]

    assert main(["quality", "--ledger", str(db), "--period", "week", "--now", now, "--json"]) == 0
    week_q = json.loads(capsys.readouterr().out)
    assert sorted(week_q["groups"].keys()) == ["wf-monday", "wf-today"]

    assert main(["quality", "--ledger", str(db), "--period", "all", "--now", now, "--json"]) == 0
    all_q = json.loads(capsys.readouterr().out)
    assert sorted(all_q["groups"].keys()) == ["wf-monday", "wf-no-ts", "wf-prev-week", "wf-today"]


def test_workflow_report_overlapping_spans_and_null_unknowns(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "usage.sqlite3"
    store = EvaluationStore(db)
    ledger = UsageLedger(db)

    store.add_workflow(
        WorkflowRecord(
            workflow_id="wf-overlap",
            caller="codex",
            project_id="proj-1",
            task_category="implementation",
            complexity="M",
            worker_config=WorkerConfigKey(runtime="codex", model="gpt-5", reasoning_effort="high"),
            arm=None,
            recorded_at="2026-12-06T12:00:00+00:00",
        )
    )
    store.add_disposition(
        ResultDisposition(
            task_id="t1",
            workflow_id="wf-overlap",
            disposition="accepted",
            technical_success=True,
            artifact_correct=True,
        )
    )
    store.add_interventions([
        Intervention(kind="worker_retry", task_id="t1", workflow_id="wf-overlap", attribution="worker_defect")
    ])
    store.add_quality([
        QualityObservation(
            subject="final_result",
            dimension="acceptance_tests",
            workflow_id="wf-overlap",
            task_id="t1",
            value=1.0,
            passed=3,
            total=3,
            mandatory=True,
            gate_passed=True,
            basis="measured",
            evidence_source="unit_test",
        )
    ])
    store.add_requirements([
        RequirementResult(
            contract_sha256=_sha("c"),
            requirement_id="R1",
            mandatory=True,
            satisfied=True,
            task_id="t1",
            workflow_id="wf-overlap",
        )
    ])
    store.add_spans([
        TimeSpan(kind="worker_execution", start_ms=0.0, end_ms=4000.0, workflow_id="wf-overlap", task_id="t1"),
        TimeSpan(kind="worker_execution", start_ms=1000.0, end_ms=4000.0, workflow_id="wf-overlap", task_id="t2"),
        TimeSpan(kind="primary_blocking_wait", start_ms=500.0, end_ms=2500.0, workflow_id="wf-overlap"),
        TimeSpan(kind="queue", start_ms=0.0, end_ms=300.0, workflow_id="wf-overlap", task_id="t1"),
    ])
    ledger.add([
        UsageEvent(
            source="codex_otel",
            caller="codex",
            role="caller",
            session_id="s-1",
            request_id="r-1",
            workflow_id="wf-overlap",
            input_tokens=200,
            output_tokens=50,
            timestamp="2026-12-06T12:00:10+00:00",
        )
    ])

    assert main(["workflow", "wf-overlap", "--ledger", str(db), "--json"]) == 0
    wf_json = json.loads(capsys.readouterr().out)
    assert wf_json["identity"]["origin"] == "production"
    assert wf_json["dispositions"][0]["first_pass"] is False
    assert wf_json["interventions"]["by_kind"] == {"worker_retry": 1}
    assert wf_json["timing"]["worker_execution"]["sum_ms"] == pytest.approx(7000.0)
    assert wf_json["timing"]["worker_execution"]["union_ms"] == pytest.approx(4000.0)
    assert wf_json["timing"]["workflow_wall_ms"] == pytest.approx(4000.0)
    assert wf_json["timing"]["blocking_wait_union_ms"] == pytest.approx(2000.0)
    assert wf_json["timing"]["queue_union_ms"] == pytest.approx(300.0)
    assert wf_json["usage_events"]["total_events"] == 1

    assert main(["workflow", "wf-missing", "--ledger", str(db)]) == 0
    missing_txt = capsys.readouterr().out
    assert "null" in missing_txt


def test_coverage_counts_and_distinguishable_labels(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    db = tmp_path / "usage.sqlite3"
    store = EvaluationStore(db)
    UsageLedger(db)

    store.add_workflow(
        WorkflowRecord(
            workflow_id="wf-a",
            task_category="implementation",
            complexity="S",
            worker_config=WorkerConfigKey(
                runtime="codex",
                model="gpt-5",
                model_version="2026-01",
                runtime_version="0.171.0",
                reasoning_effort="low",
            ),
            recorded_at="2026-12-06T10:00:00+00:00",
        )
    )
    store.add_workflow(
        WorkflowRecord(
            workflow_id="wf-b",
            task_category="implementation",
            complexity="S",
            worker_config=WorkerConfigKey(
                runtime="codex",
                model="gpt-5",
                model_version="2026-01",
                runtime_version="0.172.0",
                reasoning_effort="high",
            ),
            recorded_at="2026-12-06T10:05:00+00:00",
        )
    )
    store.add_disposition(
        ResultDisposition(
            task_id="t-a",
            workflow_id="wf-a",
            disposition="accepted",
            technical_success=True,
            artifact_correct=True,
        )
    )
    store.add_disposition(
        ResultDisposition(
            task_id="t-b",
            workflow_id="wf-b",
            disposition="not_evaluated",
            technical_success=None,
            artifact_correct=None,
        )
    )

    assert main(["workers", "--ledger", str(db), "--json"]) == 0
    w_json = json.loads(capsys.readouterr().out)
    cov = w_json["coverage"]
    assert cov["workflows"] == 2
    assert cov["tasks"] == 2
    assert cov["technical_outcome"] == {"known": 1, "unknown": 1, "total": 2, "rate": pytest.approx(0.5)}
    assert cov["caller_review"] == {"known": 1, "unknown": 1, "total": 2, "rate": pytest.approx(0.5)}
    assert cov["independent_verification"] == {"known": 1, "unknown": 1, "total": 2, "rate": pytest.approx(0.5)}
    assert cov["timing_spans"] == {"known": 0, "unknown": 2, "total": 2, "rate": pytest.approx(0.0)}
    labels = [p["label"] for p in w_json["profiles"]]
    assert len(set(labels)) == 2
    assert any("0.171.0|low" in lbl for lbl in labels)
    assert any("0.172.0|high" in lbl for lbl in labels)

    assert main(["workers", "--ledger", str(db)]) == 0
    w_txt = capsys.readouterr().out
    assert "0.171.0|low" in w_txt and "0.172.0|high" in w_txt
    assert "1/2(unk=1)" in w_txt


def test_deterministic_json_and_csv_headers(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    db = tmp_path / "usage.sqlite3"
    store = EvaluationStore(db)
    UsageLedger(db)
    store.add_workflow(WorkflowRecord(workflow_id="wf-det", recorded_at="2026-12-06T10:00:00+00:00"))

    cmds = (
        ["quality", "--ledger", str(db)],
        ["workers", "--ledger", str(db)],
        ["workflow", "wf-det", "--ledger", str(db)],
    )
    for cmd in cmds:
        assert main([*cmd, "--json"]) == 0
        out1 = capsys.readouterr().out
        assert main([*cmd, "--json"]) == 0
        out2 = capsys.readouterr().out
        assert out1 == out2

    assert main(["quality", "--ledger", str(db), "--csv"]) == 0
    assert capsys.readouterr().out.splitlines()[0] == "group,metric,value,n_known,basis"
    assert main(["workflow", "wf-det", "--ledger", str(db), "--csv"]) == 0
    assert capsys.readouterr().out.splitlines()[0] == "workflow_id,section,metric,value,basis"
