"""Paired-run token and cost savings evaluation, manifest validation, and CLI."""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
import sys
from pathlib import Path
from typing import Any, NoReturn

from frontierease.usage.events import TOKEN_FIELDS, UsageEvent
from frontierease.usage.ledger import UsageLedger
from frontierease.usage.prices import Catalog, estimate_cost, load_catalog
from frontierease.usage.report import _deoverlap_events, _sort_keys_recursive

BASIS_NOTE = (
    "API-equivalent figures are estimates for subscription-backed usage, "
    "not monetary savings; quota consumption is not derived from tokens"
)

_MANIFEST_KEYS = frozenset({"version", "pairs"})
_PAIR_KEYS = frozenset({"pair_id", "task", "caller", "model", "reasoning", "arms"})
_ARMS_KEYS = frozenset({"baseline", "treatment"})
_ARM_KEYS = frozenset(
    {"sessions", "worker_task_ids", "verified", "wall_s", "interventions", "rework", "cache_cold"}
)
_CALLERS = frozenset({"claude_code", "codex"})
_PRIMARY_CATEGORIES = (
    ("input", "input_tokens"),
    ("cache_read", "cache_read_tokens"),
    ("cache_write", "cache_write_tokens"),
    ("output", "output_tokens"),
)
_ALL_CATEGORIES = (*_PRIMARY_CATEGORIES, ("reasoning", "reasoning_tokens"))


def _check_exact_keys(obj: Any, expected: frozenset[str], label: str) -> dict[str, Any]:
    if not isinstance(obj, dict):
        raise ValueError(f"{label} must be an object")
    keys = set(obj.keys())
    if keys - expected:
        raise ValueError(f"{label} has unknown keys")
    if expected - keys:
        raise ValueError(f"{label} missing required keys")
    return obj


def _req_str(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{label} must be a non-empty string")
    return value


def _opt_str(value: Any, label: str) -> str | None:
    if value is None:
        return None
    return _req_str(value, label)


def _opt_bool(value: Any, label: str) -> bool | None:
    if value is None:
        return None
    if not isinstance(value, bool):
        raise ValueError(f"{label} must be a boolean or null")
    return value


def _opt_nonneg_int(value: Any, label: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{label} must be a nonnegative integer or null")
    return value


def _opt_nonneg_float(value: Any, label: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a nonnegative number or null")
    num = float(value)
    if not math.isfinite(num) or num < 0.0:
        raise ValueError(f"{label} must be finite and nonnegative")
    return num


def _str_list(value: Any, label: str) -> list[str]:
    if not isinstance(value, list):
        raise ValueError(f"{label} must be a list")
    return [_req_str(item, f"{label}[]") for item in value]


def _validate_arm(raw_arm: Any, arm_name: str, pair_label: str) -> dict[str, Any]:
    label = f"{pair_label}.arms.{arm_name}"
    optional: dict[str, Any] = {}
    if isinstance(raw_arm, dict):
        raw_arm = dict(raw_arm)
        for key in ("workflow_id", "arm_kind"):
            if key in raw_arm:
                optional[key] = raw_arm.pop(key)
    obj = _check_exact_keys(raw_arm, _ARM_KEYS, label)
    if optional.get("workflow_id") is not None:
        _req_str(optional["workflow_id"], f"{label}.workflow_id")
    if optional.get("arm_kind") not in (None, "direct_sequential", "native_parallel", "frontierease"):
        raise ValueError(f"{label}.arm_kind is invalid")
    sessions = _str_list(obj["sessions"], f"{label}.sessions")
    worker_task_ids = _str_list(obj["worker_task_ids"], f"{label}.worker_task_ids")
    if arm_name == "baseline" and worker_task_ids:
        raise ValueError(f"{label}.worker_task_ids must be empty for baseline")
    return {
        **optional,
        "sessions": sessions,
        "worker_task_ids": worker_task_ids,
        "verified": _opt_bool(obj["verified"], f"{label}.verified"),
        "wall_s": _opt_nonneg_float(obj["wall_s"], f"{label}.wall_s"),
        "interventions": _opt_nonneg_int(obj["interventions"], f"{label}.interventions"),
        "rework": _opt_nonneg_int(obj["rework"], f"{label}.rework"),
        "cache_cold": _opt_bool(obj["cache_cold"], f"{label}.cache_cold"),
    }


def load_manifest(path: Path | str) -> dict[str, Any]:
    """Load and strictly validate a version-1 paired-run manifest JSON file."""
    text = Path(path).read_text(encoding="utf-8")
    try:
        raw = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError("manifest is not valid JSON") from exc

    root = _check_exact_keys(raw, _MANIFEST_KEYS, "manifest")
    version = root["version"]
    if isinstance(version, bool) or version != 1:
        raise ValueError("unsupported manifest version")

    raw_pairs = root["pairs"]
    if not isinstance(raw_pairs, list):
        raise ValueError("manifest.pairs must be a list")

    pairs: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for idx, raw_pair in enumerate(raw_pairs):
        label = f"pairs[{idx}]"
        obj = _check_exact_keys(raw_pair, _PAIR_KEYS, label)
        pair_id = _req_str(obj["pair_id"], f"{label}.pair_id")
        if pair_id in seen_ids:
            raise ValueError("duplicate pair_id in manifest")
        seen_ids.add(pair_id)

        caller = obj["caller"]
        if not isinstance(caller, str) or caller not in _CALLERS:
            raise ValueError(f"{label}.caller must be 'claude_code' or 'codex'")

        raw_arms = _check_exact_keys(obj["arms"], _ARMS_KEYS, f"{label}.arms")
        pairs.append(
            {
                "pair_id": pair_id,
                "task": _req_str(obj["task"], f"{label}.task"),
                "caller": caller,
                "model": _opt_str(obj["model"], f"{label}.model"),
                "reasoning": _opt_str(obj["reasoning"], f"{label}.reasoning"),
                "arms": {
                    "baseline": _validate_arm(raw_arms["baseline"], "baseline", label),
                    "treatment": _validate_arm(raw_arms["treatment"], "treatment", label),
                },
            }
        )

    return {"version": 1, "pairs": pairs}


def _sum_token_categories(events: list[UsageEvent]) -> tuple[dict[str, int | None], int | None]:
    tokens: dict[str, int | None] = {}
    for cat, attr in _ALL_CATEGORIES:
        vals: list[int] = [getattr(e, attr) for e in events if getattr(e, attr) is not None]
        tokens[cat] = sum(vals) if vals else None
    primary_vals: list[int] = [v for cat, _ in _PRIMARY_CATEGORIES if (v := tokens[cat]) is not None]
    total = sum(primary_vals) if primary_vals else None
    return tokens, total


def _arm_costs(events: list[UsageEvent], catalog: Catalog | None) -> dict[str, Any]:
    client_vals = [e.cost_usd for e in events if e.cost_kind == "client_estimate" and e.cost_usd is not None]
    client_reported = sum(client_vals) if client_vals else None

    api_total = 0.0
    api_count = 0
    missing_prices: set[str] = set()
    if catalog is not None:
        for event in events:
            if not any(getattr(event, f) is not None for f in TOKEN_FIELDS):
                continue
            est = estimate_cost(event, catalog)
            if est.amount_usd is not None:
                api_total += est.amount_usd
                api_count += 1
            elif est.missing:
                model_label = event.model or "unknown"
                for cat in est.missing:
                    missing_prices.add(f"{model_label}:{cat}")
            else:
                missing_prices.add(event.model or "unknown")

    missing_list = sorted(missing_prices)
    api_equiv = None if (missing_list or api_count == 0) else api_total
    return {
        "api_equivalent_cost_usd": api_equiv,
        "api_equivalent_missing_prices": missing_list,
        "client_reported_cost_usd": client_reported,
    }


def _summarize_arm(arm: dict[str, Any], events: list[UsageEvent], catalog: Catalog | None) -> dict[str, Any]:
    session_set = set(arm["sessions"])
    raw_caller = [e for e in events if e.role == "caller" and e.session_id in session_set]
    caller_events, overlap_notes = _deoverlap_events(raw_caller)
    prem_tokens, prem_total = _sum_token_categories(caller_events)
    costs = _arm_costs(caller_events, catalog)

    task_set = set(arm["worker_task_ids"])
    worker_events = [e for e in events if e.role == "worker" and e.task_id is not None and e.task_id in task_set]
    worker_tokens, worker_total = _sum_token_categories(worker_events)
    metered_vals = [e.cost_usd for e in worker_events if e.cost_kind == "metered" and e.cost_usd is not None]

    if prem_total is not None and worker_total is not None:
        workflow_total: int | None = prem_total + worker_total
    elif prem_total is not None:
        workflow_total = prem_total
    else:
        workflow_total = worker_total

    return {
        "cache_cold": arm["cache_cold"],
        "events_caller": len(caller_events),
        "events_dropped_overlap": len(raw_caller) - len(caller_events),
        "interventions": arm["interventions"],
        "overlap_notes": overlap_notes,
        "premium": {
            "api_equivalent_cost_usd": costs["api_equivalent_cost_usd"],
            "api_equivalent_missing_prices": costs["api_equivalent_missing_prices"],
            "client_reported_cost_usd": costs["client_reported_cost_usd"],
            "tokens": prem_tokens,
            "total_tokens": prem_total,
        },
        "rework": arm["rework"],
        "sessions": list(arm["sessions"]),
        "total_observed_workflow_tokens": workflow_total,
        "verified": arm["verified"],
        "wall_s": arm["wall_s"],
        "worker": {
            "events": len(worker_events),
            "metered_cost_usd": sum(metered_vals) if metered_vals else None,
            "task_ids": list(arm["worker_task_ids"]),
            "tokens": worker_tokens,
            "total_tokens": worker_total,
        },
    }


def _delta_pair(base: int | float | None, treat: int | float | None) -> dict[str, int | float | None]:
    if base is None or treat is None:
        return {"absolute": None, "relative": None}
    diff = base - treat
    rel = (diff / base) if base != 0 else None
    return {"absolute": diff, "relative": rel}


def _evaluate_pair(pair: dict[str, Any], events: list[UsageEvent], catalog: Catalog | None) -> dict[str, Any]:
    base = _summarize_arm(pair["arms"]["baseline"], events, catalog)
    treat = _summarize_arm(pair["arms"]["treatment"], events, catalog)

    reasons: list[str] = []
    caveats: list[str] = []
    if base["verified"] is not True:
        reasons.append("baseline_not_verified")
    if treat["verified"] is not True:
        reasons.append("treatment_not_verified")
    if base["premium"]["total_tokens"] is None:
        reasons.append("baseline_usage_unknown")
    if treat["premium"]["total_tokens"] is None:
        reasons.append("treatment_usage_unknown")

    base_cold = base["cache_cold"]
    treat_cold = treat["cache_cold"]
    if base_cold is None or treat_cold is None:
        caveats.append("cache_conditions_unknown")
    elif base_cold != treat_cold:
        reasons.append("cache_conditions_differ")

    status = "verified_savings_measured" if not reasons else "no_verified_claim"

    cat_savings = {
        cat: _delta_pair(base["premium"]["tokens"][cat], treat["premium"]["tokens"][cat])
        for cat, _ in _PRIMARY_CATEGORIES
    }
    total_savings = _delta_pair(base["premium"]["total_tokens"], treat["premium"]["total_tokens"])
    cost_savings = _delta_pair(
        base["premium"]["api_equivalent_cost_usd"], treat["premium"]["api_equivalent_cost_usd"]
    )
    workflow_delta = _delta_pair(base["total_observed_workflow_tokens"], treat["total_observed_workflow_tokens"])
    wall_delta = _delta_pair(base["wall_s"], treat["wall_s"])

    return {
        "arms": {"baseline": base, "treatment": treat},
        "caller": pair["caller"],
        "caveats": caveats,
        "model": pair["model"],
        "pair_id": pair["pair_id"],
        "reasoning": pair["reasoning"],
        "reasons": reasons,
        "savings": {
            "api_equivalent_cost_usd": cost_savings,
            "by_category": cat_savings,
            "premium_total_tokens": total_savings,
        },
        "status": status,
        "task": pair["task"],
        "total_observed_workflow_tokens": {
            "absolute_savings": workflow_delta["absolute"],
            "baseline": base["total_observed_workflow_tokens"],
            "label": "premium + worker",
            "relative_savings": workflow_delta["relative"],
            "treatment": treat["total_observed_workflow_tokens"],
        },
        "wall_clock": {
            "baseline_s": base["wall_s"],
            "delta_s": wall_delta["absolute"],
            "relative_delta": wall_delta["relative"],
            "treatment_s": treat["wall_s"],
        },
    }


def compute_savings(
    manifest: dict[str, Any],
    events: list[UsageEvent],
    catalog: Catalog | None = None,
) -> dict[str, Any]:
    """Compute deterministic, JSON-serializable paired-run savings from a manifest and UsageEvents."""
    pair_results = [_evaluate_pair(pair, events, catalog) for pair in manifest["pairs"]]
    claimed = [p for p in pair_results if p["status"] == "verified_savings_measured"]

    if claimed:
        sum_base = sum(p["arms"]["baseline"]["premium"]["total_tokens"] for p in claimed)
        sum_treat = sum(p["arms"]["treatment"]["premium"]["total_tokens"] for p in claimed)
        agg_delta = _delta_pair(sum_base, sum_treat)
        base_costs = [p["arms"]["baseline"]["premium"]["api_equivalent_cost_usd"] for p in claimed]
        treat_costs = [p["arms"]["treatment"]["premium"]["api_equivalent_cost_usd"] for p in claimed]
        if all(c is not None for c in base_costs) and all(c is not None for c in treat_costs):
            cost_base_sum: float | None = sum(c for c in base_costs if c is not None)
            cost_treat_sum: float | None = sum(c for c in treat_costs if c is not None)
            agg_cost = _delta_pair(cost_base_sum, cost_treat_sum)
        else:
            cost_base_sum = None
            cost_treat_sum = None
            agg_cost = {"absolute": None, "relative": None}
        aggregate: dict[str, Any] = {
            "api_equivalent_cost_usd": {
                "absolute_savings": agg_cost["absolute"],
                "baseline": cost_base_sum,
                "relative_savings": agg_cost["relative"],
                "treatment": cost_treat_sum,
            },
            "baseline_premium_total_tokens": sum_base,
            "historical_estimates_excluded": True,
            "n_claims": len(claimed),
            "n_pairs": len(pair_results),
            "premium_total_tokens": {
                "absolute_savings": agg_delta["absolute"],
                "relative_savings": agg_delta["relative"],
            },
            "status": "verified_savings_measured",
            "treatment_premium_total_tokens": sum_treat,
        }
    else:
        aggregate = {
            "api_equivalent_cost_usd": {
                "absolute_savings": None,
                "baseline": None,
                "relative_savings": None,
                "treatment": None,
            },
            "baseline_premium_total_tokens": None,
            "historical_estimates_excluded": True,
            "n_claims": 0,
            "n_pairs": len(pair_results),
            "premium_total_tokens": {
                "absolute_savings": None,
                "relative_savings": None,
            },
            "status": "no_verified_claim",
            "treatment_premium_total_tokens": None,
        }

    result = {
        "aggregate": aggregate,
        "basis": BASIS_NOTE,
        "pairs": pair_results,
        "version": manifest["version"],
    }
    sorted_result: dict[str, Any] = _sort_keys_recursive(result)
    return sorted_result


def annotate_with_evaluation(result: dict[str, Any], manifest: dict[str, Any], rows: list[dict[str, Any]]) -> None:
    """Attach per-arm evaluation evidence (quality, first pass, interventions, timing) and methodology caveats.

    Quality, duration and rework stay separate dimensions; nothing here changes the premium-token claim status.
    """
    by_id = {row["workflow_id"]: row for row in rows}
    raw_pairs = {pair["pair_id"]: pair for pair in manifest["pairs"]}
    for pair in result["pairs"]:
        arms = raw_pairs[pair["pair_id"]]["arms"]
        evaluation: dict[str, Any] = {}
        for name in ("baseline", "treatment"):
            arm = arms[name]
            row = by_id.get(arm.get("workflow_id")) if arm.get("workflow_id") else None
            evaluation[name] = {
                "arm_kind": arm.get("arm_kind"),
                "workflow_id": arm.get("workflow_id"),
                "disposition": row.get("disposition") if row else None,
                "first_pass_derived": row["disposition"].get("first_pass_derived") if row and row.get("disposition") else None,
                "interventions": row.get("interventions") if row else None,
                "mandatory_gates_ok": row.get("mandatory_gates_ok") if row else None,
                "quality_final_result": row.get("quality_final_result") if row else None,
                "timing": row.get("timing") if row else None,
            }
        caveats = pair["caveats"]
        base_kind = evaluation["baseline"]["arm_kind"]
        if base_kind is None:
            caveats.append("baseline_kind_unknown")
        treat_timing = evaluation["treatment"]["timing"] or {}
        parallelism = (treat_timing.get("worker_execution") or {}).get("effective_parallelism")
        if base_kind == "direct_sequential" and isinstance(parallelism, (int, float)) and parallelism > 1:
            caveats.append("parallel_gain_not_attributable_vs_sequential_baseline")
        pair["evaluation"] = evaluation


def _fmt_pct(rel: float | None) -> str:
    if rel is None:
        return "null"
    return f"{rel * 100.0:.1f}%"


def _fmt_val(val: int | float | None) -> str:
    if val is None:
        return "null"
    if isinstance(val, float):
        return f"{val:.4f}"
    return str(val)


def render_text(result: dict[str, Any]) -> str:
    """Render a compact (<= 30 lines) plain-text summary of paired-run savings."""
    agg = result["aggregate"]
    pt = agg["premium_total_tokens"]
    lines: list[str] = [
        f"Savings Summary: status={agg['status']} claims={agg['n_claims']}/{agg['n_pairs']} "
        f"(historical_estimates_excluded={str(agg['historical_estimates_excluded']).lower()})",
        f"Aggregate premium tokens: base={_fmt_val(agg['baseline_premium_total_tokens'])} "
        f"treat={_fmt_val(agg['treatment_premium_total_tokens'])} "
        f"saved={_fmt_val(pt['absolute_savings'])} ({_fmt_pct(pt['relative_savings'])})",
    ]
    for pair in result["pairs"]:
        if len(lines) >= 28:
            break
        tag = "VERIFIED" if pair["status"] == "verified_savings_measured" else "NOT_VERIFIED"
        sav = pair["savings"]["premium_total_tokens"]
        wf = pair["total_observed_workflow_tokens"]
        reason_str = f" reasons={','.join(pair['reasons'])}" if pair["reasons"] else ""
        caveat_str = f" caveats={','.join(pair['caveats'])}" if pair["caveats"] else ""
        lines.append(
            f"  [{tag}] {pair['pair_id']} ({pair['caller']}): "
            f"prem_saved={_fmt_val(sav['absolute'])} ({_fmt_pct(sav['relative'])}) "
            f"workflow={_fmt_val(wf['baseline'])}->{_fmt_val(wf['treatment'])}"
            f"{reason_str}{caveat_str}"
        )
    lines.append(f"Basis: {result['basis']}")
    return "\n".join(lines[:30])


class _SavingsArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        self.exit(2, "Invalid savings arguments; use --help.\n")


def _build_parser() -> argparse.ArgumentParser:
    parser = _SavingsArgumentParser(
        prog="frontierease report savings",
        description="Compute verified token and cost savings from paired-run manifests",
    )
    parser.add_argument("--manifest", type=Path, default=None, help="path to pairs manifest JSON")
    parser.add_argument("--ledger", type=Path, default=None, help="path to usage.sqlite3")
    parser.add_argument("--database", type=Path, default=None, help="telemetry database with worker tasks")
    parser.add_argument("--prices", type=Path, default=None, help="path to price catalog JSON")
    parser.add_argument("--json", action="store_true", help="emit JSON output")
    return parser


def run_savings_cli(argv: list[str]) -> int:
    """CLI entrypoint for `frontierease report savings` semantics."""
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    if args.manifest is None:
        print("Missing required --manifest option.", file=sys.stderr)
        return 2

    try:
        manifest = load_manifest(args.manifest)
    except (OSError, ValueError):
        print("Invalid or unreadable manifest.", file=sys.stderr)
        return 2

    if args.ledger is not None:
        ledger_path = Path(args.ledger)
    else:
        try:
            from frontierease.telemetry import default_database_path

            ledger_path = Path(default_database_path()).parent / "usage.sqlite3"
        except (ImportError, OSError):
            print("Unable to resolve ledger path.", file=sys.stderr)
            return 2

    if not ledger_path.is_file():
        print("Usage ledger does not exist.", file=sys.stderr)
        return 2

    try:
        catalog = load_catalog(args.prices)
    except (OSError, ValueError):
        print("Invalid price catalog.", file=sys.stderr)
        return 2

    try:
        events = UsageLedger(ledger_path).events()
        if args.database is not None:
            from .report import _load_worker_events

            events = events + _load_worker_events(args.database)
    except (OSError, sqlite3.Error, ValueError):
        print("Failed to read usage ledger.", file=sys.stderr)
        return 2

    result = compute_savings(manifest, events, catalog=catalog)
    if any(arm.get("workflow_id") for pair in manifest["pairs"] for arm in pair["arms"].values()):
        from .evalreport import build_workflow_rows
        from .evalstore import EvaluationStore

        annotate_with_evaluation(result, manifest, build_workflow_rows(EvaluationStore(ledger_path), events))
    if args.json:
        print(json.dumps(result, allow_nan=False, sort_keys=True))
    else:
        print(render_text(result))
    return 0


def main(argv: list[str] | None = None) -> int:
    """Main entrypoint delegating to run_savings_cli."""
    return run_savings_cli(sys.argv[1:] if argv is None else argv)


if __name__ == "__main__":
    raise SystemExit(main())
