"""Evaluation document recording, contract hashing and the end-to-end evaluation report path."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from frontierease.usage import evalreport, savings
from frontierease.usage.evalcli import contract_hash, load_document, main, record_document
from frontierease.usage.evalstore import EvaluationStore, derive_first_pass
from frontierease.usage.events import UsageEvent


def _document() -> dict:
    return {
        "version": 1,
        "workflows": [{"workflow_id": "w1", "caller": "claude_code", "arm": "frontierease", "task_category": "implementation",
                       "complexity": "M", "worker_config": {"model": "m", "runtime": "r"}}],
        "quality": [{"subject": "worker_result", "dimension": "hidden_tests", "workflow_id": "w1", "task_id": "t1",
                     "passed": 19, "total": 22, "value": 19 / 22, "mandatory": True, "gate_passed": False,
                     "basis": "measured", "evidence_source": "hidden_test"},
                    {"subject": "final_result", "dimension": "hidden_tests", "workflow_id": "w1", "task_id": "t1",
                     "passed": 22, "total": 22, "value": 1.0, "mandatory": True, "gate_passed": True,
                     "basis": "measured", "evidence_source": "hidden_test"}],
        "dispositions": [{"task_id": "t1", "workflow_id": "w1", "disposition": "accepted", "technical_success": True,
                          "artifact_correct": True}],
        "interventions": [{"kind": "primary_correction", "task_id": "t1", "workflow_id": "w1",
                           "attribution": "missing_requirement_in_delegation", "output_tokens": 300,
                           "duration_ms": 12000.0}],
        "spans": [{"kind": "workflow", "start_ms": 0.0, "end_ms": 100000.0, "workflow_id": "w1"},
                  {"kind": "worker_execution", "start_ms": 1000.0, "end_ms": 60000.0, "workflow_id": "w1", "task_id": "t1"},
                  {"kind": "worker_execution", "start_ms": 2000.0, "end_ms": 50000.0, "workflow_id": "w1", "task_id": "t2"}],
        "requirements": [{"contract_sha256": "a" * 64, "requirement_id": "R1", "mandatory": True, "satisfied": False,
                          "task_id": "t1", "workflow_id": "w1", "attribution": "missing_requirement_in_delegation"}],
    }


def _write(tmp_path: Path, document: dict) -> Path:
    path = tmp_path / "doc.json"
    path.write_text(json.dumps(document))
    return path


def test_record_roundtrip_is_idempotent(tmp_path: Path) -> None:
    store = EvaluationStore(tmp_path / "usage.sqlite3")
    document = load_document(_write(tmp_path, _document()))
    first = record_document(document, store)
    second = record_document(document, store)
    assert first["quality"] == (2, 0) and second["quality"] == (0, 2)
    assert len(store.interventions()) == 1


def test_corrected_result_is_not_first_pass_and_gate_failure_is_visible(tmp_path: Path) -> None:
    store = EvaluationStore(tmp_path / "usage.sqlite3")
    record_document(load_document(_write(tmp_path, _document())), store)
    assert derive_first_pass("t1", store) is False
    rows = evalreport.build_workflow_rows(store, [])
    row = rows[0]
    assert row["mandatory_gates_ok"]["worker_result"] is False
    assert row["mandatory_gates_ok"]["final_result"] is True
    assert row["quality_worker_result"]["hidden_tests"]["passed"] == 19
    assert row["quality_final_result"]["hidden_tests"]["passed"] == 22


def test_parallel_worker_time_is_not_summed_into_wall_time(tmp_path: Path) -> None:
    store = EvaluationStore(tmp_path / "usage.sqlite3")
    record_document(load_document(_write(tmp_path, _document())), store)
    timing = evalreport.build_workflow_rows(store, [])[0]["timing"]
    worker = timing["worker_execution"]
    assert timing["workflow_wall_ms"] == 100000.0
    assert worker["sum_ms"] == 107000.0 and worker["union_ms"] == 59000.0 and worker["overlap_ms"] == 48000.0
    assert timing["server"]["by_kind"] == {}


def test_unknown_key_and_oversize_rejected(tmp_path: Path) -> None:
    bad = _document()
    bad["quality"][0]["surprise"] = 1
    with pytest.raises(ValueError):
        load_document(_write(tmp_path, bad))
    big = tmp_path / "big.json"
    big.write_bytes(b" " * (4 * 1024 * 1024 + 1))
    with pytest.raises(ValueError):
        load_document(big)


def test_contract_hash_is_stable_and_never_prints_text(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    spec = tmp_path / "spec.md"
    spec.write_text("SECRET requirement text")
    requirements = tmp_path / "req.json"
    requirements.write_text(json.dumps({"requirements": [{"id": "R1", "mandatory": True}, {"id": "R2"}]}))
    first = contract_hash(spec, requirements)
    spec.write_text("SECRET requirement texT")
    assert contract_hash(spec)["contract_sha256"] != first["contract_sha256"]
    assert main(["contract", str(spec), "--requirements", str(requirements)]) == 0
    assert "SECRET" not in capsys.readouterr().out
    requirements.write_text(json.dumps({"requirements": [{"id": "R1"}, {"id": "R1"}]}))
    with pytest.raises(ValueError):
        contract_hash(spec, requirements)


def test_savings_annotation_reports_quality_and_parallel_caveat(tmp_path: Path) -> None:
    store = EvaluationStore(tmp_path / "usage.sqlite3")
    record_document(load_document(_write(tmp_path, _document())), store)
    arm = {"sessions": ["s"], "worker_task_ids": [], "verified": True, "wall_s": 1.0, "interventions": 0,
           "rework": 0, "cache_cold": None}
    manifest = {"version": 1, "pairs": [{"pair_id": "p", "task": "x", "caller": "claude_code", "model": None,
                                         "reasoning": None, "arms": {"baseline": {**arm, "workflow_id": "wb",
                                         "arm_kind": "direct_sequential"},
                                         "treatment": {**arm, "worker_task_ids": ["t1"], "workflow_id": "w1",
                                                       "arm_kind": "frontierease"}}}]}
    path = tmp_path / "m.json"
    path.write_text(json.dumps(manifest))
    loaded = savings.load_manifest(path)
    events = [UsageEvent(source="claude_otel", caller="claude_code", role="caller", session_id="s", request_id="r",
                         input_tokens=1, output_tokens=1)]
    result = savings.compute_savings(loaded, events)
    savings.annotate_with_evaluation(result, loaded, evalreport.build_workflow_rows(store, events))
    pair = result["pairs"][0]
    assert pair["evaluation"]["treatment"]["first_pass_derived"] is False
    assert "parallel_gain_not_attributable_vs_sequential_baseline" in pair["caveats"]
