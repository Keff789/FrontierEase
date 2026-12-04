"""Provider-neutral scalar observations with explicit source, scope and quality."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from typing import Any, Literal, Protocol, TypeGuard

SourceKind = Literal["api_usage", "monitoring", "extension", "local", "unknown"]
MeasurementScope = Literal["server", "process", "session", "request", "task"]
SemanticType = Literal["gauge", "counter", "delta", "duration", "rate", "ratio"]
DataQuality = Literal["measured", "estimated", "missing", "stale", "invalid", "reset", "partial", "unclassified"]

_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
_UNITS = frozenset(
    {
        "tokens",
        "milliseconds",
        "seconds",
        "tokens_per_second",
        "watts",
        "joules",
        "bytes",
        "celsius",
        "ratio",
        "count",
        "percent",
        "bytes_per_second",
        "hertz",
        "USD",
    }
)


def _identifier(value: object, name: str) -> None:
    if type(value) is not str or _IDENTIFIER.fullmatch(value) is None:
        raise ValueError(f"{name} must be a bounded metadata identifier")


def _finite_scalar(value: object) -> TypeGuard[int | float]:
    # Range-check integers before converting them inside math.isfinite.
    return (
        isinstance(value, (int, float))
        and type(value) in (int, float)
        and -1e308 <= value <= 1e308
        and math.isfinite(value)
    )


def _timestamp(value: str) -> datetime:
    if not isinstance(value, str) or len(value) > 40:
        raise ValueError("Timestamp must include a timezone")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise ValueError("Invalid measurement timestamp") from None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("Timestamp must include a timezone")
    return parsed.astimezone(timezone.utc)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class Correlation:
    """Explicit correlation evidence; IDs never change the sample's ownership scope."""

    task_id: str | None = None
    session_id: str | None = None
    request_id: str | None = None
    trace_id: str | None = None

    def __post_init__(self) -> None:
        for name, value in asdict(self).items():
            if value is not None:
                _identifier(value, name)


@dataclass(frozen=True)
class MetricSample:
    metric: str
    value: int | float | None
    unit: str
    source_kind: SourceKind
    source_id: str
    scope: MeasurementScope
    semantic_type: SemanticType
    semantics: str
    observed_at: str
    scope_id: str | None = None
    window_start: str | None = None
    window_end: str | None = None
    correlation: Correlation = field(default_factory=Correlation)
    quality: DataQuality = "measured"

    def __post_init__(self) -> None:
        for name in ("metric", "source_id", "semantics"):
            _identifier(getattr(self, name), name)
        if self.scope_id is not None:
            _identifier(self.scope_id, "scope_id")
        if self.unit not in _UNITS:
            raise ValueError("Unknown canonical measurement unit")
        if self.source_kind not in ("api_usage", "monitoring", "extension", "local", "unknown"):
            raise ValueError("Unknown measurement source kind")
        if self.scope not in ("server", "process", "session", "request", "task"):
            raise ValueError("Unknown measurement scope")
        if self.semantic_type not in ("gauge", "counter", "delta", "duration", "rate", "ratio"):
            raise ValueError("Unknown measurement semantic type")
        if self.quality not in (
            "measured",
            "estimated",
            "missing",
            "stale",
            "invalid",
            "reset",
            "partial",
            "unclassified",
        ):
            raise ValueError("Unknown measurement quality")
        if not isinstance(self.correlation, Correlation):
            raise ValueError("Invalid measurement correlation")
        if self.quality in ("missing", "invalid", "reset"):
            if self.value is not None:
                raise ValueError("Unavailable measurements must use null")
        elif self.value is None:
            if self.quality != "stale":
                raise ValueError("Available measurements require a scalar value")
        elif not _finite_scalar(self.value):
            raise ValueError("Measurement must be finite and numeric")
        elif self.semantic_type in ("counter", "duration", "rate", "ratio") and self.value < 0:
            raise ValueError("Measurement semantic type requires a nonnegative value")
        elif self.semantic_type == "ratio" and (self.unit != "ratio" or self.value > 1):
            raise ValueError("Ratios must use the unit interval")
        object.__setattr__(self, "observed_at", _timestamp(self.observed_at).isoformat())
        if (self.window_start is None) != (self.window_end is None):
            raise ValueError("Measurement window requires both bounds")
        if self.window_start is not None and self.window_end is not None:
            start, end = _timestamp(self.window_start), _timestamp(self.window_end)
            if end < start:
                raise ValueError("Measurement window ends before it starts")
            object.__setattr__(self, "window_start", start.isoformat())
            object.__setattr__(self, "window_end", end.isoformat())

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def with_freshness(sample: MetricSample, *, now: str, max_age_seconds: float) -> MetricSample:
    """Preserve stale readings as stale; future source clocks cannot establish freshness."""
    if not _finite_scalar(max_age_seconds) or max_age_seconds <= 0:
        raise ValueError("Maximum sample age must be positive and finite")
    age = (_timestamp(now) - _timestamp(sample.observed_at)).total_seconds()
    if age < 0:
        return replace(sample, value=None, quality="invalid")
    if age > max_age_seconds and sample.quality not in ("missing", "invalid", "reset"):
        return replace(sample, quality="stale")
    return sample


def counter_delta(previous: MetricSample, current: MetricSample, *, max_gap_seconds: float) -> MetricSample:
    """A reset or missing interval is unknown consumption, never a negative or zero delta."""
    if not _finite_scalar(max_gap_seconds) or max_gap_seconds <= 0:
        raise ValueError("Maximum counter gap must be positive and finite")
    attributes = ("metric", "unit", "source_kind", "source_id", "scope", "scope_id", "semantics", "correlation")
    if (
        previous.semantic_type != "counter"
        or current.semantic_type != "counter"
        or any(getattr(previous, name) != getattr(current, name) for name in attributes)
    ):
        raise ValueError("Counter samples must belong to one compatible series")
    gap = (_timestamp(current.observed_at) - _timestamp(previous.observed_at)).total_seconds()
    result = (
        replace(current, semantic_type="delta", window_start=previous.observed_at, window_end=current.observed_at)
        if gap >= 0
        else replace(current, semantic_type="delta")
    )
    if gap <= 0:
        return replace(result, value=None, quality="invalid")
    if gap > max_gap_seconds:
        return replace(result, value=None, quality="stale")
    if previous.quality == "reset" or current.quality == "reset":
        return replace(result, value=None, quality="reset")
    if previous.value is None or current.value is None:
        return replace(result, value=None, quality="missing")
    if previous.quality not in ("measured", "estimated") or current.quality not in ("measured", "estimated"):
        return replace(result, value=None, quality="missing")
    if current.value < previous.value:
        return replace(result, value=None, quality="reset")
    quality: DataQuality = "estimated" if "estimated" in (previous.quality, current.quality) else "measured"
    return replace(result, value=current.value - previous.value, quality=quality)


@dataclass(frozen=True)
class UsageMapping:
    """An explicit field path and meaning; unknown response fields are never discovered."""

    metric: str
    path: tuple[str, ...]
    semantics: str
    unit: str = "tokens"
    semantic_type: SemanticType = "delta"
    scale: float = 1.0

    def __post_init__(self) -> None:
        _identifier(self.metric, "metric")
        _identifier(self.semantics, "semantics")
        if type(self.path) is not tuple or not 1 <= len(self.path) <= 8:
            raise ValueError("Usage field path must have one to eight components")
        for part in self.path:
            _identifier(part, "field")
        if self.unit not in _UNITS or not _finite_scalar(self.scale) or self.scale <= 0:
            raise ValueError("Invalid usage mapping unit or scale")
        if self.semantic_type not in ("gauge", "counter", "delta", "duration", "rate", "ratio"):
            raise ValueError("Unknown usage mapping semantic type")


STANDARD_USAGE = (
    UsageMapping("input_tokens", ("prompt_tokens",), "reported_prompt_tokens"),
    UsageMapping("output_tokens", ("completion_tokens",), "reported_completion_tokens"),
    UsageMapping("total_tokens", ("total_tokens",), "reported_total_tokens"),
    UsageMapping(
        "reasoning_tokens", ("completion_tokens_details", "reasoning_tokens"), "reported_reasoning_token_subset"
    ),
    UsageMapping("cache_read_tokens", ("prompt_tokens_details", "cached_tokens"), "reported_prompt_cache_token_subset"),
)


def normalize_usage(
    usage: object,
    *,
    source_id: str,
    observed_at: str,
    correlation: Correlation = Correlation(),
    scope: MeasurementScope = "request",
    scope_id: str | None = None,
    mappings: Sequence[UsageMapping] | None = None,
) -> tuple[MetricSample, ...]:
    """Normalize standard usage or an explicit extension; absence remains visible and harmless."""
    selected = tuple(STANDARD_USAGE if mappings is None else mappings)
    if len(selected) > 64 or len({mapping.metric for mapping in selected}) != len(selected):
        raise ValueError("Usage mappings require at most 64 distinct output metrics")
    result = []
    for mapping in selected:
        raw: object = usage
        for part in mapping.path:
            raw = raw.get(part) if isinstance(raw, Mapping) else None
        value: int | float | None = None
        quality: DataQuality = "missing"
        if raw is not None:
            quality = "invalid"
            if _finite_scalar(raw) and 0 <= raw <= 2**63 - 1:
                if mapping.unit != "tokens" or type(raw) is int:
                    scaled = raw * mapping.scale
                    if _finite_scalar(scaled):
                        if mapping.unit != "ratio" or scaled <= 1:
                            value = raw if mapping.scale == 1 else scaled
                            quality = "measured"
        result.append(
            MetricSample(
                mapping.metric,
                value,
                mapping.unit,
                "api_usage" if mappings is None else "extension",
                source_id,
                scope,
                mapping.semantic_type,
                mapping.semantics,
                observed_at,
                scope_id=scope_id,
                correlation=correlation,
                quality=quality,
            )
        )
    return tuple(result)


def local_timing(
    metric: str,
    *,
    elapsed_ms: float | None,
    source_id: str,
    observed_at: str,
    semantics: str,
    scope: MeasurementScope,
    scope_id: str | None = None,
    correlation: Correlation = Correlation(),
) -> MetricSample:
    """Use explicit local clock boundaries; never relabel a round trip as pure inference."""
    return MetricSample(
        metric,
        elapsed_ms,
        "milliseconds",
        "local",
        source_id,
        scope,
        "duration",
        semantics,
        observed_at,
        scope_id=scope_id,
        correlation=correlation,
        quality="missing" if elapsed_ms is None else "measured",
    )


class TaskLike(Protocol):
    def to_dict(self) -> dict[str, Any]: ...


_TASK_METRICS: dict[str, tuple[str, SemanticType]] = {
    **dict.fromkeys(
        (
            "input_tokens",
            "output_tokens",
            "reasoning_tokens",
            "cache_read_tokens",
            "cache_write_tokens",
            "total_tokens",
            "frontier_tokens",
            "local_tokens",
        ),
        ("tokens", "delta"),
    ),
    **dict.fromkeys(
        ("end_to_end_ms", "mcp_overhead_ms", "queue_ms", "cli_start_ms", "inference_ms", "backend_roundtrip_ms"),
        ("milliseconds", "duration"),
    ),
    "output_tokens_per_second": ("tokens_per_second", "rate"),
    "cost_usd": ("USD", "delta"),
    "cpu_seconds": ("seconds", "delta"),
    "peak_rss_bytes": ("bytes", "gauge"),
    "energy_joules": ("joules", "delta"),
    **dict.fromkeys(
        ("retries", "fallbacks", "human_interventions", "safety_violations", "permission_violations"),
        ("count", "delta"),
    ),
}


def task_measurements(task: TaskLike) -> tuple[MetricSample, ...]:
    """Project existing journal fields without pretending historical source evidence exists."""
    record = task.to_dict()
    task_id = str(record["task_id"])
    correlation = Correlation(task_id=task_id)
    observed_at = str(record.get("ended_at") or record["started_at"])
    result = [
        local_timing(
            "duration_ms",
            elapsed_ms=record.get("duration_ms"),
            source_id="journal_wall_clock",
            observed_at=observed_at,
            semantics="journal_wall_clock_task_duration",
            scope="task",
            scope_id=task_id,
            correlation=correlation,
        )
    ]
    metrics = record["metrics"]
    for name, (unit, semantic_type) in _TASK_METRICS.items():
        value = metrics.get(name)
        rate = name == "output_tokens_per_second"
        quality: DataQuality = "missing" if value is None else "estimated" if rate else "unclassified"
        result.append(
            MetricSample(
                name,
                value,
                unit,
                "local" if rate else "unknown",
                "task_journal",
                "task",
                semantic_type,
                (
                    "reported_output_over_backend_roundtrip"
                    if rate
                    else "journal_" + str(record["usage_scope"]) + "_" + name
                ),
                observed_at,
                scope_id=task_id,
                correlation=correlation,
                quality=quality,
            )
        )
    return tuple(result)


def inference_http_measurements(
    counts: Mapping[str, int] | None,
    *,
    observed_at: str,
    task_id: str,
) -> tuple[MetricSample, ...]:
    """Only a task-owned observer can supply these phase totals; monitor counts are unrelated."""
    result = []
    for phase in ("attempts", "headers", "completed"):
        raw = counts.get(phase) if counts is not None else None
        valid = type(raw) is int and 0 <= raw <= 2**63 - 1
        quality: DataQuality = "measured" if valid else "missing" if raw is None else "invalid"
        result.append(
            MetricSample(
                "inference_http_" + phase,
                raw if valid else None,
                "count",
                "local",
                "task_inference_http",
                "task",
                "delta",
                "observed_inference_http_" + phase,
                observed_at,
                scope_id=task_id,
                correlation=Correlation(task_id=task_id),
                quality=quality,
            )
        )
    return tuple(result)
