"""SQLite-backed usage ledger for UsageEvent records and cumulative counter deltas."""

from __future__ import annotations

import json
import math
import os
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from frontierease.usage.events import TOKEN_FIELDS, Caller, Role, Source, UsageEvent

ALLOWED_ATTRIBUTES: frozenset[str] = frozenset({"speed", "service_tier", "originator", "effort"})
_MAX_INT64 = 2**63 - 1
_MAX_ATTR_LEN = 256

_SCHEMA_SQL = """
PRAGMA journal_mode=WAL;
PRAGMA user_version=1;
CREATE TABLE IF NOT EXISTS usage_events (
    dedupe_key TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    caller TEXT NOT NULL,
    role TEXT NOT NULL,
    session_id TEXT,
    request_id TEXT,
    model TEXT,
    timestamp TEXT,
    scope TEXT NOT NULL,
    prompt_id TEXT,
    workflow_id TEXT,
    project_id TEXT,
    task_id TEXT,
    reasoning_setting TEXT,
    input_tokens INTEGER,
    cache_read_tokens INTEGER,
    cache_write_tokens INTEGER,
    output_tokens INTEGER,
    reasoning_tokens INTEGER,
    requests INTEGER,
    ttft_ms REAL,
    duration_ms REAL,
    cost_usd REAL,
    cost_kind TEXT NOT NULL,
    attributes TEXT NOT NULL,
    ingested_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_usage_events_ts ON usage_events (timestamp, dedupe_key);
CREATE INDEX IF NOT EXISTS idx_usage_events_session ON usage_events (session_id);
CREATE INDEX IF NOT EXISTS idx_usage_events_project ON usage_events (project_id);
CREATE TABLE IF NOT EXISTS usage_cumulative (
    session_id TEXT NOT NULL,
    source TEXT NOT NULL,
    model TEXT NOT NULL,
    counters_json TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (session_id, source, model)
);
"""

_INSERT_EVENT_SQL = """
INSERT OR IGNORE INTO usage_events (
    dedupe_key, source, caller, role, session_id, request_id, model, timestamp,
    scope, prompt_id, workflow_id, project_id, task_id, reasoning_setting,
    input_tokens, cache_read_tokens, cache_write_tokens, output_tokens, reasoning_tokens,
    requests, ttft_ms, duration_ms, cost_usd, cost_kind, attributes, ingested_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""


def _now_utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def _validate_token(name: str, value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0 or value > _MAX_INT64:
        raise ValueError(f"{name} must be a nonnegative int <= {_MAX_INT64}, got {value!r}")
    return value


def _sanitize_attributes(attributes: dict[str, Any]) -> str:
    cleaned: dict[str, str | int | float | bool] = {}
    for key, val in attributes.items():
        if key not in ALLOWED_ATTRIBUTES:
            continue
        if isinstance(val, bool):
            cleaned[key] = val
        elif isinstance(val, int):
            if len(str(val)) > _MAX_ATTR_LEN:
                raise ValueError(f"attribute {key!r} exceeds {_MAX_ATTR_LEN} chars")
            cleaned[key] = val
        elif isinstance(val, float):
            if not math.isfinite(val) or len(str(val)) > _MAX_ATTR_LEN:
                raise ValueError(f"attribute {key!r} must be finite and <= {_MAX_ATTR_LEN} chars")
            cleaned[key] = val
        elif isinstance(val, str):
            if len(val) > _MAX_ATTR_LEN:
                raise ValueError(f"attribute {key!r} exceeds {_MAX_ATTR_LEN} chars")
            cleaned[key] = val
        else:
            raise ValueError(f"attribute {key!r} has unsupported type {type(val).__name__}")
    return json.dumps(cleaned, separators=(",", ":"), sort_keys=True)


def _infer_caller(source: Source) -> Caller:
    if source in ("claude_otel", "claude_json"):
        return "claude_code"
    if source in ("codex_otel", "codex_json"):
        return "codex"
    return "other"


def _event_to_row(event: UsageEvent, ingested_at: str) -> tuple[Any, ...]:
    tokens = [_validate_token(field_name, getattr(event, field_name)) for field_name in TOKEN_FIELDS]
    if event.requests is not None:
        _validate_token("requests", event.requests)
    attrs_json = _sanitize_attributes(event.attributes)
    return (
        event.dedupe_key(),
        event.source,
        event.caller,
        event.role,
        event.session_id,
        event.request_id,
        event.model,
        event.timestamp,
        event.scope,
        event.prompt_id,
        event.workflow_id,
        event.project_id,
        event.task_id,
        event.reasoning_setting,
        *tokens,
        event.requests,
        event.ttft_ms,
        event.duration_ms,
        event.cost_usd,
        event.cost_kind,
        attrs_json,
        ingested_at,
    )


def _row_to_event(row: sqlite3.Row) -> UsageEvent:
    return UsageEvent(
        source=row["source"],
        caller=row["caller"],
        role=row["role"],
        session_id=row["session_id"],
        request_id=row["request_id"],
        model=row["model"],
        timestamp=row["timestamp"],
        scope=row["scope"],
        prompt_id=row["prompt_id"],
        workflow_id=row["workflow_id"],
        project_id=row["project_id"],
        task_id=row["task_id"],
        reasoning_setting=row["reasoning_setting"],
        input_tokens=row["input_tokens"],
        cache_read_tokens=row["cache_read_tokens"],
        cache_write_tokens=row["cache_write_tokens"],
        output_tokens=row["output_tokens"],
        reasoning_tokens=row["reasoning_tokens"],
        requests=row["requests"],
        ttft_ms=row["ttft_ms"],
        duration_ms=row["duration_ms"],
        cost_usd=row["cost_usd"],
        cost_kind=row["cost_kind"],
        attributes=json.loads(row["attributes"]),
    )


class UsageLedger:
    """Persistent SQLite ledger storing deduplicated UsageEvent records."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(self.path.parent, 0o700)
        with self._connect() as conn:
            conn.executescript(_SCHEMA_SQL)
        os.chmod(self.path, 0o600)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout=5000")
            with conn:
                yield conn
        finally:
            conn.close()

    def add(self, events: Iterable[UsageEvent]) -> tuple[int, int]:
        """Insert events idempotently in one transaction; return (inserted, duplicates)."""
        ingested_at = _now_utc()
        rows = [_event_to_row(event, ingested_at) for event in events]
        if not rows:
            return (0, 0)
        with self._connect() as conn:
            before = conn.total_changes
            conn.executemany(_INSERT_EVENT_SQL, rows)
            inserted = conn.total_changes - before
        return (inserted, len(rows) - inserted)

    def events(
        self,
        since: str | None = None,
        until: str | None = None,
        session_id: str | None = None,
        project_id: str | None = None,
        caller: str | None = None,
        role: str | None = None,
    ) -> list[UsageEvent]:
        """Return matching events ordered by timestamp then dedupe_key."""
        clauses: list[str] = []
        params: list[str] = []
        for col, op, val in (
            ("timestamp", ">=", since),
            ("timestamp", "<=", until),
            ("session_id", "=", session_id),
            ("project_id", "=", project_id),
            ("caller", "=", caller),
            ("role", "=", role),
        ):
            if val is not None:
                clauses.append(f"{col} {op} ?")
                params.append(val)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM usage_events {where} ORDER BY timestamp ASC, dedupe_key ASC"
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [_row_to_event(row) for row in rows]

    def add_cumulative(
        self,
        session_id: str,
        source: Source,
        model: str | None,
        counters: dict[str, int],
        timestamp: str,
        *,
        caller: Caller | None = None,
        role: Role = "caller",
        project_id: str | None = None,
        task_id: str | None = None,
        workflow_id: str | None = None,
    ) -> UsageEvent:
        """Record only the delta against the last cumulative counters for (session_id, source, model)."""
        validated: dict[str, int] = {}
        for key, val in counters.items():
            if key not in TOKEN_FIELDS:
                raise ValueError(f"unknown cumulative counter {key!r}")
            checked = _validate_token(key, val)
            if checked is None:
                raise ValueError(f"cumulative counter {key!r} cannot be None")
            validated[key] = checked

        model_key = model or ""
        now = _now_utc()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT counters_json FROM usage_cumulative WHERE session_id = ? AND source = ? AND model = ?",
                (session_id, source, model_key),
            ).fetchone()
            prev: dict[str, int] = json.loads(row["counters_json"]) if row else {}
            deltas: dict[str, int] = {}
            for key, new_val in validated.items():
                old_val = prev.get(key)
                deltas[key] = new_val if old_val is None or new_val < old_val else new_val - old_val

            merged = {**prev, **validated}
            conn.execute(
                """
                INSERT INTO usage_cumulative (session_id, source, model, counters_json, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(session_id, source, model)
                DO UPDATE SET counters_json = excluded.counters_json, updated_at = excluded.updated_at
                """,
                (session_id, source, model_key, json.dumps(merged, separators=(",", ":"), sort_keys=True), now),
            )
            event = UsageEvent(
                source=source,
                caller=caller if caller is not None else _infer_caller(source),
                role=role,
                session_id=session_id,
                request_id=None,
                model=model,
                timestamp=timestamp,
                scope="turn",
                workflow_id=workflow_id,
                project_id=project_id,
                task_id=task_id,
                input_tokens=deltas.get("input_tokens"),
                cache_read_tokens=deltas.get("cache_read_tokens"),
                cache_write_tokens=deltas.get("cache_write_tokens"),
                output_tokens=deltas.get("output_tokens"),
                reasoning_tokens=deltas.get("reasoning_tokens"),
            )
            conn.execute(_INSERT_EVENT_SQL, _event_to_row(event, now))
        return event
