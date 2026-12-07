"""Tests for pure timing aggregation over TimeSpan intervals."""

from __future__ import annotations

import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from frontierease.usage.evaluation import TimeSpan  # noqa: E402
from frontierease.usage.timing import (  # noqa: E402
    merge_intervals,
    percentiles,
    spans_from_task_records,
    sum_ms,
    summarize_timing,
    union_ms,
)


def _span(kind: str, start: float, end: float, *, side: str = "client", basis: str = "measured") -> TimeSpan:
    return TimeSpan(kind=kind, start_ms=start, end_ms=end, side=side, basis=basis)


def test_overlap_is_not_summed() -> None:
    spans = [_span("inference", 0, 100), _span("inference", 60, 160)]
    assert sum_ms(spans) == 200
    assert union_ms(spans) == 160
    assert merge_intervals(spans) == [(0, 160)]
    merged = summarize_timing(spans)
    assert merged["client"]["by_kind"]["inference"]["total_ms"] == 200
    assert merged["client"]["by_kind"]["inference"]["union_ms"] == 160


def test_touching_intervals_merge() -> None:
    spans = [_span("queue", 0, 10), _span("queue", 10, 20), _span("queue", 30, 40)]
    assert merge_intervals(spans) == [(0, 20), (30, 40)]
    assert union_ms(spans) == 30


def test_parallelism_math() -> None:
    spans = [_span("worker_execution", 0, 100), _span("worker_execution", 50, 150)]
    section = summarize_timing(spans)["worker_execution"]
    assert section["count"] == 2
    assert section["sum_ms"] == 200
    assert section["union_ms"] == 150
    assert section["overlap_ms"] == 50
    assert section["effective_parallelism"] == pytest.approx(200 / 150)


def test_critical_path_with_wait_overlapping_two_workers() -> None:
    spans = [
        _span("primary_blocking_wait", 100, 200),
        _span("worker_execution", 120, 150),
        _span("worker_execution", 160, 190),
        _span("primary_active", 0, 50),
    ]
    result = summarize_timing(spans)
    assert result["critical_path_ms"] == pytest.approx(150)  # [0,50] + [100,200]
    assert result["workflow_wall_ms"] == pytest.approx(150)  # derived client union
    assert result["idle_ms"] == pytest.approx(0)


def test_worker_overlap_only_counts_inside_wait() -> None:
    spans = [
        _span("primary_blocking_wait", 100, 200),
        _span("worker_execution", 150, 260, side="client"),
    ]
    result = summarize_timing(spans)
    assert result["critical_path_ms"] == pytest.approx(100)


def test_client_server_are_separate() -> None:
    spans = [
        _span("inference", 0, 10, side="client"),
        _span("inference", 0, 100, side="server"),
    ]
    result = summarize_timing(spans)
    assert result["client"]["by_kind"]["inference"]["total_ms"] == 10
    assert result["server"]["by_kind"]["inference"]["total_ms"] == 100
    assert result["client"]["by_kind"]["inference"]["count"] == 1
    assert result["server"]["by_kind"]["inference"]["count"] == 1


def test_unknown_kinds_absent() -> None:
    result = summarize_timing([_span("queue", 0, 10)])
    assert "queue" in result["client"]["by_kind"]
    assert "inference" not in result["client"]["by_kind"]
    assert result["server"]["by_kind"] == {}


def test_basis_counts() -> None:
    spans = [
        _span("queue", 0, 10, basis="estimated"),
        _span("queue", 20, 30, basis="measured"),
        _span("queue", 40, 50, basis="unknown"),
    ]
    counts = summarize_timing(spans)["client"]["by_kind"]["queue"]["basis_counts"]
    assert counts == {"measured": 1, "estimated": 1, "subjective": 0, "unknown": 1}


def test_percentile_minimum_sample_rule() -> None:
    small = percentiles([1.0, 2.0, 3.0, 4.0])
    assert small == {"n": 4, "median": None, "p90": None, "p95": None}
    assert percentiles([]) == {"n": 0, "median": None, "p90": None, "p95": None}

    enough = percentiles([0.0, 10.0, 20.0, 30.0, 40.0])
    assert enough["n"] == 5
    assert enough["median"] == pytest.approx(20)
    assert enough["p90"] == pytest.approx(36)
    assert enough["p95"] == pytest.approx(38)


def test_percentiles_raise_on_non_finite() -> None:
    with pytest.raises(ValueError):
        percentiles([1.0, float("nan")])
    with pytest.raises(ValueError):
        percentiles([1.0, float("inf")])


def test_no_spans_yield_none_not_zero() -> None:
    result = summarize_timing([])
    assert result["workflow_wall_ms"] is None
    assert result["workflow_wall_basis"] is None
    assert result["critical_path_ms"] is None
    assert result["idle_ms"] is None
    assert result["worker_execution"] == {
        "count": 0,
        "sum_ms": None,
        "union_ms": None,
        "overlap_ms": None,
        "effective_parallelism": None,
    }
    assert result["client"]["by_kind"] == {}
    assert result["server"]["by_kind"] == {}


def test_workflow_wall_single_span_measured() -> None:
    spans = [_span("workflow", 10, 60), _span("queue", 0, 100)]
    result = summarize_timing(spans, workflow_id="wf-1")
    assert result["workflow_id"] == "wf-1"
    assert result["workflow_wall_ms"] == 50
    assert result["workflow_wall_basis"] == "measured"


def test_workflow_wall_derived_from_client_union() -> None:
    spans = [_span("queue", 0, 40), _span("worker_execution", 10, 50)]
    result = summarize_timing(spans)
    assert result["workflow_wall_ms"] == 50
    assert result["workflow_wall_basis"] == "derived"


def test_idle_computed_when_both_known() -> None:
    spans = [_span("workflow", 0, 100), _span("primary_active", 20, 50)]
    result = summarize_timing(spans)
    assert result["idle_ms"] == pytest.approx(70)


def test_bad_span_input_raises() -> None:
    with pytest.raises(ValueError):
        merge_intervals([_span("queue", 10, 5)])
    with pytest.raises(ValueError):
        union_ms([_span("queue", 0, float("nan"))])
    with pytest.raises(ValueError):
        sum_ms([_span("queue", float("inf"), 10)])
    with pytest.raises(ValueError):
        summarize_timing([_span("queue", 5, 1)])


@dataclass
class _Metrics:
    queue_ms: float | None = None
    backend_roundtrip_ms: float | None = None
    inference_ms: float | None = None
    cli_start_ms: float | None = None


@dataclass
class _Task:
    task_id: str
    backend: str
    started_at: str
    ended_at: str
    metrics: _Metrics
    usage_scope: str = "direct"


def _epoch_ms(text: str) -> float:
    moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return (moment - datetime(1970, 1, 1, tzinfo=timezone.utc)).total_seconds() * 1000


def test_task_record_conversion_with_missing_metrics() -> None:
    tasks = [
        _Task(
            task_id="t1",
            backend="b1",
            started_at="2024-01-01T00:00:10+00:00",
            ended_at="2024-01-01T00:00:20+00:00",
            metrics=_Metrics(queue_ms=500, inference_ms=1000, cli_start_ms=125),
        ),
        _Task(
            task_id="t2",
            backend="b2",
            started_at="2024-01-01T00:01:00+00:00",
            ended_at="2024-01-01T00:01:05+00:00",
            metrics=_Metrics(),
        ),
        _Task(
            task_id="t3",
            backend="b3",
            started_at="2024-01-01T00:02:00+00:00",
            ended_at="2024-01-01T00:02:05+00:00",
            metrics=_Metrics(),
            usage_scope="indirect",
        ),
    ]
    spans = spans_from_task_records(tasks)
    by_kind = {}
    for span in spans:
        by_kind.setdefault(span.kind, []).append(span)
    assert set(by_kind) == {"worker_execution", "queue", "worker_startup", "inference"}
    counts = {kind: len(group) for kind, group in by_kind.items()}
    assert counts == {"worker_execution": 2, "queue": 1, "worker_startup": 1, "inference": 1}
    assert all(span.side == "client" for span in spans)

    start = _epoch_ms("2024-01-01T00:00:10+00:00")
    queue = by_kind["queue"][0]
    assert queue.start_ms == start - 500
    assert queue.end_ms == start
    assert queue.basis == "estimated"

    startup = by_kind["worker_startup"][0]
    assert startup.start_ms == start
    assert startup.end_ms == start + 125
    assert startup.basis == "estimated"

    inference = by_kind["inference"][0]
    assert inference.end_ms - inference.start_ms == 1000
    assert inference.basis == "estimated"

    worker = by_kind["worker_execution"][0]
    assert worker.end_ms - worker.start_ms == 10000
    assert worker.basis == "measured"
    assert worker.task_id == "t1"

    result = summarize_timing(spans)
    assert result["worker_execution"]["count"] == 2
    assert result["client"]["by_kind"]["inference"]["count"] == 1


def test_task_record_conversion_dict_input() -> None:
    task = {
        "task_id": "t1",
        "backend": "b1",
        "started_at": "2024-01-01T00:00:00Z",
        "ended_at": "2024-01-01T00:00:02Z",
        "usage_scope": "direct",
        "metrics": {"queue_ms": None, "inference_ms": 100.0},
    }
    spans = spans_from_task_records([task])
    kinds = {span.kind for span in spans}
    assert kinds == {"worker_execution", "inference"}
    assert union_ms(spans) == pytest.approx(2000)
