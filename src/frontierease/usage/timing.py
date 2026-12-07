"""Pure timing aggregations over ``TimeSpan`` intervals.

Client-side and server-side measurements are always kept in separate sections; no aggregation here merges or sums
across sides. Every metric derived from spans is ``None`` when its inputs are unknown, never a misleading ``0``.
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from datetime import datetime, timezone
from typing import Any

from .evaluation import TimeSpan

_MILLIS_PER_SECOND = 1000.0
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_BASIS_NAMES = ("measured", "estimated", "subjective", "unknown")
_CRITICAL_KINDS = {"primary_active", "primary_blocking_wait", "verification", "rework", "retry"}


def _validate(span: TimeSpan) -> None:
    if not math.isfinite(span.start_ms) or not math.isfinite(span.end_ms):
        raise ValueError(f"non-finite span bounds for {span.kind!r}: ({span.start_ms!r}, {span.end_ms!r})")
    if span.end_ms < span.start_ms:
        raise ValueError(f"span {span.kind!r} ends ({span.end_ms!r}) before it starts ({span.start_ms!r})")


def merge_intervals(spans: Iterable[TimeSpan]) -> list[tuple[float, float]]:
    """Merge validated spans into sorted intervals; touching intervals are combined."""
    intervals: list[tuple[float, float]] = []
    for span in spans:
        _validate(span)
        intervals.append((span.start_ms, span.end_ms))
    intervals.sort(key=lambda item: (item[0], item[1]))
    merged: list[tuple[float, float]] = []
    for start, end in intervals:
        if merged and start <= merged[-1][1]:
            previous_start, previous_end = merged[-1]
            merged[-1] = (previous_start, max(previous_end, end))
        else:
            merged.append((start, end))
    return merged


def _coverage(intervals: list[tuple[float, float]]) -> float:
    return float(sum(end - start for start, end in intervals))


def union_ms(spans: Iterable[TimeSpan]) -> float:
    """Wall-clock coverage of the intervals, overlapping time counted once."""
    return _coverage(merge_intervals(spans))


def sum_ms(spans: Iterable[TimeSpan]) -> float:
    """Total span duration, overlapping time counted once per span (may exceed wall coverage)."""
    total = 0.0
    for span in spans:
        _validate(span)
        total += span.end_ms - span.start_ms
    return float(total)


def _quantile(sorted_values: list[float], q: float) -> float:
    if len(sorted_values) == 1:
        return float(sorted_values[0])
    position = (len(sorted_values) - 1) * q
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return float(sorted_values[lower])
    fraction = position - lower
    return float(sorted_values[lower] + (sorted_values[upper] - sorted_values[lower]) * fraction)


def percentiles(values: list[float], min_n: int = 5) -> dict[str, float | int | None]:
    """Describe a sample with median/p90/p95; those values are ``None`` below ``min_n`` observations."""
    for value in values:
        if not math.isfinite(value):
            raise ValueError(f"non-finite percentile input: {value!r}")
    ordered = sorted(float(value) for value in values)
    n = len(ordered)
    enough = n >= min_n and n > 0
    return {
        "n": n,
        "median": _quantile(ordered, 0.5) if enough else None,
        "p90": _quantile(ordered, 0.9) if enough else None,
        "p95": _quantile(ordered, 0.95) if enough else None,
    }


def _kind_section(spans: list[TimeSpan]) -> dict[str, dict[str, Any]]:
    grouped: dict[str, list[TimeSpan]] = {}
    for span in spans:
        grouped.setdefault(span.kind, []).append(span)
    section: dict[str, dict[str, Any]] = {}
    for kind in sorted(grouped):
        kind_spans = grouped[kind]
        basis_counts = {name: 0 for name in _BASIS_NAMES}
        for span in kind_spans:
            basis_counts[span.basis if span.basis in basis_counts else "unknown"] += 1
        section[kind] = {
            "count": len(kind_spans),
            "total_ms": sum_ms(kind_spans),
            "union_ms": union_ms(kind_spans),
            "basis_counts": basis_counts,
        }
    return section


def _side_section(spans: list[TimeSpan]) -> dict[str, Any]:
    return {"by_kind": _kind_section(spans)}


def _worker_execution(worker_spans: list[TimeSpan]) -> dict[str, Any]:
    if not worker_spans:
        return {
            "count": 0,
            "sum_ms": None,
            "union_ms": None,
            "overlap_ms": None,
            "effective_parallelism": None,
        }
    total = sum_ms(worker_spans)
    coverage = union_ms(worker_spans)
    return {
        "count": len(worker_spans),
        "sum_ms": total,
        "union_ms": coverage,
        "overlap_ms": total - coverage,
        "effective_parallelism": total / coverage if coverage > 0 else None,
    }


def _critical_path(client_spans: list[TimeSpan]) -> float | None:
    intervals = [(span.start_ms, span.end_ms) for span in client_spans if span.kind in _CRITICAL_KINDS]
    wait_intervals = [(span.start_ms, span.end_ms) for span in client_spans if span.kind == "primary_blocking_wait"]
    if wait_intervals:
        waits = _merge_raw(wait_intervals)
        for span in client_spans:
            if span.kind != "worker_execution":
                continue
            for wait_start, wait_end in waits:
                overlap_start = max(span.start_ms, wait_start)
                overlap_end = min(span.end_ms, wait_end)
                if overlap_end > overlap_start:
                    intervals.append((overlap_start, overlap_end))
    if not intervals:
        return None
    return _coverage(_merge_raw(intervals))


def _merge_raw(intervals: Iterable[tuple[float, float]]) -> list[tuple[float, float]]:
    ordered = sorted(intervals, key=lambda item: (item[0], item[1]))
    merged: list[tuple[float, float]] = []
    for start, end in ordered:
        if merged and start <= merged[-1][1]:
            previous_start, previous_end = merged[-1]
            merged[-1] = (previous_start, max(previous_end, end))
        else:
            merged.append((start, end))
    return merged


def summarize_timing(spans: list[TimeSpan], workflow_id: str | None = None) -> dict[str, Any]:
    """Summarize one workflow's spans with client and server sections kept strictly separate."""
    validated = list(spans)
    for span in validated:
        _validate(span)
    client_spans = [span for span in validated if span.side == "client"]
    server_spans = [span for span in validated if span.side == "server"]

    # Client spans describe the caller's view. Without them (everyday MCP use records only what the FrontierEase
    # server observes) the server spans are summarized instead and labelled as such; the two are never mixed.
    view = client_spans or server_spans
    view_side = "client" if client_spans else ("server" if server_spans else None)
    workflow_spans = [span for span in view if span.kind == "workflow"]
    if len(workflow_spans) == 1:
        wall_ms: float | None = workflow_spans[0].end_ms - workflow_spans[0].start_ms
        wall_basis: str | None = "measured"
    elif view:
        wall_ms = union_ms(view)
        wall_basis = "derived" if view_side == "client" else "server_derived"
    else:
        wall_ms = None
        wall_basis = None

    worker_spans = [span for span in view if span.kind == "worker_execution"]
    worker_execution = _worker_execution(worker_spans)
    critical_path_ms = _critical_path(view)
    idle_ms = wall_ms - critical_path_ms if wall_ms is not None and critical_path_ms is not None else None

    return {
        "workflow_id": workflow_id,
        "client": _side_section(client_spans),
        "server": _side_section(server_spans),
        "workflow_wall_ms": wall_ms,
        "workflow_wall_basis": wall_basis,
        "view_side": view_side,
        "worker_execution": worker_execution,
        "critical_path_ms": critical_path_ms,
        "idle_ms": idle_ms,
    }


def _field(source: Any, name: str, default: Any = None) -> Any:
    if isinstance(source, dict):
        return source.get(name, default)
    return getattr(source, name, default)


def _parse_ms(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        moment = value
    elif isinstance(value, bool):
        return None
    elif isinstance(value, (int, float)):
        return float(value)
    elif isinstance(value, str):
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        moment = datetime.fromisoformat(text)
    else:
        raise ValueError(f"unsupported timestamp: {value!r}")
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return (moment - _EPOCH).total_seconds() * _MILLIS_PER_SECOND


def _metric(metrics: Any, name: str) -> float | None:
    value = _field(metrics, name)
    if value is None:
        return None
    return float(value)


def _make_span(
    kind: str,
    start_ms: float,
    end_ms: float,
    *,
    task_id: Any,
    workflow_id: Any,
    basis: str,
    side: str = "client",
) -> TimeSpan:
    return TimeSpan(
        kind=kind,  # type: ignore[arg-type]
        start_ms=start_ms,
        end_ms=end_ms,
        side=side,  # type: ignore[arg-type]
        workflow_id=workflow_id,
        task_id=task_id,
        basis=basis,  # type: ignore[arg-type]
    )


def spans_from_task_records(tasks: Iterable[Any]) -> list[TimeSpan]:
    """Convert direct-scope task records into client-side spans, never inventing unmeasured durations."""
    spans: list[TimeSpan] = []
    for task in tasks:
        if _field(task, "usage_scope") != "direct":
            continue
        started = _parse_ms(_field(task, "started_at"))
        ended = _parse_ms(_field(task, "ended_at"))
        if started is not None and ended is not None and ended < started:
            raise ValueError("task record ends before it starts")
        task_id = _field(task, "task_id")
        workflow_id = _field(task, "workflow_id")
        metrics = _field(task, "metrics")
        if started is None or ended is None:
            continue
        spans.append(
            _make_span(
                "worker_execution", started, ended, task_id=task_id, workflow_id=workflow_id, basis="measured"
            )
        )
        queue_ms = _metric(metrics, "queue_ms")
        if queue_ms is not None:
            spans.append(
                _make_span(
                    "queue", started - queue_ms, started, task_id=task_id, workflow_id=workflow_id, basis="estimated"
                )
            )
        cli_start_ms = _metric(metrics, "cli_start_ms")
        if cli_start_ms is not None:
            spans.append(
                _make_span(
                    "worker_startup",
                    started,
                    started + cli_start_ms,
                    task_id=task_id,
                    workflow_id=workflow_id,
                    basis="estimated",
                )
            )
        inference_ms = _metric(metrics, "inference_ms")
        if inference_ms is not None:
            spans.append(
                _make_span(
                    "inference",
                    started,
                    started + inference_ms,
                    task_id=task_id,
                    workflow_id=workflow_id,
                    basis="estimated",
                )
            )
    return spans
