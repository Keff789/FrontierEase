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
from datetime import datetime, timezone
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
_VALID_ORIGINS: frozenset[str] = frozenset({"production", "benchmark", "all"})
_VALID_PERIODS: frozenset[str] = frozenset({"today", "week", "all"})
_DISTINGUISHING_CONFIG_FIELDS: tuple[str, ...] = (
    "runtime",
    "model",
    "model_version",
    "runtime_version",
    "reasoning_effort",
)
_PRODUCTION_SAVINGS: dict[str, str] = {"claim": "none", "reason": "no comparable baseline"}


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
        origin = "benchmark" if wf.arm is not None else "production"
        row: dict[str, object] = {
            "workflow_id": wf_id,
            "caller": wf.caller,
            "origin": origin,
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


def filter_workflow_rows(
    rows: Sequence[Mapping[str, object]],
    *,
    origin: str = "all",
    period: str = "all",
    now: str | None = None,
) -> list[dict[str, object]]:
    """Filter workflow rows by origin and UTC period (today or ISO week starting Monday)."""
    if origin not in _VALID_ORIGINS:
        raise ValueError(f"Unsupported origin: {origin!r}")
    if period not in _VALID_PERIODS:
        raise ValueError(f"Unsupported period: {period!r}")

    if now is not None:
        now_dt = _parse_ts(now)
        if now_dt is None:
            raise ValueError(f"Invalid --now timestamp: {now!r}")
    else:
        now_dt = datetime.now(timezone.utc)
    now_date = now_dt.date()
    now_iso_week = now_date.isocalendar()[:2]

    filtered: list[dict[str, object]] = []
    for row in rows:
        row_origin = row.get("origin") or ("benchmark" if row.get("arm") is not None else "production")
        if origin != "all" and row_origin != origin:
            continue
        if period != "all":
            dt = _parse_ts(cast("str | None", row.get("recorded_at")))
            if dt is None:
                continue
            row_date = dt.date()
            if period == "today" and row_date != now_date:
                continue
            if period == "week" and row_date.isocalendar()[:2] != now_iso_week:
                continue
        filtered.append(dict(row))
    return filtered


def _origin_counts(rows: Sequence[Mapping[str, object]]) -> dict[str, int]:
    benchmark = 0
    production = 0
    for row in rows:
        row_origin = row.get("origin") or ("benchmark" if row.get("arm") is not None else "production")
        if row_origin == "benchmark":
            benchmark += 1
        else:
            production += 1
    return {"benchmark": benchmark, "production": production}


def _coverage_entry(known: int, total: int) -> dict[str, object]:
    return {
        "known": known,
        "unknown": total - known,
        "total": total,
        "rate": (known / total) if total else None,
    }


def build_coverage(rows: Sequence[Mapping[str, object]]) -> dict[str, object]:
    """Compute workflow/task counts and known/unknown coverage without treating missing as zero or failure."""
    n_wf = len(rows)
    task_ids: set[str] = set()
    tech_known = 0
    review_known = 0
    verif_known = 0
    fp_known = 0
    timing_known = 0
    usage_known = 0
    energy_known = 0

    for row in rows:
        worker = cast("Mapping[str, object]", row.get("worker") or {})
        for tid in cast("Sequence[str]", worker.get("task_ids") or ()):
            task_ids.add(tid)
        disp = cast("Mapping[str, object]", row.get("disposition") or {})
        if disp.get("technical_success") is not None:
            tech_known += 1
        if disp.get("disposition", "not_evaluated") != "not_evaluated":
            review_known += 1
        if disp.get("artifact_correct") is not None:
            verif_known += 1
        if disp.get("first_pass_derived") is not None:
            fp_known += 1
        cov = cast("Mapping[str, object]", row.get("coverage") or {})
        if cov.get("has_timing") is True:
            timing_known += 1
        if cov.get("has_usage") is True:
            usage_known += 1
        if row.get("energy_j") is not None:
            energy_known += 1

    return {
        "workflows": n_wf,
        "tasks": len(task_ids),
        "technical_outcome": _coverage_entry(tech_known, n_wf),
        "caller_review": _coverage_entry(review_known, n_wf),
        "independent_verification": _coverage_entry(verif_known, n_wf),
        "first_pass": _coverage_entry(fp_known, n_wf),
        "timing_spans": _coverage_entry(timing_known, n_wf),
        "usage_events": _coverage_entry(usage_known, n_wf),
        "energy": _coverage_entry(energy_known, n_wf),
    }


def build_eval_report(
    rows: Sequence[Mapping[str, object]],
    *,
    group_by: str = "workflow",
    origin: str = "all",
    period: str = "all",
    now: str | None = None,
) -> dict[str, object]:
    """Group workflow rows and summarize multidimensional metrics without combining into one score."""
    if group_by not in _VALID_GROUP_BY:
        raise ValueError(f"Unsupported group_by: {group_by!r}")

    filtered_rows = filter_workflow_rows(rows, origin=origin, period=period, now=now)
    origin_counts = _origin_counts(filtered_rows)
    coverage = build_coverage(filtered_rows)

    grouped: dict[str, list[Mapping[str, object]]] = defaultdict(list)
    for row in filtered_rows:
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
        "origin": origin,
        "period": period,
        "n_workflows": len(filtered_rows),
        "origin_counts": origin_counts,
        "coverage": coverage,
        "groups": groups_out,
    }
    if origin == "production" or (origin == "all" and origin_counts["production"] > 0):
        result["savings"] = dict(_PRODUCTION_SAVINGS)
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


def _distinguishing_label(cfg: Mapping[str, object]) -> str:
    return "|".join("null" if cfg.get(f) is None else str(cfg.get(f)) for f in _DISTINGUISHING_CONFIG_FIELDS)


def build_worker_comparison(
    rows: Sequence[Mapping[str, object]],
    *,
    origin: str = "all",
    period: str = "all",
    now: str | None = None,
) -> dict[str, object]:
    """Compare worker profiles across (origin, config, task_category, complexity) with gated Pareto front."""
    filtered_rows = filter_workflow_rows(rows, origin=origin, period=period, now=now)
    origin_counts = _origin_counts(filtered_rows)
    coverage = build_coverage(filtered_rows)

    by_origin: dict[str, list[Mapping[str, object]]] = defaultdict(list)
    for row in filtered_rows:
        row_origin = str(row.get("origin") or ("benchmark" if row.get("arm") is not None else "production"))
        by_origin[row_origin].append(row)

    all_table_rows: list[dict[str, object]] = []
    points: list[dict[str, object]] = []
    labels: list[str] = []

    for row_origin in sorted(by_origin):
        orig_rows = by_origin[row_origin]
        observations = [_row_to_observation(r, quality_key="quality_final_result") for r in orig_rows]
        profiles_data = build_profiles(observations, group_by=("config", "task_category", "complexity"))
        orig_table_rows = profile_table(profiles_data)

        rows_by_key: dict[str, list[Mapping[str, object]]] = defaultdict(list)
        for orow in orig_rows:
            key = json.dumps(
                {
                    "config": {field: orow.get(field) for field in _CONFIG_FIELDS},
                    "task_category": orow.get("task_category"),
                    "complexity": orow.get("complexity"),
                },
                sort_keys=True,
            )
            rows_by_key[key].append(orow)

        for profile, table_row in zip(profiles_data["profiles"], orig_table_rows, strict=True):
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
            pareto_label = (
                f"{row_origin}:{cfg_label}@{key_obj['task_category'] or '?'}[{key_obj['complexity'] or '?'}]"
            )
            labels.append(pareto_label)
            display_label = (
                f"{row_origin}:{_distinguishing_label(cfg)}"
                f"@{key_obj['task_category'] or '?'}[{key_obj['complexity'] or '?'}]"
            )
            enriched_row = dict(table_row)
            enriched_row["origin"] = row_origin
            enriched_row["label"] = display_label
            if row_origin == "production":
                enriched_row["savings.claim"] = _PRODUCTION_SAVINGS["claim"]
                enriched_row["savings.reason"] = _PRODUCTION_SAVINGS["reason"]
            all_table_rows.append(enriched_row)

    columns = sorted({col for row in all_table_rows for col in row})
    normalized_rows = [{col: row.get(col) for col in columns} for row in all_table_rows]

    front_indices, unknown_indices = pareto_front(points, _PARETO_OBJECTIVES, gates=_PARETO_GATES)
    result: dict[str, object] = {
        "origin": origin,
        "period": period,
        "origin_counts": origin_counts,
        "coverage": coverage,
        "profiles": normalized_rows,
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
    if origin == "production" or (origin == "all" and origin_counts["production"] > 0):
        result["savings"] = dict(_PRODUCTION_SAVINGS)
    return cast("dict[str, object]", _sort_keys_recursive(result))


def _event_summary(ev: UsageEvent) -> dict[str, object]:
    return {
        "source": ev.source,
        "caller": ev.caller,
        "role": ev.role,
        "session_id": ev.session_id,
        "request_id": ev.request_id,
        "task_id": ev.task_id,
        "model": ev.model,
        "scope": ev.scope,
        "input_tokens": ev.input_tokens,
        "cache_read_tokens": ev.cache_read_tokens,
        "cache_write_tokens": ev.cache_write_tokens,
        "output_tokens": ev.output_tokens,
        "requests": ev.requests,
        "duration_ms": ev.duration_ms,
        "cost_usd": ev.cost_usd,
        "cost_kind": ev.cost_kind,
        "timestamp": ev.timestamp,
    }


def build_timing_report(
    store: EvaluationStore,
    events: list[UsageEvent],
    *,
    workflow_id: str | None = None,
    origin: str = "all",
    period: str = "all",
    now: str | None = None,
) -> dict[str, object]:
    """Build a timing summary filtered by workflow_id, origin, and UTC period with coverage and origin counts."""
    rows = build_workflow_rows(store, events)
    if workflow_id is not None:
        rows = [r for r in rows if r.get("workflow_id") == workflow_id]
    filtered_rows = filter_workflow_rows(rows, origin=origin, period=period, now=now)
    matched_wf_ids = {cast(str, r["workflow_id"]) for r in filtered_rows}

    all_spans = store.spans(workflow_id=workflow_id)
    if origin != "all" or period != "all":
        spans = [s for s in all_spans if s.workflow_id in matched_wf_ids]
    else:
        spans = all_spans

    summary = summarize_timing(spans, workflow_id=workflow_id)
    summary["origin"] = origin
    summary["period"] = period
    summary["origin_counts"] = _origin_counts(filtered_rows)
    summary["coverage"] = build_coverage(filtered_rows)
    return cast("dict[str, object]", _sort_keys_recursive(summary))


def build_workflow_report(store: EvaluationStore, events: list[UsageEvent], workflow_id: str) -> dict[str, object]:
    """Build a detailed, deterministic report for a single workflow_id."""
    wf = next((w for w in store.workflows() if w.workflow_id == workflow_id), None) or WorkflowRecord(
        workflow_id=workflow_id
    )
    origin = "benchmark" if wf.arm is not None else "production"
    wc = wf.worker_config
    worker_config: dict[str, object] = {f: getattr(wc, f) for f in _CONFIG_FIELDS}
    worker_config["label"] = wc.label()

    wf_quality = store.quality(workflow_id=workflow_id)
    wf_dispositions = store.dispositions(workflow_id=workflow_id)
    wf_interventions = store.interventions(workflow_id=workflow_id)
    wf_spans = store.spans(workflow_id=workflow_id)
    wf_reqs = store.requirements(workflow_id=workflow_id)

    wf_task_ids: set[str] = {d.task_id for d in wf_dispositions}
    for item_list in (wf_quality, wf_interventions, wf_spans, wf_reqs):
        for item in item_list:
            if item.task_id is not None:
                wf_task_ids.add(item.task_id)

    dispositions_out = [
        {
            "task_id": d.task_id,
            "technical_success": d.technical_success,
            "disposition": d.disposition,
            "artifact_correct": d.artifact_correct,
            "first_pass": derive_first_pass(d.task_id, store),
            "recorded_at": d.recorded_at,
        }
        for d in sorted(wf_dispositions, key=lambda item: (item.task_id, item.recorded_at or ""))
    ]

    requirements_out = [
        {
            "contract_sha256": r.contract_sha256,
            "requirement_id": r.requirement_id,
            "mandatory": r.mandatory,
            "satisfied": r.satisfied,
            "task_id": r.task_id,
            "attribution": r.attribution,
        }
        for r in sorted(wf_reqs, key=lambda item: (item.contract_sha256, item.requirement_id, item.task_id or ""))
    ]

    timing_summary = summarize_timing(wf_spans, workflow_id=workflow_id)
    view_side = timing_summary.get("view_side")
    view_by_kind = (
        cast("Mapping[str, Mapping[str, object]]", timing_summary[view_side]["by_kind"])
        if view_side in ("client", "server")
        else {}
    )
    timing_out: dict[str, object] = {
        **timing_summary,
        "blocking_wait_union_ms": view_by_kind.get("primary_blocking_wait", {}).get("union_ms"),
        "queue_union_ms": view_by_kind.get("queue", {}).get("union_ms"),
        "queue_sum_ms": view_by_kind.get("queue", {}).get("total_ms"),
    }

    raw_caller = [ev for ev in events if ev.role == "caller" and ev.workflow_id == workflow_id]
    caller_events, _ = _deoverlap_events(raw_caller)
    caller_events.sort(key=lambda ev: (ev.timestamp or "", ev.request_id or "", ev.session_id or ""))
    prem_tokens, prem_total, prem_reqs = _summarize_event_tokens(caller_events)

    worker_evts = [
        ev
        for ev in events
        if ev.role == "worker"
        and ((ev.task_id is not None and ev.task_id in wf_task_ids) or ev.workflow_id == workflow_id)
    ]
    worker_evts.sort(key=lambda ev: (ev.timestamp or "", ev.request_id or "", ev.task_id or ""))
    worker_tokens, worker_total, worker_reqs = _summarize_event_tokens(worker_evts)
    all_wf_events = [*caller_events, *worker_evts]

    report: dict[str, object] = {
        "identity": {
            "workflow_id": workflow_id,
            "caller": wf.caller,
            "project_id": wf.project_id,
            "origin": origin,
            "arm": wf.arm,
            "task_category": wf.task_category,
            "complexity": wf.complexity,
            "recorded_at": wf.recorded_at,
            "worker_config": worker_config,
        },
        "dispositions": dispositions_out,
        "interventions": {
            "total": len(wf_interventions),
            **_summarize_interventions(wf_interventions),
        },
        "quality": {
            "worker_result": _quality_by_subject(wf_quality, "worker_result"),
            "final_result": _quality_by_subject(wf_quality, "final_result"),
        },
        "requirements": requirements_out,
        "timing": timing_out,
        "usage_events": {
            "total_events": len(all_wf_events),
            "caller": {
                "events": [_event_summary(ev) for ev in caller_events],
                "tokens": prem_tokens,
                "total_tokens": prem_total,
                "requests": prem_reqs,
            },
            "worker": {
                "events": [_event_summary(ev) for ev in worker_evts],
                "tokens": worker_tokens,
                "total_tokens": worker_total,
                "requests": worker_reqs,
            },
            "cost": _workflow_costs(all_wf_events),
            "energy_j": _extract_energy_j(all_wf_events),
        },
    }
    return cast("dict[str, object]", _sort_keys_recursive(report))


def _fmt_val(val: object) -> str:
    if val is None:
        return "null"
    if isinstance(val, float):
        return f"{val:.4f}"
    return str(val)


def _fmt_cov_line(coverage: Mapping[str, object]) -> str:
    def _part(label: str, key: str) -> str:
        entry = cast("Mapping[str, object]", coverage.get(key) or {})
        return f"{label}={entry.get('known', 0)}/{entry.get('total', 0)}(unk={entry.get('unknown', 0)})"

    parts = [
        f"workflows={coverage.get('workflows', 0)}",
        f"tasks={coverage.get('tasks', 0)}",
        _part("tech", "technical_outcome"),
        _part("review", "caller_review"),
        _part("verified", "independent_verification"),
        _part("first_pass", "first_pass"),
        _part("timing", "timing_spans"),
        _part("usage", "usage_events"),
        _part("energy", "energy"),
    ]
    return "  coverage: " + " ".join(parts)


def _fmt_origins_line(report: Mapping[str, object]) -> str:
    counts = cast("Mapping[str, object]", report.get("origin_counts") or {})
    return f"  origins: production={counts.get('production', 0)} benchmark={counts.get('benchmark', 0)}"


def _worker_text_label(row: Mapping[str, object]) -> str:
    if isinstance(row.get("label"), str) and row["label"]:
        return str(row["label"])
    cfg_vals = "|".join(
        "null" if row.get(f"config.{f}") is None else str(row.get(f"config.{f}"))
        for f in _DISTINGUISHING_CONFIG_FIELDS
    )
    origin = row.get("origin") or "?"
    return f"{origin}:{cfg_vals}@{row.get('task_category') or '?'}[{row.get('complexity') or '?'}]"


def render_text(report: Mapping[str, object]) -> str:
    """Render a compact (<= 40 lines) human-readable evaluation, worker, timing, or workflow report."""
    lines: list[str] = []
    if "groups" in report:
        groups = cast("Mapping[str, Mapping[str, object]]", report["groups"])
        lines.append(
            f"Evaluation Report (group_by={report['group_by']}, n_workflows={report['n_workflows']}, "
            f"origin={report.get('origin', 'all')}, period={report.get('period', 'all')})"
        )
        if "origin_counts" in report:
            lines.append(_fmt_origins_line(report))
        if "coverage" in report:
            lines.append(_fmt_cov_line(cast("Mapping[str, object]", report["coverage"])))
        if "savings" in report:
            sav = cast("Mapping[str, object]", report["savings"])
            lines.append(f"  savings: claim={sav.get('claim')} reason={sav.get('reason')}")
        if not groups:
            lines.append("  (no workflows)")
        for gkey, grp in sorted(groups.items())[:12]:
            vs = cast("Mapping[str, object]", grp["verified_success"])
            fp = cast("Mapping[str, object]", grp["first_pass"])
            prem = cast("Mapping[str, object]", grp["premium_tokens"])
            gates = cast("Mapping[str, object]", grp["mandatory_gate_failures"])
            lines.append(
                f"  {gkey}: n={grp['n_workflows']} verified={_fmt_val(vs['rate'])}({vs['k']}/{vs['n']}) "
                f"first_pass={_fmt_val(fp['rate'])}({fp['k']}/{fp['n']}) "
                f"prem_mean={_fmt_val(prem['mean'])} gate_fails={gates['total']}"
            )
    elif "pareto" in report:
        profiles = cast("Sequence[Mapping[str, object]]", report["profiles"])
        pareto = cast("Mapping[str, object]", report["pareto"])
        non_dom = cast("Sequence[str]", pareto["non_dominated_labels"])
        lines.append(
            f"Worker Comparison (profiles={len(profiles)}, "
            f"origin={report.get('origin', 'all')}, period={report.get('period', 'all')})"
        )
        if "origin_counts" in report:
            lines.append(_fmt_origins_line(report))
        if "coverage" in report:
            lines.append(_fmt_cov_line(cast("Mapping[str, object]", report["coverage"])))
        if "savings" in report:
            sav = cast("Mapping[str, object]", report["savings"])
            lines.append(f"  savings: claim={sav.get('claim')} reason={sav.get('reason')}")
        lines.append(f"  note: {pareto['note']}")
        lines.append(f"  non_dominated={len(non_dom)}: {', '.join(non_dom[:5]) or 'none'}")
        for idx, row in enumerate(profiles[:12]):
            lines.append(
                f"  [{idx}] {_worker_text_label(row)} "
                f"n={row.get('n_observations')} verified={_fmt_val(row.get('verified_success.rate'))}"
                f"({row.get('verified_success.k')}/{row.get('verified_success.n')}) "
                f"dur_med={_fmt_val(row.get('duration_s.median'))}"
            )
    elif "identity" in report:
        ident = cast("Mapping[str, object]", report["identity"])
        wc = cast("Mapping[str, object]", ident["worker_config"])
        disp_list = cast("Sequence[Mapping[str, object]]", report["dispositions"])
        interv = cast("Mapping[str, object]", report["interventions"])
        qual = cast("Mapping[str, Mapping[str, Mapping[str, object]]]", report["quality"])
        reqs = cast("Sequence[Mapping[str, object]]", report["requirements"])
        timing = cast("Mapping[str, object]", report["timing"])
        wexec = cast("Mapping[str, object]", timing.get("worker_execution") or {})
        usage = cast("Mapping[str, object]", report["usage_events"])

        lines.append(f"Workflow Report (workflow_id={ident['workflow_id']})")
        lines.append(
            f"  identity: origin={_fmt_val(ident.get('origin'))} caller={_fmt_val(ident.get('caller'))} "
            f"project={_fmt_val(ident.get('project_id'))} category={_fmt_val(ident.get('task_category'))} "
            f"complexity={_fmt_val(ident.get('complexity'))}"
        )
        lines.append(f"  worker_config: {_distinguishing_label(wc)}")
        if disp_list:
            for d in disp_list[:6]:
                lines.append(
                    f"  task {d['task_id']}: tech={_fmt_val(d.get('technical_success'))} "
                    f"disp={_fmt_val(d.get('disposition'))} first_pass={_fmt_val(d.get('first_pass'))}"
                )
        else:
            lines.append("  dispositions: null")
        by_kind = cast("Mapping[str, int]", interv.get("by_kind") or {})
        kind_str = ", ".join(f"{k}={v}" for k, v in sorted(by_kind.items())) or "none"
        lines.append(f"  interventions: total={interv.get('total', 0)} ({kind_str})")
        for subj in ("worker_result", "final_result"):
            qmap = qual.get(subj, {})
            qstr = ", ".join(f"{dim}={_fmt_val(entry.get('value'))}" for dim, entry in sorted(qmap.items())) or "null"
            lines.append(f"  quality.{subj}: {qstr}")
        req_str = ", ".join(f"{r['requirement_id']}:{_fmt_val(r.get('satisfied'))}" for r in reqs[:8]) or "null"
        lines.append(f"  requirements: {req_str}")
        lines.append(
            f"  timing: wall_ms={_fmt_val(timing.get('workflow_wall_ms'))} "
            f"basis={_fmt_val(timing.get('workflow_wall_basis'))} side={_fmt_val(timing.get('view_side'))} "
            f"worker_sum_ms={_fmt_val(wexec.get('sum_ms'))} worker_union_ms={_fmt_val(wexec.get('union_ms'))} "
            f"parallelism={_fmt_val(wexec.get('effective_parallelism'))} "
            f"blocking_wait_union_ms={_fmt_val(timing.get('blocking_wait_union_ms'))} "
            f"queue_union_ms={_fmt_val(timing.get('queue_union_ms'))}"
        )
        lines.append(
            f"  usage_events: total={usage.get('total_events', 0)} "
            f"caller_tokens={_fmt_val(cast('Mapping[str, object]', usage['caller']).get('total_tokens'))} "
            f"worker_tokens={_fmt_val(cast('Mapping[str, object]', usage['worker']).get('total_tokens'))} "
            f"energy_j={_fmt_val(usage.get('energy_j'))}"
        )
    else:
        wexec = cast("Mapping[str, object]", report.get("worker_execution") or {})
        lines.append(
            f"Timing Report (workflow_id={report.get('workflow_id') or 'all'}, "
            f"origin={report.get('origin', 'all')}, period={report.get('period', 'all')})"
        )
        if "origin_counts" in report:
            lines.append(_fmt_origins_line(report))
        if "coverage" in report:
            lines.append(_fmt_cov_line(cast("Mapping[str, object]", report["coverage"])))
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
    row_vals: tuple[object, ...]
    timing: Mapping[str, object] | Mapping[str, Mapping[str, object]]
    wall_basis: object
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
    elif "identity" in report:
        writer.writerow(["workflow_id", "section", "metric", "value", "basis"])
        ident = cast("Mapping[str, object]", report["identity"])
        wf_id = ident.get("workflow_id")
        for key in ("origin", "caller", "project_id", "task_category", "complexity", "recorded_at"):
            writer.writerow([_csv_safe(col) for col in (wf_id, "identity", key, ident.get(key), "measured")])
        wc = cast("Mapping[str, object]", ident.get("worker_config") or {})
        writer.writerow([_csv_safe(col) for col in (wf_id, "identity", "worker_config", wc.get("label"), "measured")])
        for d in cast("Sequence[Mapping[str, object]]", report["dispositions"]):
            tid = d["task_id"]
            for key in ("technical_success", "disposition", "artifact_correct", "first_pass"):
                row_vals = (wf_id, "disposition", f"{tid}.{key}", d.get(key), "measured")
                writer.writerow([_csv_safe(col) for col in row_vals])
        interv = cast("Mapping[str, object]", report["interventions"])
        writer.writerow([_csv_safe(col) for col in (wf_id, "interventions", "total", interv.get("total"), "measured")])
        for kind, cnt in sorted(cast("Mapping[str, int]", interv.get("by_kind") or {}).items()):
            writer.writerow([_csv_safe(col) for col in (wf_id, "interventions", f"kind.{kind}", cnt, "measured")])
        qual = cast("Mapping[str, Mapping[str, Mapping[str, object]]]", report["quality"])
        for subj in ("worker_result", "final_result"):
            for dim, entry in sorted(qual.get(subj, {}).items()):
                row_vals = (wf_id, f"quality.{subj}", dim, entry.get("value"), entry.get("basis") or "unknown")
                writer.writerow([_csv_safe(col) for col in row_vals])
        for req in cast("Sequence[Mapping[str, object]]", report["requirements"]):
            row_vals = (wf_id, "requirement", req["requirement_id"], req.get("satisfied"), "measured")
            writer.writerow([_csv_safe(col) for col in row_vals])
        timing = cast("Mapping[str, object]", report["timing"])
        wexec = cast("Mapping[str, object]", timing.get("worker_execution") or {})
        wall_basis = timing.get("workflow_wall_basis") or "unknown"
        timing_rows = (
            ("workflow_wall_ms", timing.get("workflow_wall_ms")),
            ("view_side", timing.get("view_side")),
            ("worker_sum_ms", wexec.get("sum_ms")),
            ("worker_union_ms", wexec.get("union_ms")),
            ("effective_parallelism", wexec.get("effective_parallelism")),
            ("blocking_wait_union_ms", timing.get("blocking_wait_union_ms")),
            ("queue_union_ms", timing.get("queue_union_ms")),
        )
        for tkey, tval in timing_rows:
            writer.writerow([_csv_safe(col) for col in (wf_id, "timing", tkey, tval, wall_basis)])
        usage = cast("Mapping[str, object]", report["usage_events"])
        caller_u = cast("Mapping[str, object]", usage["caller"])
        worker_u = cast("Mapping[str, object]", usage["worker"])
        usage_rows = (
            ("total_events", usage.get("total_events")),
            ("caller.total_tokens", caller_u.get("total_tokens")),
            ("worker.total_tokens", worker_u.get("total_tokens")),
            ("energy_j", usage.get("energy_j")),
        )
        for ukey, uval in usage_rows:
            writer.writerow([_csv_safe(col) for col in (wf_id, "usage_events", ukey, uval, "measured")])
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


def _add_filter_options(target: argparse.ArgumentParser) -> None:
    target.add_argument(
        "--origin",
        choices=sorted(_VALID_ORIGINS),
        default="all",
        help="filter by origin (production, benchmark, or all)",
    )
    target.add_argument(
        "--period",
        choices=sorted(_VALID_PERIODS),
        default="all",
        help="filter by UTC period (today, week, or all)",
    )
    target.add_argument("--now", default=None, help=argparse.SUPPRESS)


def _build_parser() -> argparse.ArgumentParser:
    common: Any = argparse.ArgumentParser(add_help=False)
    _add_common_options(common, suppress=False)

    parser = _EvalReportArgumentParser(prog="frontierease report", description="Evaluation and worker reports")
    _add_common_options(parser, suppress=True)
    sub = parser.add_subparsers(dest="command", required=True)

    qual = sub.add_parser("quality", parents=[common], help="multidimensional quality and evaluation report")
    qual.add_argument("--by", choices=sorted(_VALID_GROUP_BY), default="workflow")
    _add_filter_options(qual)

    wrk = sub.add_parser("workers", parents=[common], help="worker profile comparison and gated Pareto front")
    _add_filter_options(wrk)

    tmg = sub.add_parser("timing", parents=[common], help="timing breakdown")
    tmg.add_argument("--workflow", default=None, help="workflow_id to filter")
    _add_filter_options(tmg)

    wf_cmd = sub.add_parser("workflow", parents=[common], help="single workflow evaluation report")
    wf_cmd.add_argument("workflow_id", help="workflow_id to inspect")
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
        print("--csv is only supported for quality, workers, and workflow.", file=sys.stderr)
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
        ledger = UsageLedger(resolved_ledger)
        events = ledger.events()
        events.extend(_load_worker_events(resolved_db))
        if args.command == "timing":
            report: dict[str, object] = build_timing_report(
                store,
                events,
                workflow_id=args.workflow,
                origin=args.origin,
                period=args.period,
                now=args.now,
            )
        elif args.command == "workflow":
            report = build_workflow_report(store, events, args.workflow_id)
        else:
            rows = build_workflow_rows(store, events)
            if args.command == "quality":
                report = build_eval_report(
                    rows,
                    group_by=args.by,
                    origin=args.origin,
                    period=args.period,
                    now=args.now,
                )
            else:
                report = build_worker_comparison(
                    rows,
                    origin=args.origin,
                    period=args.period,
                    now=args.now,
                )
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
