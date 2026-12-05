"""Summarize worker observations and compare eligible profiles across objectives."""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, fields
from datetime import date
from math import fsum, sqrt
from operator import ge, le
from statistics import mean, median, quantiles, stdev
from typing import Any, Literal

from frontierease.usage.evaluation import WorkerConfigKey


@dataclass(frozen=True)
class ProfileObservation:
    workflow_id: str
    config: WorkerConfigKey
    task_category: str | None
    complexity: str | None
    technical_success: bool | None
    verified_success: bool | None
    first_pass: bool | None
    requirement_completeness: float | None
    quality: dict[str, float | None]
    interventions: int | None
    retries: int | None
    premium_tokens: int | None
    worker_tokens: int | None
    cost_usd: float | None
    cost_basis: str | None
    duration_s: float | None
    energy_j: float | None
    observed_at: str | None


_GROUP_FIELDS = ("config", "task_category", "complexity")
_CONFIG_FIELDS = tuple(field.name for field in fields(WorkerConfigKey))
_RATES = ("technical_success", "verified_success", "first_pass")
_COUNTS = ("interventions", "retries")
_DISTRIBUTIONS = ("premium_tokens", "worker_tokens", "duration_s")
_Z_95 = 1.959963984540054


def _coverage(known: int, total: int) -> dict[str, int | float]:
    return {"n_known": known, "n_unknown": total - known, "coverage": known / total}


def _rate(values: list[bool], total: int) -> dict[str, int | float | None]:
    n = len(values)
    k = sum(values)
    rate = low = high = None
    if n:
        rate = k / n
        z_squared = _Z_95**2
        denominator = 1 + z_squared / n
        center = rate + z_squared / (2 * n)
        margin = _Z_95 * sqrt((rate * (1 - rate) + z_squared / (4 * n)) / n)
        low = (center - margin) / denominator if k else 0.0
        high = (center + margin) / denominator if k < n else 1.0
    return {**_coverage(n, total), "k": k, "n": n, "rate": rate, "wilson95_low": low, "wilson95_high": high}


def _summary(values: list[int] | list[float], total: int) -> dict[str, int | float | None]:
    return {
        **_coverage(len(values), total),
        "mean": mean(values) if values else None,
        "stdev": stdev(values) if len(values) > 1 else None,
    }


def _range(values: list[float], total: int) -> dict[str, int | float | None]:
    return {**_summary(values, total), "min": min(values, default=None), "max": max(values, default=None)}


def _distribution(values: list[int] | list[float], total: int) -> dict[str, int | float | None]:
    midpoint = median(values) if values else None
    return {
        **_summary(values, total),
        "median": midpoint,
        "p90": quantiles(values, n=10, method="inclusive")[-1] if len(values) > 1 else midpoint,
    }


def _cost(observations: list[ProfileObservation]) -> dict[str, Any]:
    by_basis: dict[str | None, list[float | None]] = defaultdict(list)
    for observation in observations:
        by_basis[observation.cost_basis].append(observation.cost_usd)
    breakdown = []
    for basis, costs in sorted(by_basis.items(), key=lambda item: (item[0] is not None, item[0] or "")):
        values = [cost for cost in costs if cost is not None]
        breakdown.append({
            "cost_basis": basis,
            **_distribution(values, len(costs)),
            "total": fsum(values) if values else None,
        })
    return {
        **_coverage(sum(item["n_known"] for item in breakdown), len(observations)),  # type: ignore[misc]
        "by_basis": breakdown,
    }


def _metrics(observations: list[ProfileObservation]) -> tuple[dict[str, Any], list[str]]:
    n = len(observations)
    columns = {
        name: [value for observation in observations if (value := getattr(observation, name)) is not None]
        for name in (*_RATES, *_COUNTS, *_DISTRIBUTIONS, "requirement_completeness", "energy_j")
    }
    metrics: dict[str, Any] = {name: _rate(columns[name], n) for name in _RATES}
    metrics["requirement_completeness"] = _range(columns["requirement_completeness"], n)
    for name in (*_COUNTS, "energy_j"):
        values = columns[name]
        metrics[name] = {
            **_coverage(len(values), n),
            "mean": mean(values) if values else None,
            "total": (fsum(values) if name == "energy_j" else sum(values)) if values else None,
        }
    metrics.update({name: _distribution(columns[name], n) for name in _DISTRIBUTIONS})
    metrics["cost_usd"] = _cost(observations)
    caveats = [f"partial_coverage:{name}" for name, block in metrics.items() if block["n_unknown"]]
    quality = {}
    for dimension in sorted({name for observation in observations for name in observation.quality}):
        values = [value for observation in observations if (value := observation.quality.get(dimension)) is not None]
        quality[dimension] = _range(values, n)
        if len(values) < n:
            caveats.append(f"partial_coverage:quality.{dimension}")
    metrics["quality"] = quality
    return metrics, caveats


def build_profiles(
    observations: Iterable[ProfileObservation],
    *,
    group_by: Sequence[str] = _GROUP_FIELDS,
    ignore_config_fields: Sequence[str] = (),
    min_n: int = 5,
) -> dict[str, Any]:
    """Return a ``profiles`` list ordered by group key, with config always in the key.

    Each ``metrics`` block keeps quality dimensions separate. Cost statistics live in ``cost_usd.by_basis``
    and use coverage within each basis. The p90 uses linear interpolation between ordered values.
    """
    unknown_groups = set(group_by).difference(_GROUP_FIELDS)
    dropped = sorted(set(ignore_config_fields))
    unknown_config = set(dropped).difference(_CONFIG_FIELDS)
    if unknown_groups or unknown_config:
        raise ValueError(f"Unknown grouping fields {sorted(unknown_groups)} or config fields {sorted(unknown_config)}")

    config_fields = [name for name in _CONFIG_FIELDS if name not in dropped]
    group_fields = dict.fromkeys(("config", *group_by))
    groups: dict[str, list[ProfileObservation]] = defaultdict(list)
    for observation in observations:
        key = {name: getattr(observation, name) for name in group_fields}
        key["config"] = {name: getattr(observation.config, name) for name in config_fields}
        groups[json.dumps(key, sort_keys=True)].append(observation)

    profiles = []
    for key, group in sorted(groups.items()):  # type: ignore[assignment]
        n = len(group)
        dates = [date.fromisoformat(item.observed_at) for item in group if item.observed_at is not None]
        metrics, coverage_caveats = _metrics(group)
        caveats = ["small_sample"] if n < min_n else []
        if n == 1:
            # One successful task is not evidence of general capability.
            caveats.append("single_observation")
        profiles.append({
            "key": json.loads(key),  # type: ignore[arg-type]
            "n_observations": n,
            "measurement_period": {
                "first": min(dates).isoformat() if dates else None,
                "last": max(dates).isoformat() if dates else None,
            },
            "metrics": metrics,
            "sufficient": n >= min_n,
            "caveats": caveats + coverage_caveats,
        })
    result: dict[str, Any] = {"profiles": profiles}
    if dropped:
        result["aggregation"] = {"dropped_config_fields": dropped}
    return result


def pareto_front(
    points: list[dict[str, Any]],
    objectives: dict[str, Literal["min", "max"]],
    gates: Sequence[str] = (),
) -> tuple[list[int], list[int]]:
    """Return front indices and indices of gate-passing points with unknown objectives, in input order."""
    eligible = {}
    unknown = []
    for index, point in enumerate(points):
        if any(point.get(gate) is not True for gate in gates):
            continue
        values = tuple(point.get(name) for name in objectives)
        if None in values:
            unknown.append(index)
        else:
            eligible[index] = values

    comparisons = tuple({"min": le, "max": ge}[direction] for direction in objectives.values())
    front = [
        index
        for index, values in eligible.items()
        if not any(
            other != values and all(compare(a, b) for compare, a, b in zip(comparisons, other, values, strict=True))  # type: ignore[arg-type]
            for other in eligible.values()
        )
    ]
    return front, unknown


def _flatten(data: dict[str, Any], row: dict[str, Any], prefix: str = "") -> None:
    for key, value in data.items():
        column = f"{prefix}{key}"
        if isinstance(value, dict):
            _flatten(value, row, f"{column}.")
        elif column == "cost_usd.by_basis":
            for cost in value:
                basis = json.dumps(cost["cost_basis"])
                _flatten({name: stat for name, stat in cost.items() if name != "cost_basis"}, row, f"{column}.{basis}.")
        else:
            row[column] = json.dumps(value) if isinstance(value, list) else value


def profile_table(profiles: dict[str, Any]) -> list[dict[str, Any]]:
    """Flatten profiles into rows with shared, sorted columns and JSON text for list-valued metadata."""
    rows = []
    for profile in profiles["profiles"]:
        row: dict[str, Any] = {}
        _flatten(profile["key"], row)
        _flatten(profile["metrics"], row)
        _flatten({name: value for name, value in profile.items() if name not in {"key", "metrics"}}, row)
        if "aggregation" in profiles:
            _flatten({"aggregation": profiles["aggregation"]}, row)
        rows.append(row)
    columns = sorted({column for row in rows for column in row})
    return [{column: row.get(column) for column in columns} for row in rows]
