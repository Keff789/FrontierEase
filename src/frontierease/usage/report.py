"""Usage reporting, de-overlap, worker attribution, cost separation and CLI."""

from __future__ import annotations

import argparse
import csv
import io
import json
import sqlite3
import sys
from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, NoReturn

from frontierease.usage.events import TOKEN_FIELDS, UsageEvent
from frontierease.usage.ledger import UsageLedger
from frontierease.usage.prices import Catalog, estimate_cost, load_catalog

_TERMINAL_STATUSES = frozenset({"completed", "failed", "timed_out", "cancelled"})
_SCOPE_PRIORITY = {"request": 0, "turn": 1, "session": 2}
_TOKEN_CATEGORY_MAP = (
    ("input", "input_tokens"),
    ("cache_read", "cache_read_tokens"),
    ("cache_write", "cache_write_tokens"),
    ("output", "output_tokens"),
    ("reasoning", "reasoning_tokens"),
)
_CSV_INJECTION_PREFIXES = ("=", "+", "-", "@")


def _get_field(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _parse_ts(ts: str | None) -> datetime | None:
    if not ts or not isinstance(ts, str):
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _duration_ms_from_task(task: Any, metrics: Any, started_at: str | None, ended_at: str | None) -> float | None:
    dur = _get_field(task, "duration_ms")
    if isinstance(dur, (int, float)) and not isinstance(dur, bool):
        return float(dur)
    start_dt = _parse_ts(started_at)
    end_dt = _parse_ts(ended_at)
    if start_dt is not None and end_dt is not None:
        return max(0.0, (end_dt - start_dt).total_seconds() * 1000.0)
    if metrics is not None:
        for key in ("end_to_end_ms", "backend_roundtrip_ms"):
            val = _get_field(metrics, key)
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                return float(val)
    return None


def worker_events(tasks: Iterable[Any]) -> list[UsageEvent]:
    """Convert terminal direct-scope worker tasks into canonical UsageEvent records."""
    events: list[UsageEvent] = []
    for task in tasks:
        if _get_field(task, "usage_scope") != "direct":
            continue
        if _get_field(task, "status") not in _TERMINAL_STATUSES:
            continue
        task_id = _get_field(task, "task_id")
        backend = _get_field(task, "backend")
        model = _get_field(task, "model")
        started_at = _get_field(task, "started_at")
        ended_at = _get_field(task, "ended_at")
        metrics = _get_field(task, "metrics")
        cost_usd = _get_field(metrics, "cost_usd") if metrics is not None else None
        attributes: dict[str, Any] = {}
        if isinstance(backend, str) and backend:
            attributes["backend"] = backend
        agent_version = _get_field(task, "agent_version")
        if isinstance(agent_version, str) and agent_version:
            attributes["agent_version"] = agent_version
        events.append(
            UsageEvent(
                source="frontierease_task",
                caller="other",
                role="worker",
                session_id=None,
                request_id=task_id,
                model=model,
                timestamp=ended_at or started_at,
                scope="request",
                task_id=task_id,
                input_tokens=_get_field(metrics, "input_tokens") if metrics is not None else None,
                cache_read_tokens=_get_field(metrics, "cache_read_tokens") if metrics is not None else None,
                cache_write_tokens=_get_field(metrics, "cache_write_tokens") if metrics is not None else None,
                output_tokens=_get_field(metrics, "output_tokens") if metrics is not None else None,
                reasoning_tokens=_get_field(metrics, "reasoning_tokens") if metrics is not None else None,
                requests=1,
                duration_ms=_duration_ms_from_task(task, metrics, started_at, ended_at),
                cost_usd=float(cost_usd) if cost_usd is not None else None,
                cost_kind="metered" if cost_usd is not None else "unknown",
                attributes=attributes,
            )
        )
    return events


def _in_window(
    ts: str | None,
    since_dt: datetime | None,
    until_dt: datetime | None,
    since: str | None,
    until: str | None,
) -> bool:
    if since is None and until is None:
        return True
    if ts is None:
        return False
    dt = _parse_ts(ts)
    if dt is not None and (since_dt is not None or until_dt is not None):
        if since_dt is not None and dt < since_dt:
            return False
        if until_dt is not None and dt > until_dt:
            return False
        return True
    if since is not None and ts < since:
        return False
    if until is not None and ts > until:
        return False
    return True


def _deoverlap_events(events: list[UsageEvent]) -> tuple[list[UsageEvent], list[str]]:
    """Prefer request over turn over session within each (caller, session_id)."""
    best_priority: dict[tuple[str, str], int] = {}
    for event in events:
        if event.session_id is None:
            continue
        key = (event.caller, event.session_id)
        prio = _SCOPE_PRIORITY.get(event.scope, 2)
        if key not in best_priority or prio < best_priority[key]:
            best_priority[key] = prio

    kept: list[UsageEvent] = []
    notes: set[str] = set()
    for event in events:
        if event.session_id is None:
            kept.append(event)
            continue
        key = (event.caller, event.session_id)
        best = best_priority[key]
        if _SCOPE_PRIORITY.get(event.scope, 2) == best:
            kept.append(event)
        elif best == 0:
            notes.add(f"{event.caller}:{event.session_id}: request-level source preferred")
        elif best == 1:
            notes.add(f"{event.caller}:{event.session_id}: turn-level source preferred")
    return kept, sorted(notes)


def _summarize_group(events: list[UsageEvent]) -> dict[str, Any]:
    tokens: dict[str, dict[str, Any]] = {}
    for cat, attr in _TOKEN_CATEGORY_MAP:
        known = 0
        unknown = 0
        total = 0
        for event in events:
            val = getattr(event, attr)
            if val is None:
                unknown += 1
            else:
                known += 1
                total += val
        tokens[cat] = {
            "basis": "measured" if known > 0 else "unknown",
            "known_events": known,
            "unknown_events": unknown,
            "value": total if known > 0 else None,
        }

    req_known = 0
    req_unknown = 0
    req_total = 0
    dur_known = 0
    dur_unknown = 0
    dur_total = 0.0
    for event in events:
        if event.requests is None:
            req_unknown += 1
        else:
            req_known += 1
            req_total += event.requests
        if event.duration_ms is None:
            dur_unknown += 1
        else:
            dur_known += 1
            dur_total += event.duration_ms

    return {
        "duration_ms": {
            "basis": "measured" if dur_known > 0 else "unknown",
            "known_events": dur_known,
            "unknown_events": dur_unknown,
            "value": dur_total if dur_known > 0 else None,
        },
        "events": len(events),
        "requests": {
            "basis": "measured" if req_known > 0 else "unknown",
            "known_events": req_known,
            "unknown_events": req_unknown,
            "value": req_total if req_known > 0 else None,
        },
        "tokens": tokens,
    }


def _worker_key(event: UsageEvent) -> str:
    attrs = event.attributes or {}
    agent = attrs.get("agent") or attrs.get("worker") or attrs.get("backend")
    model = event.model
    if agent and model:
        return f"{agent}/{model}"
    if agent:
        return str(agent)
    if model:
        return model
    return "unknown"


def _compute_costs(events: list[UsageEvent], catalog: Catalog | None) -> dict[str, Any]:
    client_total = 0.0
    client_count = 0
    metered_total = 0.0
    metered_count = 0
    unknown_cost_events = 0

    for event in events:
        if event.cost_kind == "client_estimate" and event.cost_usd is not None:
            client_total += event.cost_usd
            client_count += 1
        elif event.cost_kind == "metered" and event.cost_usd is not None:
            metered_total += event.cost_usd
            metered_count += 1
        elif event.cost_kind == "unknown" or event.cost_usd is None:
            unknown_cost_events += 1

    api_total = 0.0
    api_count = 0
    missing_prices: set[str] = set()
    if catalog is not None:
        for event in events:
            has_tokens = any(getattr(event, f) is not None for f in TOKEN_FIELDS)
            if not has_tokens:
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
    if missing_list or api_count == 0:
        api_equiv: dict[str, Any] = {
            "basis": "unknown",
            "missing_prices": missing_list,
            "value": None,
        }
    else:
        api_equiv = {
            "basis": "estimated",
            "missing_prices": [],
            "value": api_total,
        }

    return {
        "api_equivalent_estimate_usd": api_equiv,
        "client_reported_estimate_usd": {
            "basis": "estimated" if client_count > 0 else "unknown",
            "events": client_count,
            "value": client_total if client_count > 0 else None,
        },
        "electricity_usd": {
            "basis": "unknown",
            "value": None,
        },
        "metered_usd": {
            "basis": "measured" if metered_count > 0 else "unknown",
            "events": metered_count,
            "value": metered_total if metered_count > 0 else None,
        },
        "subscription_usd": {
            "basis": "unknown",
            "note": "not derived from tokens",
            "value": None,
        },
        "unknown_cost_events": unknown_cost_events,
    }


def _attribute_workers(
    events: list[UsageEvent], slack_s: float
) -> dict[str, Any]:
    caller_times: dict[str, list[float]] = {}
    for event in events:
        if event.role != "caller" or event.scope != "request" or event.session_id is None:
            continue
        dt = _parse_ts(event.timestamp)
        if dt is not None:
            caller_times.setdefault(event.session_id, []).append(dt.timestamp())

    attributed: list[UsageEvent] = []
    unattributed: list[UsageEvent] = []
    by_session: dict[str, list[UsageEvent]] = {}

    for event in events:
        if event.role != "worker":
            continue
        end_dt = _parse_ts(event.timestamp)
        if end_dt is None:
            unattributed.append(event)
            continue
        t_end = end_dt.timestamp()
        t_start = t_end - (event.duration_ms / 1000.0) if event.duration_ms and event.duration_ms > 0 else t_end
        win_lo = t_start - slack_s
        win_hi = t_end + slack_s

        matches = [
            sid
            for sid, times in caller_times.items()
            if any(win_lo <= t <= win_hi for t in times)
        ]
        if len(matches) == 1:
            sid = matches[0]
            attributed.append(event)
            by_session.setdefault(sid, []).append(event)
        else:
            unattributed.append(event)

    return {
        "attributed": _summarize_group(attributed),
        "by_session": {sid: _summarize_group(evts) for sid, evts in sorted(by_session.items())},
        "unattributed": _summarize_group(unattributed),
    }


def _sort_keys_recursive(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: _sort_keys_recursive(obj[k]) for k in sorted(obj)}
    if isinstance(obj, list):
        return [_sort_keys_recursive(item) for item in obj]
    return obj


def build_report(
    events: list[UsageEvent],
    *,
    catalog: Catalog | None = None,
    title: str = "Usage Report",
    since: str | None = None,
    until: str | None = None,
    attribution_slack_s: float = 60.0,
) -> dict[str, Any]:
    """Build a deterministic, JSON-serializable usage report from UsageEvents."""
    since_dt = _parse_ts(since)
    until_dt = _parse_ts(until)
    filtered = [e for e in events if _in_window(e.timestamp, since_dt, until_dt, since, until)]
    active, notes = _deoverlap_events(filtered)

    role_caller_groups: dict[str, list[UsageEvent]] = {}
    model_groups: dict[str, list[UsageEvent]] = {}
    worker_groups: dict[str, list[UsageEvent]] = {}
    for event in active:
        role_caller_groups.setdefault(f"{event.role}:{event.caller}", []).append(event)
        model_groups.setdefault(event.model if event.model is not None else "unknown", []).append(event)
        if event.role == "worker":
            worker_groups.setdefault(_worker_key(event), []).append(event)

    partial_sessions: set[str] = set()
    for event in active:
        if event.session_id is None:
            continue
        has_none_tokens = any(getattr(event, f) is None for f in TOKEN_FIELDS)
        if has_none_tokens or event.scope != "request" or event.timestamp is None:
            partial_sessions.add(event.session_id)

    ts_pairs: list[tuple[datetime, str]] = []
    for event in filtered:
        dt = _parse_ts(event.timestamp)
        if dt is not None and event.timestamp is not None:
            ts_pairs.append((dt, event.timestamp))
    ts_pairs.sort(key=lambda pair: (pair[0], pair[1]))

    report: dict[str, Any] = {
        "by_model": {k: _summarize_group(v) for k, v in sorted(model_groups.items())},
        "by_role_caller": {k: _summarize_group(v) for k, v in sorted(role_caller_groups.items())},
        "by_worker": {k: _summarize_group(v) for k, v in sorted(worker_groups.items())},
        "costs": _compute_costs(active, catalog),
        "coverage": {
            "events_dropped_overlap": len(filtered) - len(active),
            "events_included": len(active),
            "events_total": len(filtered),
            "first_timestamp": ts_pairs[0][1] if ts_pairs else None,
            "last_timestamp": ts_pairs[-1][1] if ts_pairs else None,
            "notes": notes,
            "sessions_with_partial_data": sorted(partial_sessions),
            "sources": sorted({e.source for e in filtered}),
        },
        "since": since,
        "title": title,
        "totals": _summarize_group(active),
        "until": until,
        "worker_attribution": _attribute_workers(active, attribution_slack_s),
    }
    result: dict[str, Any] = _sort_keys_recursive(report)
    return result


def _fmt_num(val: Any) -> str:
    if val is None:
        return "null"
    if isinstance(val, float):
        return f"{val:.4f}"
    return str(val)


def render_text(report: dict[str, Any]) -> str:
    """Render a compact (<= 40 lines) human table with measured/estimated/unknown sections."""
    tokens = report["totals"]["tokens"]
    costs = report["costs"]
    cov = report["coverage"]
    lines: list[str] = [
        f"{report['title']} ({report.get('since') or '*'} .. {report.get('until') or '*'})",
        f"events={cov['events_included']}/{cov['events_total']} sources={','.join(cov['sources']) or 'none'}",
        "measured:",
        "  tokens: "
        + " ".join(f"{cat}={_fmt_num(tokens[cat]['value'])}" for cat, _ in _TOKEN_CATEGORY_MAP),
        f"  requests={_fmt_num(report['totals']['requests']['value'])} "
        f"duration_ms={_fmt_num(report['totals']['duration_ms']['value'])}",
        f"  metered_usd={_fmt_num(costs['metered_usd']['value'])}",
        "estimated:",
        f"  client_reported_estimate_usd={_fmt_num(costs['client_reported_estimate_usd']['value'])}",
        f"  api_equivalent_estimate_usd={_fmt_num(costs['api_equivalent_estimate_usd']['value'])}",
        "unknown:",
        f"  subscription_usd={_fmt_num(costs['subscription_usd']['value'])} ({costs['subscription_usd']['note']})",
        f"  electricity_usd={_fmt_num(costs['electricity_usd']['value'])} "
        f"unknown_cost_events={costs['unknown_cost_events']}",
    ]
    missing = costs["api_equivalent_estimate_usd"].get("missing_prices") or []
    if missing:
        lines.append(f"  missing_prices={','.join(missing[:5])}")
    if cov["sessions_with_partial_data"]:
        lines.append(f"  partial_sessions={len(cov['sessions_with_partial_data'])}")
    if report["by_role_caller"]:
        lines.append("by_role_caller:")
        for key, grp in sorted(report["by_role_caller"].items())[:6]:
            t = grp["tokens"]
            lines.append(
                f"  {key}: in={_fmt_num(t['input']['value'])} out={_fmt_num(t['output']['value'])} "
                f"reqs={_fmt_num(grp['requests']['value'])}"
            )
    if report["by_model"]:
        lines.append("by_model:")
        for key, grp in sorted(report["by_model"].items())[:6]:
            t = grp["tokens"]
            lines.append(
                f"  {key}: in={_fmt_num(t['input']['value'])} out={_fmt_num(t['output']['value'])}"
            )
    if report["by_worker"]:
        lines.append("by_worker:")
        for key, grp in sorted(report["by_worker"].items())[:4]:
            t = grp["tokens"]
            lines.append(
                f"  {key}: in={_fmt_num(t['input']['value'])} out={_fmt_num(t['output']['value'])}"
            )
    wa = report["worker_attribution"]
    lines.append(
        f"worker_attribution: attributed_events={wa['attributed']['events']} "
        f"unattributed_events={wa['unattributed']['events']}"
    )
    return "\n".join(lines[:40])


def _csv_safe(cell: Any) -> str:
    if cell is None:
        return ""
    text = str(cell)
    if text.startswith(_CSV_INJECTION_PREFIXES):
        return "'" + text
    return text


def _append_group_rows(rows: list[tuple[str, str, str, Any, str]], section: str, key: str, grp: dict[str, Any]) -> None:
    for cat, _ in _TOKEN_CATEGORY_MAP:
        entry = grp["tokens"][cat]
        rows.append((section, key, f"tokens.{cat}", entry["value"], entry["basis"]))
    rows.append((section, key, "requests", grp["requests"]["value"], grp["requests"]["basis"]))
    rows.append((section, key, "duration_ms", grp["duration_ms"]["value"], grp["duration_ms"]["basis"]))


def render_csv(report: dict[str, Any]) -> str:
    """Render flat (section, key, metric, value, basis) rows with CSV injection guard."""
    rows: list[tuple[str, str, str, Any, str]] = []
    _append_group_rows(rows, "totals", "all", report["totals"])

    costs = report["costs"]
    for metric in (
        "api_equivalent_estimate_usd",
        "client_reported_estimate_usd",
        "electricity_usd",
        "metered_usd",
        "subscription_usd",
    ):
        rows.append(("costs", "all", metric, costs[metric]["value"], costs[metric]["basis"]))
    rows.append(("costs", "all", "unknown_cost_events", costs["unknown_cost_events"], "measured"))

    for section in ("by_role_caller", "by_model", "by_worker"):
        for key, grp in sorted(report[section].items()):
            _append_group_rows(rows, section, key, grp)

    wa = report["worker_attribution"]
    for key in ("attributed", "unattributed"):
        _append_group_rows(rows, "worker_attribution", key, wa[key])

    cov = report["coverage"]
    for metric in ("events_total", "events_included", "events_dropped_overlap"):
        rows.append(("coverage", "all", metric, cov[metric], "measured"))
    rows.append(("coverage", "all", "sources", ",".join(cov["sources"]), "measured"))
    first_ts = cov["first_timestamp"]
    last_ts = cov["last_timestamp"]
    rows.append(("coverage", "all", "first_timestamp", first_ts, "measured" if first_ts else "unknown"))
    rows.append(("coverage", "all", "last_timestamp", last_ts, "measured" if last_ts else "unknown"))

    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(["section", "key", "metric", "value", "basis"])
    for row in rows:
        writer.writerow([_csv_safe(col) for col in row])
    return buf.getvalue()


class _ReportArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        self.exit(2, "Invalid report arguments; use --help.\n")


def _add_common_options(target: argparse.ArgumentParser, *, suppress: bool = False) -> None:
    default_unset = argparse.SUPPRESS if suppress else None
    if suppress:
        target.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="emit JSON report")
    else:
        target.add_argument("--json", action="store_true", help="emit JSON report")
    target.add_argument("--ledger", type=Path, default=default_unset, help="path to usage.sqlite3")
    target.add_argument("--database", type=Path, default=default_unset, help="path to telemetry database")
    target.add_argument("--prices", type=Path, default=default_unset, help="path to price catalog JSON")


def _build_parser() -> argparse.ArgumentParser:
    common: Any = argparse.ArgumentParser(add_help=False)
    _add_common_options(common, suppress=False)

    parser = _ReportArgumentParser(prog="frontierease-usage", description="Report local LLM usage and cost")
    _add_common_options(parser, suppress=True)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("today", parents=[common], help="report today's UTC usage")
    sub.add_parser("week", parents=[common], help="report this UTC week's usage")
    sess = sub.add_parser("session", parents=[common], help="report usage for one session")
    sess.add_argument("session_id")
    proj = sub.add_parser("project", parents=[common], help="report usage for one project")
    proj.add_argument("project_id")
    exp = sub.add_parser("export", parents=[common], help="export usage report")
    exp.add_argument("--format", choices=("csv",), required=True)
    exp.add_argument("--output", type=Path, default=None)
    sub.add_parser("savings", parents=[common], help="reserved")
    return parser


def _resolve_paths(
    args: argparse.Namespace, ledger_path: Path | None, telemetry_path: Path | None
) -> tuple[Path, Path | None]:
    db_path: Path | None = args.database if args.database is not None else telemetry_path
    if args.ledger is not None:
        return Path(args.ledger), db_path
    if ledger_path is not None:
        return Path(ledger_path), db_path
    if db_path is None:
        from frontierease.telemetry import default_database_path

        db_path = default_database_path()
    return Path(db_path).parent / "usage.sqlite3", db_path


def _load_worker_events(db_path: Path | None) -> list[UsageEvent]:
    if db_path is None or not db_path.is_file():
        return []
    try:
        from frontierease.telemetry import TelemetryStore
    except ImportError:
        return []
    store = TelemetryStore(db_path)
    return worker_events(store.list_tasks())


def main(
    argv: list[str] | None = None,
    *,
    ledger_path: Path | None = None,
    telemetry_path: Path | None = None,
) -> int:
    """CLI entrypoint for usage reporting."""
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    if args.command == "savings":
        print("not available", file=sys.stderr)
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
        catalog = load_catalog(args.prices)
    except (OSError, ValueError):
        print("Invalid price catalog.", file=sys.stderr)
        return 2

    now = datetime.now(timezone.utc)
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    since: str | None = None
    until: str | None = None
    session_id: str | None = None
    project_id: str | None = None
    title = "Usage Report"

    if args.command == "today":
        since = today_start.isoformat()
        until = (today_start + timedelta(days=1)).isoformat()
        title = "Usage Report (Today UTC)"
    elif args.command == "week":
        week_start = today_start - timedelta(days=today_start.weekday())
        since = week_start.isoformat()
        until = (week_start + timedelta(days=7)).isoformat()
        title = "Usage Report (Week UTC)"
    elif args.command == "session":
        session_id = args.session_id
        title = "Usage Report (Session)"
    elif args.command == "project":
        project_id = args.project_id
        title = "Usage Report (Project)"
    elif args.command == "export":
        title = "Usage Export"

    try:
        ledger = UsageLedger(resolved_ledger)
        events = ledger.events(since=since, until=until, session_id=session_id, project_id=project_id)
        if session_id is None and project_id is None:
            events.extend(_load_worker_events(resolved_db))
    except (OSError, sqlite3.Error, ValueError):
        print("Failed to read usage data.", file=sys.stderr)
        return 2

    report = build_report(events, catalog=catalog, title=title, since=since, until=until)

    if args.command == "export":
        csv_text = render_csv(report)
        if args.output is not None:
            try:
                args.output.write_text(csv_text, encoding="utf-8")
            except OSError:
                print("Failed to write export.", file=sys.stderr)
                return 2
        else:
            sys.stdout.write(csv_text)
        return 0

    if args.json:
        print(json.dumps(report, allow_nan=False, sort_keys=True))
    else:
        print(render_text(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
