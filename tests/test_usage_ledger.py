"""Tests for UsageLedger SQLite persistence, deduplication, validation and cumulative deltas."""

from __future__ import annotations

import sqlite3
import stat
from pathlib import Path

import pytest

from frontierease.usage.events import UsageEvent
from frontierease.usage.ledger import ALLOWED_ATTRIBUTES, UsageLedger


def _make_event(**overrides: object) -> UsageEvent:
    base: dict[str, object] = {
        "source": "claude_otel",
        "caller": "claude_code",
        "role": "caller",
        "session_id": "sess-1",
        "request_id": "req-1",
        "model": "claude-sonnet-4-6",
        "timestamp": "2026-05-01T12:00:00Z",
        "input_tokens": 100,
        "output_tokens": 50,
    }
    base.update(overrides)
    return UsageEvent(**base)  # type: ignore[arg-type]


def test_file_modes_and_pragmas(tmp_path: Path) -> None:
    db_path = tmp_path / "nested" / "ledger.db"
    UsageLedger(db_path)

    assert stat.S_IMODE(db_path.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(db_path.stat().st_mode) == 0o600

    conn = sqlite3.connect(db_path)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
    finally:
        conn.close()


def test_dedupe_on_readd_and_idempotent_restart(tmp_path: Path) -> None:
    db_path = tmp_path / "ledger.db"
    ledger = UsageLedger(db_path)
    ev1 = _make_event(request_id="req-1", timestamp="2026-05-01T12:00:00Z")
    ev2 = _make_event(request_id="req-2", timestamp="2026-05-01T12:00:01Z")

    assert ledger.add([ev1, ev2, ev1]) == (2, 1)
    assert ledger.add([ev1, ev2]) == (0, 2)

    reopened = UsageLedger(db_path)
    assert reopened.add([ev1, ev2]) == (0, 2)
    assert len(reopened.events()) == 2


def test_unknown_stays_null_and_filtering_ordering(tmp_path: Path) -> None:
    ledger = UsageLedger(tmp_path / "ledger.db")
    ev_b = _make_event(
        request_id="req-b",
        timestamp="2026-05-01T12:00:05Z",
        project_id="proj-a",
        input_tokens=None,
        cache_read_tokens=None,
        cache_write_tokens=None,
        output_tokens=None,
        reasoning_tokens=None,
        requests=None,
    )
    ev_a = _make_event(
        request_id="req-a",
        timestamp="2026-05-01T12:00:01Z",
        project_id="proj-b",
        caller="codex",
        role="worker",
    )
    ledger.add([ev_b, ev_a])

    all_events = ledger.events()
    assert [e.request_id for e in all_events] == ["req-a", "req-b"]
    loaded_b = all_events[1]
    assert loaded_b.input_tokens is None
    assert loaded_b.cache_read_tokens is None
    assert loaded_b.cache_write_tokens is None
    assert loaded_b.output_tokens is None
    assert loaded_b.reasoning_tokens is None
    assert loaded_b.requests is None

    assert [e.request_id for e in ledger.events(since="2026-05-01T12:00:02Z")] == ["req-b"]
    assert [e.request_id for e in ledger.events(until="2026-05-01T12:00:02Z")] == ["req-a"]
    assert [e.request_id for e in ledger.events(project_id="proj-a")] == ["req-b"]
    assert [e.request_id for e in ledger.events(caller="codex", role="worker")] == ["req-a"]


def test_cumulative_deltas_and_reset_baseline(tmp_path: Path) -> None:
    ledger = UsageLedger(tmp_path / "ledger.db")

    e1 = ledger.add_cumulative(
        "sess-c",
        "codex_otel",
        "gpt-5",
        {"input_tokens": 100, "output_tokens": 40},
        "2026-05-01T10:00:00Z",
    )
    e2 = ledger.add_cumulative(
        "sess-c",
        "codex_otel",
        "gpt-5",
        {"input_tokens": 250, "output_tokens": 90},
        "2026-05-01T10:01:00Z",
    )
    e3 = ledger.add_cumulative(
        "sess-c",
        "codex_otel",
        "gpt-5",
        {"input_tokens": 30, "output_tokens": 10},
        "2026-05-01T10:02:00Z",
    )

    assert (e1.scope, e1.input_tokens, e1.output_tokens, e1.cache_read_tokens) == ("turn", 100, 40, None)
    assert (e2.input_tokens, e2.output_tokens) == (150, 50)
    assert (e3.input_tokens, e3.output_tokens) == (30, 10)

    stored = ledger.events(session_id="sess-c")
    assert [(e.input_tokens, e.output_tokens) for e in stored] == [(100, 40), (150, 50), (30, 10)]
    assert all((e.input_tokens or 0) >= 0 and (e.output_tokens or 0) >= 0 for e in stored)


def test_attribute_allowlist_and_validation_errors(tmp_path: Path) -> None:
    ledger = UsageLedger(tmp_path / "ledger.db")
    ev = _make_event(
        attributes={
            "speed": "fast",
            "effort": "high",
            "prompt": "secret prompt text",
            "api_key": "sk-secret",
        }
    )
    assert ledger.add([ev]) == (1, 0)
    stored = ledger.events()[0]
    assert set(stored.attributes.keys()) <= ALLOWED_ATTRIBUTES
    assert stored.attributes == {"speed": "fast", "effort": "high"}

    for bad_token in (-1, True, 2**63):
        with pytest.raises(ValueError):
            ledger.add([_make_event(request_id="bad-tok", input_tokens=bad_token)])  # type: ignore[arg-type]

    for bad_attr in (["a"], {"nested": 1}, None, "x" * 257, float("nan")):
        with pytest.raises(ValueError):
            ledger.add([_make_event(request_id="bad-attr", attributes={"speed": bad_attr})])

    with pytest.raises(ValueError):
        ledger.add_cumulative("s", "codex_otel", "m", {"input_tokens": -5}, "2026-05-01T00:00:00Z")
