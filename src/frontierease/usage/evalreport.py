"""Deterministic multidimensional evaluation reports, worker comparisons, and CLI."""

from __future__ import annotations

import argparse
import csv
import io
import json
import math
import sqlite3
import sys
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import fields
from pathlib import Path
from typing import Any, Literal, NoReturn, cast

from frontierease.usage.evalstore import (
    _FIRST_PASS_DISQUALIFIERS,
    EvaluationStore,
    derive_first_pass,
    mandatory_gates_ok,
)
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
from frontierease.usage.prices import load_catalog
from frontierease.usage.profiles import (
    ProfileObservation,
    build_profiles,
    pareto_front,
    profile_table,
)
from frontierease.usage.report import (
    _TOKEN_CATEGORY_MAP,
    _csv_safe,
    _deoverlap_events,
    _load_worker_events,
    _parse_ts,
    _resolve_paths,
    _sort_keys_recursive,
)
from frontierease.usage.timing import percentiles, summarize_timing

GroupBy = Literal[
    "workflow",
    "caller",
    "worker",
    "model",
    "runtime",
    "task_category",
    "complexity",
    "project",
    "period",
]

_VALID_GROUP_BY: frozenset[str] = frozenset({
    "workflow",
    "caller",
    "worker",
    "model",
    "runtime",
    "task_category",
    "complexity",
    "project",
    "period",
})
_CONFIG_FIELDS: tuple[str, ...] = tuple(f.name for f in fields(WorkerConfigKey))
_PRIMARY_CATEGORIES: tuple[str, ...] = ("input", "cache_read", "cache_write", "output")
_INTERVENTION_TOKEN_FIELDS: tuple[tuple[str, str], ...] = (
    ("input", "input_tokens"),
    ("cache_read", "cache_read_tokens"),
    ("cache_write", "cache_write_tokens"),
    ("output", "output_tokens"),
)
_PARETO_OBJECTIVES: dict[str, Literal["min", "max"]] = {
    "verified_rate": "max",
    "median_duration_s": "min",
    "premium_tokens_mean": "min",
}
_PARETO_GATES: tuple[str, ...] = ("acceptance_passed", "security_passed")
_PARETO_NOTE = "descriptive, not a routing recommendation"


def _utc_date(ts: str | None) -> str | None:
    dt = _parse_ts(ts)
    return dt.date().isoformat() if dt is not None else None


def _summarize_event_tokens(events: Sequence[UsageEvent]) -> tuple[dict[str, int | None], int | None, int | None]:
    tokens: dict[str, int | None] = {}
    for cat, attr in _TOKEN_CATEGORY_MAP:
        vals = [getattr(ev, attr) for ev in events if getattr(ev, attr) is not None]
        tokens[cat] = sum(vals) if vals else None
    primary_vals: list[int] = [v for cat in _PRIMARY_CATEGORIES if (v := tokens[cat]) is not None]
    total_tokens = sum(primary_vals) if primary_vals else None
    req_vals = [ev.requests for ev in events if ev.requests is not None]
    requests = sum(req_vals) if req_vals else None
    return tokens, total_tokens, requests


def _summarize_interventions(items: Sequence[Intervention]) -> dict[str, object]:
    tokens: dict[str, int | None] = {}
    for cat, attr in _INTERVENTION_TOKEN_FIELDS:
        vals = [getattr(item, attr) for item in items if getattr(item, attr) is not None]
        tokens[cat] = sum(vals) if vals else None
    known_toks = [v for v in tokens.values() if v is not None]
    dur_vals = [item.duration_ms for item in items if item.duration_ms is not None]
    cost_vals = [item.cost_usd for item in items if item.cost_usd is not None]
    by_kind: dict[str, int] = defaultdict(int)
    for item in items:
        by_kind[item.kind] += 1
    return {
        "tokens": tokens,
        "total_tokens": sum(known_toks) if known_toks else None,
        "duration_ms": math.fsum(dur_vals) if dur_vals else None,
        "cost_usd": math.fsum(cost_vals) if cost_vals else None,
        "by_kind": dict(sorted(by_kind.items())),
    }


def _quality_by_subject(items: Sequence[QualityObservation], subject: str) -> dict[str, dict[str, object]]:
    out: dict[str, dict[str, object]] = {}
    for item in items:
        if item.subject != subject:
            continue
        out[item.dimension] = {
            "value": item.value,
            "passed": item.passed,
            "total": item.total,
            "basis": item.basis,
            "evidence_source": item.evidence_source,
        }
    return dict(sorted(out.items()))


def _requirement_completeness(items: Sequence[RequirementResult]) -> float | None:
    known = [item for item in items if item.satisfied is not None]
    if not known:
        return None
    return sum(1 for item in known if item.satisfied is True) / len(known)


def _collapse_bools(values: Sequence[bool | None]) -> bool | None:
    if not values:
        return None
    if any(v is False for v in values):
        return False
    if all(v is True for v in values):
        return True
    return None


def _summarize_disposition(
    dispositions: Sequence[ResultDisposition],
    interventions: Sequence[Intervention],
    store: EvaluationStore,
) -> dict[str, object]:
    if not dispositions:
        return {
            "technical_success": None,
            "artifact_correct": None,
            "first_pass_derived": None,
            "disposition": "not_evaluated",
        }
    tech = _collapse_bools([d.technical_success for d in dispositions])
    correct = _collapse_bools([d.artifact_correct for d in dispositions])
    if any(item.kind in _FIRST_PASS_DISQUALIFIERS for item in interventions):
        first_pass: bool | None = False
    else:
        task_ids = sorted({d.task_id for d in dispositions})
        first_pass = _collapse_bools([derive_first_pass(tid, store) for tid in task_ids])

    disp_values = {d.disposition for d in dispositions}
    if "rejected" in disp_values:
        disp = "rejected"
    elif "partially_accepted" in disp_values:
        disp = "partially_accepted"
    elif disp_values == {"accepted"}:
        disp = "accepted"
    else:
        disp = "not_evaluated"
    return {
        "technical_success": tech,
        "artifact_correct": correct,
        "first_pass_derived": first_pass,
        "disposition": disp,
    }


def _workflow_costs(events: Sequence[UsageEvent]) -> dict[str, object]:
    client_vals = [ev.cost_usd for ev in events if ev.cost_kind == "client_estimate" and ev.cost_usd is not None]
    metered_vals = [ev.cost_usd for ev in events if ev.cost_kind == "metered" and ev.cost_usd is not None]
    return {
        "client_reported_usd": {
            "value": math.fsum(client_vals) if client_vals else None,
            "basis": "estimated" if client_vals else "unknown",
            "events": len(client_vals),
        },
        "metered_usd": {
            "value": math.fsum(metered_vals) if metered_vals else None,
            "basis": "measured" if metered_vals else "unknown",
            "events": len(metered_vals),
        },
        "api_equivalent": {
            "value": None,
            "basis": "unknown",
        },
    }


def _extract_energy_j(events: Sequence[UsageEvent]) -> float | None:
    vals: list[float] = []
    for ev in events:
        raw = ev.attributes.get("energy_j")
        if isinstance(raw, (int, float)) and not isinstance(raw, bool) and math.isfinite(float(raw)):
            vals.append(float(raw))
    return math.fsum(vals) if vals else None


def build_workflow_rows(store: EvaluationStore, events: list[UsageEvent]) -> list[dict[str, object]]:
    """Build one deterministic evaluation row per workflow_id from store and ledger events."""
    workflows_by_id: dict[str, WorkflowRecord] = {wf.workflow_id: wf for wf in store.workflows()}
    all_quality = store.quality()
    all_dispositions = store.dispositions()
    all_interventions = store.interventions()
    all_spans = store.spans()
    all_requirements = store.requirements()

    wf_ids: set[str] = set(workflows_by_id.keys())
    for item_list in (all_quality, all_dispositions, all_interventions, all_spans, all_requirements):
        for item in item_list:
            if item.workflow_id is not None:
                wf_ids.add(item.workflow_id)

    quality_by_wf: dict[str, list[QualityObservation]] = defaultdict(list)
    disp_by_wf: dict[str, list[ResultDisposition]] = defaultdict(list)
    interv_by_wf: dict[str, list[Intervention]] = defaultdict(list)
    spans_by_wf: dict[str, list[TimeSpan]] = defaultdict(list)
    reqs_by_wf: dict[str, list[RequirementResult]] = defaultdict(list)
    tasks_by_wf: dict[str, set[str]] = defaultdict(set)

    for q in all_quality:
        if q.workflow_id is not None:
            quality_by_wf[q.workflow_id].append(q)
            if q.task_id is not None:
                tasks_by_wf[q.workflow_id].add(q.task_id)
    for d in all_dispositions:
        if d.workflow_id is not None:
            disp_by_wf[d.workflow_id].append(d)
            tasks_by_wf[d.workflow_id].add(d.task_id)
    for i in all_interventions:
        if i.workflow_id is not None:
            interv_by_wf[i.workflow_id].append(i)
            if i.task_id is not None:
                tasks_by_wf[i.workflow_id].add(i.task_id)
    for s in all_spans:
        if s.workflow_id is not None:
            spans_by_wf[s.workflow_id].append(s)
            if s.task_id is not None:
                tasks_by_wf[s.workflow_id].add(s.task_id)
    for r in all_requirements:
        if r.workflow_id is not None:
            reqs_by_wf[r.workflow_id].append(r)
            if r.task_id is not None:
                tasks_by_wf[r.workflow_id].add(r.task_id)

    rows: list[dict[str, object]] = []
    for wf_id in sorted(wf_ids):
        wf = workflows_by_id.get(wf_id) or WorkflowRecord(workflow_id=wf_id)
        wf_task_ids = tasks_by_wf.get(wf_id, set())

        wf_quality = quality_by_wf.get(wf_id, [])
        wf_dispositions = disp_by_wf.get(wf_id, [])
        wf_interventions = interv_by_wf.get(wf_id, [])
        wf_spans = spans_by_wf.get(wf_id, [])
        wf_reqs = reqs_by_wf.get(wf_id, [])

        raw_caller = [ev for ev in events if ev.role == "caller" and ev.workflow_id == wf_id]
        caller_events, _ = _deoverlap_events(raw_caller)
        prem_tokens, prem_total, prem_reqs = _summarize_event_tokens(caller_events)

        worker_evts = [
            ev
            for ev in events
            if ev.role == "worker"
            and ((ev.task_id is not None and ev.task_id in wf_task_ids) or ev.workflow_id == wf_id)
        ]
        worker_tokens, worker_total, worker_reqs = _summarize_event_tokens(worker_evts)
        all_wf_events = [*caller_events, *worker_evts]

        attrib_counts: dict[str, int] = defaultdict(int)
        for req in wf_reqs:
            if req.satisfied is False:
                attrib_counts[req.attribution] += 1
        for interv in wf_interventions:
            attrib_counts[interv.attribution] += 1

        worker_quality_obs = [q for q in wf_quality if q.subject == "worker_result"]
        final_quality_obs = [q for q in wf_quality if q.subject == "final_result"]
        timing_summary = summarize_timing(wf_spans, workflow_id=wf_id)

        wc = wf.worker_config
        row: dict[str, object] = {
            "workflow_id": wf_id,
            "caller": wf.caller,
            "arm": wf.arm,
            "project_id": wf.project_id,
            "task_category": wf.task_category,
            "complexity": wf.complexity,
            "recorded_at": wf.recorded_at,
            "config_label": wc.label(),
            "provider": wc.provider,
            "endpoint": wc.endpoint,
            "model": wc.model,
            "model_version": wc.model_version,
            "runtime": wc.runtime,
            "runtime_version": wc.runtime_version,
            "reasoning_effort": wc.reasoning_effort,
            "context_limit": wc.context_limit,
            "output_limit": wc.output_limit,
            "environment": wc.environment,
            "premium": {
                "tokens": prem_tokens,
                "total_tokens": prem_total,
                "requests": prem_reqs,
                "events": len(caller_events),
            },
            "worker": {
                "tokens": worker_tokens,
                "total_tokens": worker_total,
                "requests": worker_reqs,
                "events": len(worker_evts),
                "task_ids": sorted(wf_task_ids),
            },
            "intervention_resources": _summarize_interventions(wf_interventions),
            "interventions": len(wf_interventions),
            "retries": sum(1 for item in wf_interventions if item.kind == "worker_retry"),
            "quality_worker_result": _quality_by_subject(wf_quality, "worker_result"),
            "quality_final_result": _quality_by_subject(wf_quality, "final_result"),
            "requirement_completeness_worker": _requirement_completeness(
                [r for r in wf_reqs if r.task_id is not None]
            ),
            "requirement_completeness_final": _requirement_completeness(
                [r for r in wf_reqs if r.task_id is None]
            ),
            "failure_attribution": dict(sorted(attrib_counts.items())),
            "disposition": _summarize_disposition(wf_dispositions, wf_interventions, store),
            "mandatory_gates_ok": {
                "worker_result": mandatory_gates_ok(worker_quality_obs),
                "final_result": mandatory_gates_ok(final_quality_obs),
            },
            "timing": timing_summary,
            "cost": _workflow_costs(all_wf_events),
            "energy_j": _extract_energy_j(all_wf_events),
            "coverage": {
                "has_quality": bool(wf_quality),
                "has_timing": bool(wf_spans),
                "has_usage": bool(all_wf_events),
            },
        }
        rows.append(row)
    return rows


def _row_to_observation(row: Mapping[str, object], *, quality_key: str) -> ProfileObservation:
    config = WorkerConfigKey(
        provider=cast("str | None", row.get("provider")),
        endpoint=cast("str | None", row.get("endpoint")),
        model=cast("str | None", row.get("model")),
        model_version=cast("str | None", row.get("model_version")),
        runtime=cast("str | None", row.get("runtime")),
        runtime_version=cast("str | None", row.get("runtime_version")),
        reasoning_effort=cast("str | None", row.get("reasoning_effort")),
        context_limit=cast("int | None", row.get("context_limit")),
        output_limit=cast("int | None", row.get("output_limit")),
        environment=cast("str | None", row.get("environment")),
    )
    disp = cast("Mapping[str, object]", row["disposition"])
    prem = cast("Mapping[str, object]", row["premium"])
    worker = cast("Mapping[str, object]", row["worker"])
    timing = cast("Mapping[str, object]", row["timing"])
    cost = cast("Mapping[str, Mapping[str, object]]", row["cost"])
    q_raw = cast("Mapping[str, Mapping[str, object]]", row[quality_key])
    quality_vals = {dim: cast("float | None", entry.get("value")) for dim, entry in q_raw.items()}

    wall_ms = cast("float | None", timing.get("workflow_wall_ms"))
    duration_s = (wall_ms / 1000.0) if wall_ms is not None else None

    metered_val = cast("float | None", cost["metered_usd"].get("value"))
    client_val = cast("float | None", cost["client_reported_usd"].get("value"))
    if metered_val is not None:
        cost_usd: float | None = metered_val
        cost_basis: str | None = "measured"
    elif client_val is not None:
        cost_usd = client_val
        cost_basis = "estimated"
    else:
        cost_usd = None
        cost_basis = None

    req_final = cast("float | None", row.get("requirement_completeness_final"))
    req_worker = cast("float | None", row.get("requirement_completeness_worker"))
    return ProfileObservation(
        workflow_id=cast(str, row["workflow_id"]),
        config=config,
        task_category=cast("str | None", row.get("task_category")),
        complexity=cast("str | None", row.get("complexity")),
        technical_success=cast("bool | None", disp.get("technical_success")),
        verified_success=cast("bool | None", disp.get("artifact_correct")),
        first_pass=cast("bool | None", disp.get("first_pass_derived")),
        requirement_completeness=req_final if req_final is not None else req_worker,
        quality=quality_vals,
        interventions=cast("int | None", row.get("interventions")),
        retries=cast("int | None", row.get("retries")),
        premium_tokens=cast("int | None", prem.get("total_tokens")),
        worker_tokens=cast("int | None", worker.get("total_tokens")),
        cost_usd=cost_usd,
        cost_basis=cost_basis,
        duration_s=duration_s,
        energy_j=cast("float | None", row.get("energy_j")),
        observed_at=_utc_date(cast("str | None", row.get("recorded_at"))),
    )


def _group_key(row: Mapping[str, object], group_by: str) -> str:
    if group_by == "workflow":
        return str(row["workflow_id"])
    if group_by == "caller":
        return str(row.get("caller") or "unknown")
    if group_by == "worker":
        return str(row.get("config_label") or "unknown")
    if group_by == "model":
        return str(row.get("model") or "unknown")
    if group_by == "runtime":
        return str(row.get("runtime") or "unknown")
    if group_by == "task_category":
        return str(row.get("task_category") or "unknown")
    if group_by == "complexity":
        return str(row.get("complexity") or "unknown")
    if group_by == "project":
        return str(row.get("project_id") or "unknown")
    if group_by == "period":
        return _utc_date(cast("str | None", row.get("recorded_at"))) or "unknown"
    raise ValueError(f"Unsupported group_by: {group_by!r}")


def _mean_summary(values: Sequence[float | None]) -> dict[str, object]:
    known = [float(v) for v in values if v is not None]
    n = len(known)
    return {
        "n_known": n,
        "mean": (math.fsum(known) / n) if n else None,
        "min": min(known) if n else None,
        "max": max(known) if n else None,
    }


def _cost_basis_summary(rows: Sequence[Mapping[str, object]], key: str, basis: str) -> dict[str, object]:
    vals: list[float] = []
    for row in rows:
        cost = cast("Mapping[str, Mapping[str, object]]", row["cost"])
        val = cost[key].get("value")
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            vals.append(float(val))
    n = len(vals)
    return {
        "basis": basis if n else "unknown",
        "n_known": n,
        "total": math.fsum(vals) if n else None,
        "mean": (math.fsum(vals) / n) if n else None,
    }


def _timing_metric(values: Sequence[float | None]) -> dict[str, object]:
    known = [float(v) for v in values if v is not None]
    stats = percentiles(known, min_n=5)
    return {"n_known": len(known), "n": stats["n"], "median": stats["median"], "p90": stats["p90"]}


def build_eval_report(rows: Sequence[Mapping[str, object]], *, group_by: str = "workflow") -> dict[str, object]:
    """Group workflow rows and summarize multidimensional metrics without combining into one score."""
    if group_by not in _VALID_GROUP_BY:
        raise ValueError(f"Unsupported group_by: {group_by!r}")

    grouped: dict[str, list[Mapping[str, object]]] = defaultdict(list)
    for row in rows:
        grouped[_group_key(row, group_by)].append(row)

    groups_out: dict[str, dict[str, object]] = {}
    for gkey in sorted(grouped):
        grp_rows = grouped[gkey]
        worker_obs = [_row_to_observation(r, quality_key="quality_worker_result") for r in grp_rows]
        final_obs = [_row_to_observation(r, quality_key="quality_final_result") for r in grp_rows]

        worker_prof = build_profiles(worker_obs, group_by=(), ignore_config_fields=_CONFIG_FIELDS, min_n=5)["profiles"][0]
        final_prof = build_profiles(final_obs, group_by=(), ignore_config_fields=_CONFIG_FIELDS, min_n=5)["profiles"][0]
        metrics = final_prof["metrics"]

        wall_s_vals: list[float | None] = []
        worker_exec_s_vals: list[float | None] = []
        parallelism_vals: list[float | None] = []
        gate_fail_worker = 0
        gate_fail_final = 0
        gate_fail_any = 0

        for r in grp_rows:
            timing = cast("Mapping[str, object]", r["timing"])
            wall_ms = cast("float | None", timing.get("workflow_wall_ms"))
            wall_s_vals.append((wall_ms / 1000.0) if wall_ms is not None else None)
            wexec = cast("Mapping[str, object]", timing["worker_execution"])
            union_ms = cast("float | None", wexec.get("union_ms"))
            worker_exec_s_vals.append((union_ms / 1000.0) if union_ms is not None else None)
            parallelism_vals.append(cast("float | None", wexec.get("effective_parallelism")))

            gates = cast("Mapping[str, bool | None]", r["mandatory_gates_ok"])
            w_fail = gates.get("worker_result") is False
            f_fail = gates.get("final_result") is False
            if w_fail:
                gate_fail_worker += 1
            if f_fail:
                gate_fail_final += 1
            if w_fail or f_fail:
                gate_fail_any += 1

        groups_out[gkey] = {
            "n_workflows": len(grp_rows),
            "verified_success": metrics["verified_success"],
            "first_pass": metrics["first_pass"],
            "quality_worker_result": worker_prof["metrics"]["quality"],
            "quality_final_result": metrics["quality"],
            "requirement_completeness_worker": _mean_summary(
                [cast("float | None", r.get("requirement_completeness_worker")) for r in grp_rows]
            ),
            "requirement_completeness_final": _mean_summary(
                [cast("float | None", r.get("requirement_completeness_final")) for r in grp_rows]
            ),
            "interventions": metrics["interventions"],
            "retries": metrics["retries"],
            "premium_tokens": metrics["premium_tokens"],
            "worker_tokens": metrics["worker_tokens"],
            "cost": {
                "client_reported_usd": _cost_basis_summary(grp_rows, "client_reported_usd", "estimated"),
                "metered_usd": _cost_basis_summary(grp_rows, "metered_usd", "measured"),
                "api_equivalent": {"basis": "unknown", "n_known": 0, "total": None, "mean": None},
            },
            "timing": {
                "workflow_wall_s": _timing_metric(wall_s_vals),
                "worker_execution_s": _timing_metric(worker_exec_s_vals),
                "effective_parallelism": _timing_metric(parallelism_vals),
            },
            "energy_j": metrics["energy_j"],
            "mandatory_gate_failures": {
                "worker_result": gate_fail_worker,
                "final_result": gate_fail_final,
                "total": gate_fail_any,
            },
        }

    result: dict[str, object] = {
        "group_by": group_by,
        "n_workflows": len(rows),
        "groups": groups_out,
    }
    return cast("dict[str, object]", _sort_keys_recursive(result))


def _group_gates_passed(rows: Sequence[Mapping[str, object]]) -> bool:
    if not rows:
        return False
    for row in rows:
        gates = cast("Mapping[str, bool | None]", row["mandatory_gates_ok"])
        final_gate = gates.get("final_result")
        worker_gate = gates.get("worker_result")
        effective = final_gate if final_gate is not None else worker_gate
        if effective is not True:
            return False
    return True


def build_worker_comparison(rows: Sequence[Mapping[str, object]]) -> dict[str, object]:
    """Compare worker profiles across (config, task_category, complexity) with gated Pareto front."""
    observations = [_row_to_observation(r, quality_key="quality_final_result") for r in rows]
    profiles_data = build_profiles(observations, group_by=("config", "task_category", "complexity"))
    table_rows = profile_table(profiles_data)

    rows_by_key: dict[str, list[Mapping[str, object]]] = defaultdict(list)
    for row in rows:
        key = json.dumps(
            {
                "config": {field: row.get(field) for field in _CONFIG_FIELDS},
                "task_category": row.get("task_category"),
                "complexity": row.get("complexity"),
            },
            sort_keys=True,
        )
        rows_by_key[key].append(row)

    points: list[dict[str, object]] = []
    labels: list[str] = []
    for profile in profiles_data["profiles"]:
        key_obj = profile["key"]
        key_str = json.dumps(key_obj, sort_keys=True)
        grp_rows = rows_by_key.get(key_str, [])
        gates_ok = _group_gates_passed(grp_rows)
        metrics = profile["metrics"]
        points.append({
            "verified_rate": metrics["verified_success"]["rate"],
            "median_duration_s": metrics["duration_s"]["median"],
            "premium_tokens_mean": metrics["premium_tokens"]["mean"],
            "acceptance_passed": gates_ok,
            "security_passed": gates_ok,
        })
        cfg = key_obj["config"]
        cfg_label = "|".join("?" if cfg[f] is None else str(cfg[f]) for f in _CONFIG_FIELDS)
        labels.append(f"{cfg_label}@{key_obj['task_category'] or '?'}[{key_obj['complexity'] or '?'}]")

    front_indices, unknown_indices = pareto_front(points, _PARETO_OBJECTIVES, gates=_PARETO_GATES)
    result: dict[str, object] = {
        "profiles": table_rows,
        "pareto": {
            "objectives": dict(_PARETO_OBJECTIVES),
            "gates": list(_PARETO_GATES),
            "non_dominated": [{"index": idx, "label": labels[idx]} for idx in front_indices],
            "non_dominated_indices": front_indices,
            "non_dominated_labels": [labels[idx] for idx in front_indices],
            "unknown_objectives_indices": unknown_indices,
            "note": _PARETO_NOTE,
        },
    }
    return cast("dict[str, object]", _sort_keys_recursive(result))


def _fmt_val(val: object) -> str:
    if val is None:
        return "null"
    if isinstance(val, float):
        return f"{val:.4f}"
    return str(val)


def render_text(report: Mapping[str, object]) -> str:
    """Render a compact (<= 40 lines) human-readable evaluation, worker, or timing report."""
    lines: list[str] = []
    if "groups" in report:
        groups = cast("Mapping[str, Mapping[str, object]]", report["groups"])
        lines.append(f"Evaluation Report (group_by={report['group_by']}, n_workflows={report['n_workflows']})")
        if not groups:
            lines.append("  (no workflows)")
        for gkey, grp in sorted(groups.items())[:12]:
            vs = cast("Mapping[str, object]", grp["verified_success"])
            fp = cast("Mapping[str, object]", grp["first_pass"])
            prem = cast("Mapping[str, object]", grp["premium_tokens"])
            gates = cast("Mapping[str, object]", grp["mandatory_gate_failures"])
            lines.append(
                f"  {gkey}: n={grp['n_workflows']} verified={_fmt_val(vs['rate'])}(n={vs['n_known']}) "
                f"first_pass={_fmt_val(fp['rate'])}(n={fp['n_known']}) "
                f"prem_mean={_fmt_val(prem['mean'])} gate_fails={gates['total']}"
            )
    elif "pareto" in report:
        profiles = cast("Sequence[Mapping[str, object]]", report["profiles"])
        pareto = cast("Mapping[str, object]", report["pareto"])
        non_dom = cast("Sequence[str]", pareto["non_dominated_labels"])
        lines.append(f"Worker Comparison (profiles={len(profiles)})")
        lines.append(f"  note: {pareto['note']}")
        lines.append(f"  non_dominated={len(non_dom)}: {', '.join(non_dom[:5]) or 'none'}")
        for idx, row in enumerate(profiles[:12]):
            lines.append(
                f"  [{idx}] {row.get('config.model') or '?'}/{row.get('task_category') or '?'} "
                f"n={row.get('n_observations')} verified={_fmt_val(row.get('verified_success.rate'))} "
                f"dur_med={_fmt_val(row.get('duration_s.median'))}"
            )
    else:
        wexec = cast("Mapping[str, object]", report.get("worker_execution") or {})
        lines.append(f"Timing Report (workflow_id={report.get('workflow_id') or 'all'})")
        lines.append(
            f"  wall_ms={_fmt_val(report.get('workflow_wall_ms'))} "
            f"(basis={report.get('workflow_wall_basis') or 'unknown'})"
        )
        lines.append(
            f"  worker_union_ms={_fmt_val(wexec.get('union_ms'))} "
            f"worker_sum_ms={_fmt_val(wexec.get('sum_ms'))} "
            f"parallelism={_fmt_val(wexec.get('effective_parallelism'))}"
        )
        lines.append(
            f"  critical_path_ms={_fmt_val(report.get('critical_path_ms'))} "
            f"idle_ms={_fmt_val(report.get('idle_ms'))}"
        )
    return "\n".join(lines[:40])


def render_csv(report: Mapping[str, object]) -> str:
    """Render flat CSV rows with CSV formula-injection guard."""
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")

    if "groups" in report:
        writer.writerow(["group", "metric", "value", "n_known", "basis"])
        groups = cast("Mapping[str, Mapping[str, object]]", report["groups"])
        for gkey, grp in sorted(groups.items()):
            for mname in ("verified_success", "first_pass"):
                m = cast("Mapping[str, object]", grp[mname])
                writer.writerow([_csv_safe(col) for col in (gkey, f"{mname}.rate", m["rate"], m["n_known"], "measured")])
            for mname in ("interventions", "retries", "premium_tokens", "worker_tokens", "energy_j"):
                m = cast("Mapping[str, object]", grp[mname])
                writer.writerow([_csv_safe(col) for col in (gkey, f"{mname}.mean", m["mean"], m["n_known"], "measured")])
            for subj in ("quality_worker_result", "quality_final_result"):
                qmap = cast("Mapping[str, Mapping[str, object]]", grp[subj])
                for dim, qstats in sorted(qmap.items()):
                    writer.writerow([
                        _csv_safe(col)
                        for col in (gkey, f"{subj}.{dim}.mean", qstats["mean"], qstats["n_known"], "measured")
                    ])
            cost = cast("Mapping[str, Mapping[str, object]]", grp["cost"])
            for cname in ("client_reported_usd", "metered_usd", "api_equivalent"):
                c = cost[cname]
                row_vals = (gkey, f"cost.{cname}.total", c["total"], c["n_known"], c["basis"])
                writer.writerow([_csv_safe(col) for col in row_vals])
            timing = cast("Mapping[str, Mapping[str, object]]", grp["timing"])
            for tname in ("workflow_wall_s", "worker_execution_s", "effective_parallelism"):
                t = timing[tname]
                med_vals = (gkey, f"timing.{tname}.median", t["median"], t["n_known"], "measured")
                p90_vals = (gkey, f"timing.{tname}.p90", t["p90"], t["n_known"], "measured")
                writer.writerow([_csv_safe(col) for col in med_vals])
                writer.writerow([_csv_safe(col) for col in p90_vals])
            gates = cast("Mapping[str, object]", grp["mandatory_gate_failures"])
            gate_vals = (gkey, "mandatory_gate_failures", gates["total"], grp["n_workflows"], "measured")
            writer.writerow([_csv_safe(col) for col in gate_vals])
    elif "pareto" in report:
        profiles = cast("Sequence[Mapping[str, object]]", report["profiles"])
        if not profiles:
            writer.writerow(["note"])
            pareto = cast("Mapping[str, object]", report["pareto"])
            writer.writerow([_csv_safe(pareto.get("note"))])
        else:
            columns = sorted({col for row in profiles for col in row})
            writer.writerow([_csv_safe(col) for col in columns])
            for row in profiles:
                writer.writerow([_csv_safe(row.get(col)) for col in columns])
    else:
        writer.writerow(["workflow_id", "metric", "value", "basis"])
        wf_id = report.get("workflow_id")
        wall_basis = report.get("workflow_wall_basis") or "unknown"
        writer.writerow([_csv_safe(col) for col in (wf_id, "workflow_wall_ms", report.get("workflow_wall_ms"), wall_basis)])
    return buf.getvalue()


class _EvalReportArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        self.exit(2, "Invalid report arguments; use --help.\n")


def _add_common_options(target: argparse.ArgumentParser, *, suppress: bool = False) -> None:
    default_unset = argparse.SUPPRESS if suppress else None
    if suppress:
        target.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="emit JSON report")
        target.add_argument("--csv", action="store_true", default=argparse.SUPPRESS, help="emit CSV report")
    else:
        target.add_argument("--json", action="store_true", help="emit JSON report")
        target.add_argument("--csv", action="store_true", help="emit CSV report")
    target.add_argument("--ledger", type=Path, default=default_unset, help="path to usage.sqlite3")
    target.add_argument("--database", type=Path, default=default_unset, help="path to telemetry database")
    target.add_argument("--prices", type=Path, default=default_unset, help="path to price catalog JSON")


def _build_parser() -> argparse.ArgumentParser:
    common: Any = argparse.ArgumentParser(add_help=False)
    _add_common_options(common, suppress=False)

    parser = _EvalReportArgumentParser(prog="frontierease report", description="Evaluation and worker reports")
    _add_common_options(parser, suppress=True)
    sub = parser.add_subparsers(dest="command", required=True)

    qual = sub.add_parser("quality", parents=[common], help="multidimensional quality and evaluation report")
    qual.add_argument("--by", choices=sorted(_VALID_GROUP_BY), default="workflow")
    sub.add_parser("workers", parents=[common], help="worker profile comparison and gated Pareto front")
    tmg = sub.add_parser("timing", parents=[common], help="timing breakdown")
    tmg.add_argument("--workflow", default=None, help="workflow_id to filter")
    return parser


def main(
    argv: list[str] | None = None,
    *,
    ledger_path: Path | None = None,
    telemetry_path: Path | None = None,
) -> int:
    """CLI entrypoint for evaluation, worker comparison, and timing reports."""
    effective_argv = sys.argv[1:] if argv is None else list(argv)
    if effective_argv and effective_argv[0] == "report":
        effective_argv = effective_argv[1:]

    parser = _build_parser()
    try:
        args = parser.parse_args(effective_argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    if getattr(args, "json", False) and getattr(args, "csv", False):
        print("Cannot combine --json and --csv.", file=sys.stderr)
        return 2
    if args.command == "timing" and getattr(args, "csv", False):
        print("--csv is only supported for quality and workers.", file=sys.stderr)
        return 2

    try:
        resolved_ledger, resolved_db = _resolve_paths(args, ledger_path, telemetry_path)
    except (ImportError, OSError):
        print("Unable to resolve ledger path.", file=sys.stderr)
        return 2

    if not resolved_ledger.is_file():
        print("Usage ledger does not exist.", file=sys.stderr)
        return 2

    try:
        load_catalog(args.prices)
    except (OSError, ValueError):
        print("Invalid price catalog.", file=sys.stderr)
        return 2

    try:
        store = EvaluationStore(resolved_ledger)
        if args.command == "timing":
            spans = store.spans(workflow_id=args.workflow)
            report: dict[str, object] = summarize_timing(spans, workflow_id=args.workflow)
        else:
            ledger = UsageLedger(resolved_ledger)
            events = ledger.events()
            events.extend(_load_worker_events(resolved_db))
            rows = build_workflow_rows(store, events)
            if args.command == "quality":
                report = build_eval_report(rows, group_by=args.by)
            else:
                report = build_worker_comparison(rows)
    except (OSError, sqlite3.Error, ValueError):
        print("Failed to read evaluation data.", file=sys.stderr)
        return 2

    if getattr(args, "json", False):
        print(json.dumps(report, allow_nan=False, sort_keys=True))
    elif getattr(args, "csv", False):
        sys.stdout.write(render_csv(report))
    else:
        print(render_text(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
