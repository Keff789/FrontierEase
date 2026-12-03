#!/usr/bin/env python3
"""Summarize local JSONL results; compare explicitly selected, paired runs."""

from __future__ import annotations

import argparse
import json
import math
import random
import statistics
from collections import defaultdict
from pathlib import Path

BOOTSTRAP_SAMPLES = 2000
MIN_DISTINCT_TASKS = 5


def finite_measurement(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def quantile(values, probability):
    """Nearest-rank empirical quantile, including endpoints."""
    ordered = sorted(values)
    return ordered[max(0, math.ceil(len(ordered) * probability) - 1)] if ordered else None


def cluster_interval(groups, statistic, seed=0):
    """Resample complete tasks, retaining their repeated-attempt dependence."""
    keys = sorted(groups)
    if len(keys) < MIN_DISTINCT_TASKS:
        return None
    generator = random.Random(seed)
    samples = [
        statistic([item for key in generator.choices(keys, k=len(keys)) for item in groups[key]])
        for _ in range(BOOTSTRAP_SAMPLES)
    ]
    return [quantile(samples, 0.025), quantile(samples, 0.975)]


def resolution(rows):
    return sum(row["passed"] for row in rows) / len(rows) if rows else None


def total(rows, field):
    values = [row.get("metrics", {}).get(field) for row in rows]
    known = sum(finite_measurement(value) for value in values)
    provenance = dict.fromkeys(("measured", "estimated", "unclassified", "missing"), 0)
    for row, value in zip(rows, values):
        kind = row.get("metric_provenance", {}).get(field, "unclassified") if finite_measurement(value) else "missing"
        provenance[kind] += 1
    kinds = [kind for kind, count in provenance.items() if count]
    return {
        "value": sum(values) if rows and known == len(rows) else None,
        "observed": known,
        "attempts": len(rows),
        "provenance": kinds[0] if len(kinds) == 1 else "mixed",
        "provenance_counts": provenance,
    }


def paired_latency_summary(rows):
    """Keep warm paired latency estimates separate from full-attempt wall times."""
    samples = [sample for row in rows for sample in row.get("paired_latency", {}).get("samples", [])]
    differences = [sample["estimated_added_latency_ms"] for sample in samples]
    return {
        "attempts_with_pairs": sum(bool(row.get("paired_latency", {}).get("samples")) for row in rows),
        "pairs": len(samples),
        "direct_backend_mean_ms": statistics.mean(s["direct_backend_ms"] for s in samples) if samples else None,
        "mcp_request_mean_ms": statistics.mean(s["mcp_request_ms"] for s in samples) if samples else None,
        "estimated_added_latency_mean_ms": statistics.mean(differences) if differences else None,
        "estimated_added_latency_median_ms": statistics.median(differences) if differences else None,
        "timing_provenance": "measured" if samples else "missing",
        "added_latency_provenance": "estimated" if samples else "missing",
        "ci95": None,
        "limitations": "mock backend; signed warm latency difference includes policy, telemetry and scheduling; repeated pairs are dependent",
    }


def summarize(rows, seed=0):
    groups = defaultdict(list)
    for row in rows:
        groups[row["task_id"]].append(row)
    durations = [row["duration_ms"] for row in rows if finite_measurement(row.get("duration_ms"))]
    solved = sum(row["passed"] for row in rows)
    totals = {
        field: total(rows, field)
        for field in ("cost_usd", "total_tokens", "frontier_tokens", "local_tokens", "energy_joules", "cpu_seconds")
    }
    per_resolved = {
        field: value["value"] / solved if solved and value["value"] is not None else None
        for field, value in totals.items()
    }
    per_resolved["wall_time_ms"] = sum(durations) / solved if solved and len(durations) == len(rows) else None
    local, frontier = totals["local_tokens"]["value"], totals["frontier_tokens"]["value"]
    local_share = (
        local / (local + frontier) if local is not None and frontier is not None and local + frontier else None
    )
    return {
        "attempts": len(rows),
        "distinct_tasks": len(groups),
        "execution_kinds": sorted({row.get("execution_kind", "unclassified") for row in rows}),
        "metrics_scopes": sorted({row.get("metrics_scope", "unclassified") for row in rows}),
        "resolved": solved,
        "resolution_rate": resolution(rows),
        "pass_at_1": resolution(rows),
        "pass_at_1_definition": "mean first-attempt success across task/repeat pairs; no best-of-repeat selection",
        "resolution_ci95": cluster_interval(groups, resolution, seed),
        "ci_method": "task-cluster percentile bootstrap, 2000 samples, seed=" + str(seed),
        "ci_min_distinct_tasks": MIN_DISTINCT_TASKS,
        "latency_ms": {
            "observed": len(durations),
            "mean": statistics.mean(durations) if durations else None,
            "median": statistics.median(durations) if durations else None,
            "sample_sd": statistics.stdev(durations) if len(durations) > 1 else None,
            "p50": quantile(durations, 0.5),
            "p95": quantile(durations, 0.95),
            "p99": quantile(durations, 0.99),
            "quantile_method": "nearest rank",
        },
        "resource_totals": totals,
        "resources_include_failed_attempts": True,
        "resources_per_resolved": per_resolved,
        "paired_latency": paired_latency_summary(rows),
        "local_token_share": local_share,
        "local_token_share_comparability": "requires compatible tokenizer accounting; not established by this analyzer",
    }


def paired_comparison(baseline, variant, seed=0):
    def index(rows):
        result = {(row["task_id"], row["repeat"]): row for row in rows}
        if len(result) != len(rows):
            raise ValueError("duplicate task/repeat in comparison run")
        return result

    original, changed = index(baseline), index(variant)
    if not original or original.keys() != changed.keys():
        raise ValueError("paired comparison requires identical nonempty task/repeat sets")
    groups = defaultdict(list)
    for key, first in original.items():
        second = changed[key]
        for field in (
            "benchmark_version",
            "benchmark_source_hash",
            "fixture_hash",
            "verifier_hash",
            "prompt_hash",
            "seed",
            "limits",
            "reasoning",
            "execution_kind",
        ):
            if first.get(field) != second.get(field):
                raise ValueError(f"paired task has different {field}: {key[0]}")
        groups[key[0]].append(int(second["passed"]) - int(first["passed"]))
    before, after = resolution(baseline), resolution(variant)
    frontier_before = total(baseline, "frontier_tokens")["value"]
    frontier_after = total(variant, "frontier_tokens")["value"]
    return {
        "pairs": len(original),
        "baseline_resolution_rate": before,
        "variant_resolution_rate": after,
        "absolute_gain_percentage_points": 100 * (after - before),
        "orchestration_gain_relative": (after - before) / before if before else None,
        "paired_gain_ci95_percentage_points": cluster_interval(
            groups, lambda values: 100 * statistics.mean(values), seed
        ),
        "frontier_token_reduction": (
            1 - frontier_after / frontier_before if frontier_before and frontier_after is not None else None
        ),
        "resources_include_failed_attempts": True,
        "resource_provenance": {
            "baseline_frontier_tokens": total(baseline, "frontier_tokens")["provenance"],
            "variant_frontier_tokens": total(variant, "frontier_tokens")["provenance"],
        },
    }


def load(paths):
    result, seen = [], set()
    for path in paths:
        for line in path.read_text().splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            if row.get("schema_version") not in (1, 2) or type(row.get("passed")) is not bool:
                raise ValueError("unsupported benchmark record")
            if row["schema_version"] == 2:
                for field, value in row.get("metrics", {}).items():
                    provenance = row.get("metric_provenance", {}).get(field)
                    if value is None and provenance != "missing":
                        raise ValueError("missing metric requires missing provenance")
                    if value is not None and (
                        not finite_measurement(value) or provenance not in {"measured", "estimated"}
                    ):
                        raise ValueError("metric requires finite nonnegative value and explicit provenance")
            key = row["run_id"], row["task_id"], row["repeat"]
            if key in seen:
                raise ValueError("duplicate run/task/repeat record")
            seen.add(key)
            result.append(row)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("files", nargs="+", type=Path)
    parser.add_argument("--baseline", help="baseline run_id for paired comparison")
    parser.add_argument("--variant", help="variant run_id for paired comparison")
    parser.add_argument("--seed", type=int, default=0)
    options = parser.parse_args(argv)
    if bool(options.baseline) != bool(options.variant):
        parser.error("--baseline and --variant must be specified together")
    try:
        rows = load(options.files)
        runs = defaultdict(list)
        for row in rows:
            level = "infrastructure" if row["task_id"].startswith("infra-") else "coding"
            runs[(row["run_id"], level)].append(row)
        report = {
            "runs": [
                {"run_id": run_id, "level": level, **summarize(values, options.seed)}
                for (run_id, level), values in sorted(runs.items())
            ]
        }
        if options.baseline:
            if options.baseline == options.variant:
                raise ValueError("baseline and variant must differ")
            before = [row for row in rows if row["run_id"] == options.baseline]
            after = [row for row in rows if row["run_id"] == options.variant]
            levels = {"infrastructure" if row["task_id"].startswith("infra-") else "coding" for row in before + after}
            if len(levels) != 1:
                raise ValueError("compare exactly one evaluation level at a time")
            report["comparison"] = paired_comparison(before, after, options.seed)
    except (OSError, ValueError, KeyError, TypeError) as error:
        parser.error(str(error))
    print(json.dumps(report, indent=2, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
