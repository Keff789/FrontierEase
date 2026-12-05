"""Tests for frontierease.usage.report."""

from __future__ import annotations

import csv
import io
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from frontierease.usage.events import UsageEvent
from frontierease.usage.ledger import UsageLedger
from frontierease.usage.prices import load_catalog
from frontierease.usage.report import build_report, main, render_csv, render_text, worker_events


def _write_catalog(path: Path, entries: list[dict[str, Any]]) -> Path:
    path.write_text(json.dumps({"catalog_version": 1, "entries": entries}), encoding="utf-8")
    return path


def test_worker_events_direct_terminal_only() -> None:
    tasks = [
        {
            "task_id": "t-direct-done",
            "backend": "local_vllm",
            "model": "qwen-7b",
            "started_at": "2026-12-05T10:00:00Z",
            "ended_at": "2026-12-05T10:00:05Z",
            "status": "completed",
            "error_class": None,
            "usage_scope": "direct",
            "metrics": {"input_tokens": 100, "output_tokens": 50, "reasoning_tokens": None},
        },
        {
            "task_id": "t-agg",
            "backend": "local_vllm",
            "model": "qwen-7b",
            "started_at": "2026-12-05T10:00:00Z",
            "ended_at": "2026-12-05T10:00:10Z",
            "status": "completed",
            "error_class": None,
            "usage_scope": "aggregate",
            "metrics": {"input_tokens": 999, "output_tokens": 999},
        },
        {
            "task_id": "t-running",
            "backend": "local_vllm",
            "model": "qwen-7b",
            "started_at": "2026-12-05T10:00:00Z",
            "ended_at": None,
            "status": "running",
            "error_class": None,
            "usage_scope": "direct",
            "metrics": {"input_tokens": 10},
        },
    ]
    events = worker_events(tasks)
    assert len(events) == 1
    ev = events[0]
    assert ev.role == "worker"
    assert ev.source == "frontierease_task"
    assert ev.request_id == "t-direct-done"
    assert ev.input_tokens == 100
    assert ev.output_tokens == 50
    assert ev.reasoning_tokens is None
    assert ev.cache_read_tokens is None
    assert ev.duration_ms == 5000.0


def test_deoverlap_prefers_request_then_turn_over_session(tmp_path: Path) -> None:
    ledger = UsageLedger(tmp_path / "usage.sqlite3")
    ledger.add(
        [
            UsageEvent(
                source="claude_otel",
                caller="claude_code",
                role="caller",
                session_id="s1",
                request_id="r1",
                model="claude-sonnet",
                timestamp="2026-12-05T10:00:00Z",
                scope="request",
                input_tokens=100,
                output_tokens=20,
            ),
            UsageEvent(
                source="claude_json",
                caller="claude_code",
                role="caller",
                session_id="s1",
                request_id="t1",
                model="claude-sonnet",
                timestamp="2026-12-05T10:00:01Z",
                scope="turn",
                input_tokens=1000,
                output_tokens=200,
            ),
            UsageEvent(
                source="codex_json",
                caller="codex",
                role="caller",
                session_id="s2",
                request_id="t2",
                model="gpt-5",
                timestamp="2026-12-05T10:01:00Z",
                scope="turn",
                input_tokens=50,
                output_tokens=10,
            ),
            UsageEvent(
                source="codex_json",
                caller="codex",
                role="caller",
                session_id="s2",
                request_id="sess2",
                model="gpt-5",
                timestamp="2026-12-05T10:02:00Z",
                scope="session",
                input_tokens=500,
                output_tokens=100,
            ),
        ]
    )
    report = build_report(ledger.events(), title="Deoverlap")
    assert report["totals"]["tokens"]["input"]["value"] == 150
    assert report["totals"]["tokens"]["output"]["value"] == 30
    assert report["coverage"]["events_dropped_overlap"] == 2
    assert any("request-level source preferred" in note for note in report["coverage"]["notes"])


def test_unknown_stays_null_and_no_reasoning_double_count() -> None:
    events = [
        UsageEvent(
            source="codex_otel",
            caller="codex",
            role="caller",
            session_id="s1",
            request_id="r1",
            model="o3",
            timestamp="2026-12-05T10:00:00Z",
            scope="request",
            input_tokens=100,
            output_tokens=80,
            reasoning_tokens=50,
            cache_read_tokens=None,
            cache_write_tokens=None,
        )
    ]
    report = build_report(events, title="Unknowns")
    tokens = report["totals"]["tokens"]
    assert tokens["output"]["value"] == 80
    assert tokens["reasoning"]["value"] == 50
    assert tokens["cache_read"]["value"] is None
    assert tokens["cache_read"]["known_events"] == 0
    assert tokens["cache_read"]["unknown_events"] == 1
    assert tokens["cache_write"]["value"] is None
    text = render_text(report)
    assert "cache_read=null" in text
    assert "measured" in text
    assert "estimated" in text
    assert "unknown" in text
    assert len(text.splitlines()) <= 40


def test_attribution_ambiguity_and_single_match() -> None:
    caller_a = UsageEvent(
        source="claude_otel",
        caller="claude_code",
        role="caller",
        session_id="sess-a",
        request_id="ca1",
        timestamp="2026-12-05T10:00:00Z",
        scope="request",
        input_tokens=10,
        output_tokens=5,
    )
    caller_b = UsageEvent(
        source="codex_otel",
        caller="codex",
        role="caller",
        session_id="sess-b",
        request_id="cb1",
        timestamp="2026-12-05T10:00:20Z",
        scope="request",
        input_tokens=10,
        output_tokens=5,
    )
    caller_c = UsageEvent(
        source="claude_otel",
        caller="claude_code",
        role="caller",
        session_id="sess-c",
        request_id="cc1",
        timestamp="2026-12-05T12:00:00Z",
        scope="request",
        input_tokens=10,
        output_tokens=5,
    )
    workers = worker_events(
        [
            {
                "task_id": "w-ambiguous",
                "backend": "local",
                "model": "qwen",
                "started_at": "2026-12-05T10:00:05Z",
                "ended_at": "2026-12-05T10:00:10Z",
                "status": "completed",
                "usage_scope": "direct",
                "metrics": {"input_tokens": 200, "output_tokens": 40},
            },
            {
                "task_id": "w-unique",
                "backend": "local",
                "model": "qwen",
                "started_at": "2026-12-05T12:00:05Z",
                "ended_at": "2026-12-05T12:00:10Z",
                "status": "completed",
                "usage_scope": "direct",
                "metrics": {"input_tokens": 300, "output_tokens": 60},
            },
        ]
    )
    report = build_report([caller_a, caller_b, caller_c, *workers], title="Attribution", attribution_slack_s=60.0)
    wa = report["worker_attribution"]
    assert wa["attributed"]["tokens"]["input"]["value"] == 300
    assert wa["unattributed"]["tokens"]["input"]["value"] == 200
    assert "sess-c" in wa["by_session"]
    assert "sess-a" not in wa["by_session"]


def test_cost_separation_and_missing_prices(tmp_path: Path) -> None:
    cat_path = _write_catalog(
        tmp_path / "prices.json",
        [
            {
                "id": "sonnet-2026",
                "provider": "anthropic",
                "model_pattern": "claude-sonnet*",
                "effective_from": "2026-01-01",
                "effective_to": None,
                "currency": "USD",
                "per_million": {"input": 3.0, "cache_read": 0.3, "cache_write": 3.75, "output": 15.0},
                "source": "test",
                "kind": "api_equivalent",
            }
        ],
    )
    catalog = load_catalog(cat_path)
    events = [
        UsageEvent(
            source="claude_otel",
            caller="claude_code",
            role="caller",
            session_id="s1",
            request_id="r1",
            model="claude-sonnet-4",
            timestamp="2026-12-05T10:00:00Z",
            input_tokens=1_000_000,
            output_tokens=100_000,
            cost_usd=4.25,
            cost_kind="client_estimate",
        ),
        UsageEvent(
            source="frontierease_task",
            caller="other",
            role="worker",
            request_id="w1",
            model="claude-sonnet-4",
            timestamp="2026-12-05T10:01:00Z",
            input_tokens=500_000,
            output_tokens=0,
            cost_usd=1.50,
            cost_kind="metered",
        ),
    ]
    report = build_report(events, catalog=catalog, title="Costs")
    costs = report["costs"]
    assert costs["client_reported_estimate_usd"]["value"] == 4.25
    assert costs["client_reported_estimate_usd"]["basis"] == "estimated"
    assert costs["metered_usd"]["value"] == 1.50
    assert costs["metered_usd"]["basis"] == "measured"
    assert costs["api_equivalent_estimate_usd"]["value"] == 6.0
    assert costs["api_equivalent_estimate_usd"]["basis"] == "estimated"
    assert costs["subscription_usd"]["value"] is None
    assert costs["subscription_usd"]["note"] == "not derived from tokens"
    assert costs["electricity_usd"]["value"] is None

    # Adding an event with an unpriced model forces api_equivalent_estimate_usd to null + missing_prices
    events_missing = events + [
        UsageEvent(
            source="codex_otel",
            caller="codex",
            role="caller",
            session_id="s2",
            request_id="r2",
            model="unknown-model-x",
            timestamp="2026-12-05T10:02:00Z",
            input_tokens=100,
        )
    ]
    report_missing = build_report(events_missing, catalog=catalog, title="MissingPrice")
    assert report_missing["costs"]["api_equivalent_estimate_usd"]["value"] is None
    assert report_missing["costs"]["api_equivalent_estimate_usd"]["missing_prices"] == ["unknown-model-x"]


def test_csv_injection_guard_and_determinism() -> None:
    events = [
        UsageEvent(
            source="claude_otel",
            caller="claude_code",
            role="caller",
            session_id="s1",
            request_id="r1",
            model="=CMD()",
            timestamp="2026-12-05T10:00:00Z",
            input_tokens=10,
            attributes={"backend": "+evil"},
        ),
        UsageEvent(
            source="frontierease_task",
            caller="other",
            role="worker",
            request_id="w1",
            model="@macro",
            timestamp="2026-12-05T10:00:01Z",
            input_tokens=5,
            attributes={"agent": "-agent"},
        ),
    ]
    r1 = build_report(events, title="Det")
    r2 = build_report(events, title="Det")
    assert json.dumps(r1, sort_keys=True) == json.dumps(r2, sort_keys=True)
    assert render_text(r1) == render_text(r2)
    c1 = render_csv(r1)
    c2 = render_csv(r2)
    assert c1 == c2

    parsed_rows = list(csv.reader(io.StringIO(c1)))
    keys = [row[1] for row in parsed_rows[1:]]
    assert "'=CMD()" in keys
    assert "'-agent/@macro" in keys


def test_empty_ledger_and_cli(tmp_path: Path, capsys: Any) -> None:
    ledger_path = tmp_path / "usage.sqlite3"
    ledger = UsageLedger(ledger_path)

    empty_report = build_report(ledger.events(), title="Empty")
    assert empty_report["totals"]["events"] == 0
    assert empty_report["totals"]["tokens"]["input"]["value"] is None
    assert empty_report["coverage"]["first_timestamp"] is None

    now_ts = datetime.now(timezone.utc).isoformat()
    ledger.add(
        [
            UsageEvent(
                source="claude_otel",
                caller="claude_code",
                role="caller",
                session_id="sess-cli",
                project_id="proj-cli",
                request_id="req-cli",
                model="claude-sonnet",
                timestamp=now_ts,
                input_tokens=42,
                output_tokens=8,
            )
        ]
    )

    assert main(["today", "--json"], ledger_path=ledger_path) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["totals"]["tokens"]["input"]["value"] == 42

    assert main(["week", "--json"], ledger_path=ledger_path) == 0
    assert json.loads(capsys.readouterr().out)["totals"]["tokens"]["input"]["value"] == 42

    assert main(["session", "sess-cli", "--json"], ledger_path=ledger_path) == 0
    assert json.loads(capsys.readouterr().out)["totals"]["tokens"]["input"]["value"] == 42

    assert main(["project", "proj-cli", "--json"], ledger_path=ledger_path) == 0
    assert json.loads(capsys.readouterr().out)["totals"]["tokens"]["input"]["value"] == 42

    csv_out = tmp_path / "out.csv"
    assert main(["export", "--format", "csv", "--output", str(csv_out)], ledger_path=ledger_path) == 0
    assert "section,key,metric,value,basis" in csv_out.read_text(encoding="utf-8")

    # Reserved savings subcommand
    assert main(["savings"], ledger_path=ledger_path) == 2
    assert "not available" in capsys.readouterr().err

    # Missing ledger
    assert main(["today"], ledger_path=tmp_path / "missing.sqlite3") == 2
    capsys.readouterr()

    # Bad usage does not echo argument values
    assert main(["--bad-secret-flag"], ledger_path=ledger_path) == 2
    err = capsys.readouterr().err
    assert "bad-secret-flag" not in err
