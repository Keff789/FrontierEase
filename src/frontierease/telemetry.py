"""Persist task metadata locally without prompts, responses, or exception messages."""

from __future__ import annotations

import argparse
import csv
import json
import math
import os
import re
import sqlite3
import sys
import tempfile
import uuid
from collections import Counter
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, fields
from datetime import datetime, timezone
from pathlib import Path
from typing import IO, Any, NoReturn, TypedDict, cast

from .cli_diagnostics import CLIObservation
from .diagnostics import TimeoutCapture, TimeoutObservation
from .feedback import (
    COUNT_DIMENSIONS,
    ENUM_VALUES,
    FEEDBACK_DIMENSIONS,
    Feedback,
    FeedbackDimension,
    FeedbackRecord,
    FeedbackScopeReport,
    FeedbackValue,
    Issue,
    IssueRecord,
)

_TERMINAL_STATUSES = frozenset({"completed", "failed", "timed_out", "cancelled"})
_VERIFICATION_STATUSES = frozenset({"passed", "failed", "timed_out", "error", "inconclusive"})
_METADATA_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/@+\-]*")
_ERROR_PATTERN = re.compile(r"[A-Za-z_][A-Za-z0-9_.]*")
_COUNTER_FIELDS = frozenset(
    {
        "input_tokens",
        "output_tokens",
        "reasoning_tokens",
        "cache_read_tokens",
        "cache_write_tokens",
        "total_tokens",
        "frontier_tokens",
        "local_tokens",
        "peak_rss_bytes",
        "retries",
        "fallbacks",
        "human_interventions",
        "safety_violations",
        "permission_violations",
        "files_changed",
        "lines_added",
        "lines_removed",
        "repair_attempts",
    }
)
_TASK_FEEDBACK_TABLE_SQL = """CREATE TABLE task_feedback (
    task_id TEXT NOT NULL REFERENCES tasks(task_id),
    dimension TEXT NOT NULL,
    count_value INTEGER,
    enum_value TEXT,
    recorded_at TEXT NOT NULL,
    PRIMARY KEY(task_id, dimension),
    CHECK (
        (dimension IN ('retries','rework') AND typeof(count_value)='integer'
            AND count_value >= 0 AND enum_value IS NULL)
        OR (count_value IS NULL AND enum_value IS NOT NULL AND (
            (dimension='caller_evaluation' AND enum_value IN (
                'accepted','partially_accepted','rejected','not_evaluated'))
            OR (dimension='verifier_verdict' AND enum_value IN ('passed','failed','inconclusive','not_run'))
            OR (dimension='failure_category' AND enum_value IN (
                'none','timeout','cancelled','permission_denied','backend_unavailable',
                'api_incompatibility','invalid_response','execution_failure','incorrect_result','unknown'))
            OR (dimension='api_compatibility' AND enum_value IN ('compatible','incompatible','not_checked'))
            OR (dimension='improvement_area' AND enum_value IN (
                'reasoning','instruction_following','tool_use','implementation','verification',
                'api_compatibility','reliability','performance','resource_efficiency',
                'permissions','configuration'))
            OR (dimension='requirement_completeness' AND enum_value IN (
                'complete','partial','incomplete','not_checked'))
            OR (dimension='independent_tests' AND enum_value IN (
                'passed','failed','not_run','inconclusive'))
            OR (dimension='corrective_actor' AND enum_value IN (
                'none','original_worker','other_worker','primary_agent','human'))
            OR (dimension='final_quality' AND enum_value IN (
                'accepted','partially_accepted','rejected','not_evaluated'))
        ))
    )
)"""


def default_database_path() -> Path:
    """Use XDG state storage, falling back to the user's local state directory."""
    state_home = os.environ.get("XDG_STATE_HOME")
    base = Path(state_home).expanduser() if state_home else Path.home() / ".local" / "state"
    if not base.is_absolute():
        base = Path.home() / ".local" / "state"
    legacy = base / "infersplice" / "telemetry.sqlite3"
    return legacy if legacy.exists() else base / "frontierease" / "telemetry.sqlite3"


def _validate_metadata(value: str | None, name: str, *, optional: bool = True) -> str | None:
    if value is None and optional:
        return None
    pattern = _ERROR_PATTERN if name == "error_class" else _METADATA_PATTERN
    if not isinstance(value, str) or not 1 <= len(value) <= 256 or not pattern.fullmatch(value):
        raise ValueError(f"{name} must be a bounded metadata identifier")
    return value


def _validate_owner_id(owner_id: str | None) -> None:
    if owner_id is not None and (not isinstance(owner_id, str) or re.fullmatch(r"[0-9a-f]{64}", owner_id) is None):
        raise ValueError("Invalid task owner")


class TaskMetricsValues(TypedDict, total=False):
    """Optional measurements accepted at the adapter-to-telemetry boundary."""

    end_to_end_ms: float
    mcp_overhead_ms: float
    queue_ms: float
    cli_start_ms: float
    inference_ms: float
    backend_roundtrip_ms: float
    input_tokens: int
    output_tokens: int
    reasoning_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int
    total_tokens: int
    frontier_tokens: int
    local_tokens: int
    cost_usd: float
    cpu_seconds: float
    peak_rss_bytes: int
    energy_joules: float
    retries: int
    fallbacks: int
    human_interventions: int
    safety_violations: int
    permission_violations: int
    files_changed: int
    lines_added: int
    lines_removed: int
    verification_status: str
    verification_command: str
    verification_ms: float
    repair_attempts: int


@dataclass(frozen=True)
class TaskMetrics:
    """Backend-provided measurements; unknown values stay None, including counts."""

    end_to_end_ms: float | None = None
    mcp_overhead_ms: float | None = None
    queue_ms: float | None = None
    cli_start_ms: float | None = None
    inference_ms: float | None = None
    backend_roundtrip_ms: float | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    reasoning_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_write_tokens: int | None = None
    total_tokens: int | None = None
    frontier_tokens: int | None = None
    local_tokens: int | None = None
    cost_usd: float | None = None
    cpu_seconds: float | None = None
    peak_rss_bytes: int | None = None
    energy_joules: float | None = None
    retries: int | None = None
    fallbacks: int | None = None
    human_interventions: int | None = None
    safety_violations: int | None = None
    permission_violations: int | None = None
    files_changed: int | None = None
    lines_added: int | None = None
    lines_removed: int | None = None
    verification_status: str | None = None
    verification_command: str | None = None
    verification_ms: float | None = None
    repair_attempts: int | None = None

    def __post_init__(self) -> None:
        for field in fields(self):
            value = getattr(self, field.name)
            if value is None:
                continue
            if field.name == "verification_status":
                if not isinstance(value, str) or value not in _VERIFICATION_STATUSES:
                    raise ValueError("verification_status must be passed, failed, timed_out, error, inconclusive, or None")
                continue
            if field.name == "verification_command":
                if not isinstance(value, str) or not 1 <= len(value) <= 256 or not _METADATA_PATTERN.fullmatch(value):
                    raise ValueError("verification_command must be a bounded metadata identifier or None")
                continue
            if field.name in _COUNTER_FIELDS:
                valid = type(value) is int and 0 <= value <= 2**63 - 1
            else:
                valid = type(value) in (int, float) and 0 <= value <= 1e308 and math.isfinite(value)
            if not valid:
                raise ValueError(f"{field.name} must be a nonnegative finite measurement or None")

    @property
    def output_tokens_per_second(self) -> float | None:
        """Derive effective output rate without changing the saved telemetry format."""
        if self.output_tokens is None or self.backend_roundtrip_ms is None or self.backend_roundtrip_ms <= 0:
            return None
        rate = self.output_tokens * 1000 / self.backend_roundtrip_ms
        return rate if math.isfinite(rate) and rate <= 1e308 else None


@dataclass(frozen=True)
class TaskRecord:
    """A task span with a stable root and explicit parent relationship."""

    task_id: str
    root_task_id: str
    parent_task_id: str | None
    delegation_depth: int
    backend: str
    model: str | None
    model_version: str | None
    agent_version: str | None
    started_at: str
    ended_at: str | None
    duration_ms: float | None
    status: str
    error_class: str | None
    usage_scope: str
    metrics: TaskMetrics

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-compatible record with nested metrics and explicit nulls."""
        record = asdict(self)
        record["metrics"]["output_tokens_per_second"] = self.metrics.output_tokens_per_second
        return record


class TelemetryStore:
    """Keep a small SQLite journal; every operation owns and closes its connection."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = Path(path) if path is not None else default_database_path()
        self.path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        self.path.touch(mode=0o600, exist_ok=True)
        with self._connection() as connection:
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, 1, 2, 3, 4, 5, 6):
                raise ValueError("Unsupported telemetry database schema")
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("BEGIN IMMEDIATE")
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, 1, 2, 3, 4, 5, 6):
                raise ValueError("Unsupported telemetry database schema")
            connection.execute("""CREATE TABLE IF NOT EXISTS tasks (
                    task_id TEXT PRIMARY KEY,
                    root_task_id TEXT NOT NULL REFERENCES tasks(task_id),
                    parent_task_id TEXT REFERENCES tasks(task_id),
                    delegation_depth INTEGER NOT NULL,
                    backend TEXT NOT NULL,
                    model TEXT,
                    model_version TEXT,
                    agent_version TEXT,
                    started_at TEXT NOT NULL,
                    ended_at TEXT,
                    duration_ms REAL,
                    status TEXT NOT NULL CHECK(status IN ('running','completed','failed','timed_out','cancelled')),
                    error_class TEXT,
                    usage_scope TEXT NOT NULL CHECK(usage_scope IN ('direct','aggregate')),
                    metrics_json TEXT NOT NULL
                )""")
            connection.execute("CREATE INDEX IF NOT EXISTS tasks_root ON tasks(root_task_id)")
            if version < 3:
                if version == 2:
                    connection.execute("ALTER TABLE task_feedback RENAME TO task_feedback_v2")
                connection.execute(_TASK_FEEDBACK_TABLE_SQL)
                if version == 2:
                    connection.execute(
                        "INSERT INTO task_feedback (task_id,dimension,count_value,enum_value,recorded_at) "
                        "SELECT task_id,dimension,count_value,enum_value,recorded_at FROM task_feedback_v2"
                    )
                    connection.execute("DROP TABLE task_feedback_v2")
                connection.execute("PRAGMA user_version=3")
            if version < 4:
                connection.execute("""CREATE TABLE task_diagnostics (
                    task_id TEXT PRIMARY KEY REFERENCES tasks(task_id),
                    timeout_events TEXT NOT NULL,
                    omitted INTEGER NOT NULL CHECK(omitted >= 0)
                )""")
                connection.execute("PRAGMA user_version=4")
            if version < 5:
                connection.execute("""CREATE TABLE task_execution_diagnostics (
                    task_id TEXT PRIMARY KEY REFERENCES tasks(task_id),
                    cli_events TEXT NOT NULL,
                    cli_omitted INTEGER NOT NULL CHECK(cli_omitted >= 0),
                    http_summary_json TEXT NOT NULL
                )""")
                connection.execute("""CREATE TABLE task_issues (
                    task_id TEXT NOT NULL REFERENCES tasks(task_id),
                    category TEXT NOT NULL CHECK(category IN (
                        'timeout','transport_failure','api_incompatibility','invalid_response','tool_failure',
                        'execution_failure','incorrect_result','configuration','permissions','resource_limit','unknown')),
                    basis TEXT NOT NULL CHECK(basis IN ('observed_symptom','hypothesis')),
                    state TEXT NOT NULL CHECK(state IN ('unresolved','recovered')),
                    component TEXT NOT NULL CHECK(component IN (
                        'model','api','adapter','agent_harness','orchestration','verification','infrastructure','unknown')),
                    recorded_at TEXT NOT NULL,
                    PRIMARY KEY(task_id,category,basis,component)
                )""")
                connection.execute("PRAGMA user_version=5")
            if 3 <= version < 6:
                connection.execute("ALTER TABLE task_feedback RENAME TO task_feedback_v5")
                connection.execute(_TASK_FEEDBACK_TABLE_SQL)
                connection.execute(
                    "INSERT INTO task_feedback (task_id,dimension,count_value,enum_value,recorded_at) "
                    "SELECT task_id,dimension,count_value,enum_value,recorded_at FROM task_feedback_v5"
                )
                connection.execute("DROP TABLE task_feedback_v5")
            if version < 6:
                connection.execute("PRAGMA user_version=6")
            # Additive ownership metadata keeps historical schema-5 readers compatible.
            # Missing mappings remain operator-owned and cannot be claimed by an MCP service.
            connection.execute("""CREATE TABLE IF NOT EXISTS task_owners (
                    task_id TEXT PRIMARY KEY REFERENCES tasks(task_id) ON DELETE CASCADE,
                    owner_id TEXT NOT NULL CHECK(length(owner_id)=64 AND owner_id NOT GLOB '*[^0-9a-f]*')
                )""")
            connection.execute("""CREATE TABLE IF NOT EXISTS task_agents (
                    task_id TEXT PRIMARY KEY REFERENCES tasks(task_id) ON DELETE CASCADE,
                    agent_id TEXT NOT NULL
                )""")

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(str(self.path), timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    @staticmethod
    def _record(row: sqlite3.Row) -> TaskRecord:
        values = dict(row)
        values["metrics"] = TaskMetrics(**json.loads(values.pop("metrics_json")))
        return TaskRecord(**values)

    def start_task(
        self,
        *,
        backend: str,
        model: str | None = None,
        model_version: str | None = None,
        agent_version: str | None = None,
        parent_task_id: str | None = None,
        usage_scope: str = "direct",
        owner_id: str | None = None,
        agent_id: str | None = None,
    ) -> TaskRecord:
        """Start a task and optionally bind it to a trusted caller in the same transaction."""
        _validate_owner_id(owner_id)
        _validate_metadata(backend, "backend", optional=False)
        _validate_metadata(agent_id, "agent_id")
        for name, value in (("model", model), ("model_version", model_version), ("agent_version", agent_version)):
            _validate_metadata(value, name)
        if usage_scope not in {"direct", "aggregate"}:
            raise ValueError("usage_scope must be direct or aggregate")
        task_id = uuid.uuid4().hex
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            root_task_id, depth = task_id, 0
            if parent_task_id is not None:
                parent = connection.execute("SELECT * FROM tasks WHERE task_id=?", (parent_task_id,)).fetchone()
                if parent is None:
                    raise KeyError("Parent task does not exist")
                if parent["status"] != "running":
                    raise ValueError("Parent task must be running")
                root_task_id, depth = parent["root_task_id"], parent["delegation_depth"] + 1
            record = TaskRecord(
                task_id=task_id,
                root_task_id=root_task_id,
                parent_task_id=parent_task_id,
                delegation_depth=depth,
                backend=backend,
                model=model,
                model_version=model_version,
                agent_version=agent_version,
                started_at=datetime.now(timezone.utc).isoformat(),
                ended_at=None,
                duration_ms=None,
                status="running",
                error_class=None,
                usage_scope=usage_scope,
                metrics=TaskMetrics(),
            )
            values = asdict(record)
            values["metrics_json"] = json.dumps(values.pop("metrics"), allow_nan=False)
            columns = ",".join(values)
            placeholders = ",".join("?" for _ in values)
            # Columns come from TaskRecord fields; every value uses a SQL parameter.
            query = f"INSERT INTO tasks ({columns}) VALUES ({placeholders})"  # nosec B608
            connection.execute(query, tuple(values.values()))
            if owner_id is not None:
                connection.execute("INSERT INTO task_owners(task_id,owner_id) VALUES (?,?)", (task_id, owner_id))
            if agent_id is not None:
                connection.execute("INSERT INTO task_agents(task_id,agent_id) VALUES (?,?)", (task_id, agent_id))
            return record

    def finish_task(
        self,
        task_id: str,
        *,
        status: str,
        error_class: str | None = None,
        metrics: TaskMetrics | None = None,
        agent_version: str | None = None,
        diagnostics: TimeoutCapture | None = None,
    ) -> TaskRecord:
        """Finalize a task once, persisting measured values without deriving token totals."""
        if status not in _TERMINAL_STATUSES:
            raise ValueError("status must be completed, failed, timed_out, or cancelled")
        _validate_metadata(error_class, "error_class")
        _validate_metadata(agent_version, "agent_version")
        if metrics is not None and not isinstance(metrics, TaskMetrics):
            raise TypeError("metrics must be TaskMetrics or None")
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            if row is None:
                raise KeyError("Task does not exist")
            if row["status"] != "running":
                raise ValueError("Task has already finished")
            ended_at = datetime.now(timezone.utc)
            duration_ms = max(0.0, (ended_at - datetime.fromisoformat(row["started_at"])).total_seconds() * 1000)
            connection.execute(
                "UPDATE tasks SET status=?,error_class=?,ended_at=?,duration_ms=?,metrics_json=?,"
                "agent_version=COALESCE(?,agent_version) WHERE task_id=?",
                (
                    status,
                    error_class,
                    ended_at.isoformat(),
                    duration_ms,
                    json.dumps(asdict(metrics or TaskMetrics()), allow_nan=False),
                    agent_version,
                    task_id,
                ),
            )
            if diagnostics is not None:
                if type(diagnostics.omitted) is not int or diagnostics.omitted < 0 or len(diagnostics.events) > 128:
                    raise ValueError("Invalid diagnostics capture")
                events = [asdict(TimeoutObservation(**asdict(event))) for event in diagnostics.events]
                connection.execute(
                    "INSERT INTO task_diagnostics (task_id,timeout_events,omitted) VALUES (?,?,?)",
                    (task_id, json.dumps(events, allow_nan=False), diagnostics.omitted),
                )
                if (
                    type(diagnostics.cli_omitted) is not int
                    or diagnostics.cli_omitted < 0
                    or len(diagnostics.cli_events) > 128
                ):
                    raise ValueError("Invalid CLI diagnostics capture")
                cli_events = [asdict(CLIObservation(**asdict(event))) for event in diagnostics.cli_events]
                http_summary = {
                    "attempts": diagnostics.http_attempts,
                    "headers": diagnostics.http_headers,
                    "completed": diagnostics.http_completed,
                }
                if any(type(value) is not int or not 0 <= value <= 2**63 - 1 for value in http_summary.values()):
                    raise ValueError("Invalid HTTP diagnostics capture")
                if not http_summary["completed"] <= http_summary["headers"] <= http_summary["attempts"]:
                    raise ValueError("Invalid HTTP milestone order")
                connection.execute(
                    "INSERT INTO task_execution_diagnostics (task_id,cli_events,cli_omitted,http_summary_json) "
                    "VALUES (?,?,?,?)",
                    (
                        task_id,
                        json.dumps(cli_events, allow_nan=False),
                        diagnostics.cli_omitted,
                        json.dumps(http_summary if http_summary["attempts"] else None, allow_nan=False),
                    ),
                )
            return self._record(connection.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone())

    def get_task(self, task_id: str) -> TaskRecord:
        with self._connection() as connection:
            row = connection.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            if row is None:
                raise KeyError("Task does not exist")
            return self._record(row)

    def list_tasks(self, *, root_task_id: str | None = None) -> list[TaskRecord]:
        with self._connection() as connection:
            if root_task_id is None:
                rows = connection.execute("SELECT * FROM tasks ORDER BY started_at,task_id").fetchall()
            else:
                rows = connection.execute(
                    "SELECT * FROM tasks WHERE root_task_id=? ORDER BY started_at,task_id", (root_task_id,)
                ).fetchall()
            return [self._record(row) for row in rows]

    def timeout_report(self, *, task_id: str | None = None) -> dict[str, Any]:
        """Distinguish observed deadline events, instrumented quiet tasks and missing historical data."""
        if task_id is not None and not re.fullmatch(r"[a-f0-9]{32}", task_id):
            raise ValueError("Invalid task identity")
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT t.status,d.timeout_events,d.omitted FROM tasks t LEFT JOIN task_diagnostics d "
                "ON t.task_id=d.task_id WHERE (? IS NULL OR t.task_id=?)",
                (task_id, task_id),
            )
            signatures: Counter[tuple[str, str, float]] = Counter()
            statuses: Counter[str] = Counter()
            covered = affected = omitted = 0
            details: list[dict[str, Any]] = []
            for row in rows:
                statuses[row["status"]] += 1
                if row["timeout_events"] is None:
                    continue
                covered += 1
                omitted += row["omitted"]
                events = [TimeoutObservation(**event) for event in json.loads(row["timeout_events"])]
                if events:
                    affected += 1
                for event in events:
                    signatures[(event.source, event.phase, event.limit_seconds)] += 1
                    if task_id is not None:
                        details.append(asdict(event))
        total = sum(statuses.values())
        if task_id is not None and total == 0:
            raise KeyError("Unknown task")
        report: dict[str, Any] = {
            "tasks": total,
            "statuses": dict(statuses),
            "instrumented_tasks": covered,
            "tasks_with_timeout_events": affected,
            "tasks_without_diagnostics": total - covered,
            "omitted_events": omitted,
            "signatures": [
                {"source": source, "phase": phase, "limit_seconds": limit, "events": count}
                for (source, phase, limit), count in sorted(signatures.items())
            ],
        }
        if task_id is not None:
            report["observed_timeouts"] = details if covered else None
        return report

    @staticmethod
    def _http_summary(raw: str | None) -> dict[str, int] | None:
        counts = json.loads(raw) if raw is not None else None
        if counts is None:
            return None
        if (
            not isinstance(counts, dict)
            or set(counts) != {"attempts", "headers", "completed"}
            or any(type(value) is not int or not 0 <= value <= 2**63 - 1 for value in counts.values())
            or not counts["completed"] <= counts["headers"] <= counts["attempts"]
        ):
            raise ValueError("Invalid HTTP diagnostics")
        return cast(dict[str, int], counts)

    def diagnostics_report(self, *, task_id: str | None = None) -> dict[str, Any]:
        """Keep process-observed symptoms separate from reported issues and hypotheses."""
        if task_id is not None and re.fullmatch(r"[a-f0-9]{32}", task_id) is None:
            raise ValueError("Invalid task identity")
        with self._connection() as connection:
            connection.execute("BEGIN")
            rows = connection.execute(
                "SELECT t.task_id,t.status,t.error_class,t.usage_scope,d.cli_events,d.cli_omitted,d.http_summary_json "
                "FROM tasks t LEFT JOIN task_execution_diagnostics d ON d.task_id=t.task_id "
                "WHERE (? IS NULL OR t.task_id=?)",
                (task_id, task_id),
            ).fetchall()
            issue_rows = connection.execute(
                "SELECT category,basis,state,component,COUNT(*) AS tasks FROM task_issues "
                "WHERE (? IS NULL OR task_id=?) GROUP BY category,basis,state,component",
                (task_id, task_id),
            ).fetchall()
            feedback_rows = connection.execute(
                "SELECT t.usage_scope,f.dimension,f.enum_value,f.count_value FROM task_feedback f "
                "JOIN tasks t ON t.task_id=f.task_id WHERE (? IS NULL OR t.task_id=?)",
                (task_id, task_id),
            ).fetchall()
        if task_id is not None and not rows:
            raise KeyError("Unknown task")
        statuses: Counter[str] = Counter()
        failures: Counter[str] = Counter()
        scopes: Counter[str] = Counter()
        signatures: Counter[tuple[str, str, str, str]] = Counter()
        covered = omitted = observations = affected = recovered = http_covered = 0
        http_counts = {"attempts": 0, "headers": 0, "completed": 0}
        cli_details = []
        feedback_enums: Counter[tuple[str, str, str]] = Counter()
        feedback_counts: dict[tuple[str, str], list[int]] = {}
        for feedback in feedback_rows:
            if feedback["count_value"] is None:
                feedback_enums[(feedback["usage_scope"], feedback["dimension"], feedback["enum_value"])] += 1
            else:
                feedback_counts.setdefault((feedback["usage_scope"], feedback["dimension"]), []).append(
                    feedback["count_value"]
                )
        for row in rows:
            statuses[row["status"]] += 1
            scopes[row["usage_scope"]] += 1
            if row["error_class"] is not None:
                failures[row["error_class"]] += 1
            if row["cli_events"] is None:
                continue
            covered += 1
            omitted += row["cli_omitted"]
            events = [CLIObservation(**event) for event in json.loads(row["cli_events"])]
            observations += len(events)
            has_symptoms = any(
                event.stop_reason != "completed"
                or any(status == "recovered" for _, status, _ in event.recent_tools or ())
                for event in events
            )
            affected += has_symptoms
            recovered += has_symptoms and row["status"] == "completed"
            for event in events:
                signatures[(event.backend, event.stage, event.stop_reason, event.agent_state)] += 1
                if task_id is not None:
                    cli_details.append(asdict(event))
            stored_http = self._http_summary(row["http_summary_json"])
            if stored_http is not None:
                http_covered += 1
                for key, value in stored_http.items():
                    http_counts[key] += value
        report: dict[str, Any] = {
            "tasks": len(rows),
            "statuses": dict(statuses),
            "task_scopes": dict(scopes),
            "failure_classes": dict(failures),
            "instrumented_tasks": covered,
            "tasks_without_diagnostics": len(rows) - covered,
            "cli_observations": observations,
            "omitted_cli_observations": omitted,
            "tasks_with_cli_symptoms": affected,
            "completed_tasks_with_cli_symptoms": recovered,
            "observed_cli_signatures": [
                {"backend": backend, "stage": stage, "stop_reason": reason, "agent_state": state, "observations": count}
                for (backend, stage, reason, state), count in sorted(signatures.items())
            ],
            "reported_issues": [dict(row) for row in issue_rows],
            "feedback": {
                "enum_values": [
                    {"scope": scope, "dimension": dimension, "value": value, "tasks": count}
                    for (scope, dimension, value), count in sorted(feedback_enums.items())
                ],
                "counts": [
                    {"scope": scope, "dimension": dimension, "total": sum(values), "observed_tasks": len(values)}
                    for (scope, dimension), values in sorted(feedback_counts.items())
                ],
            },
            "inference_http": {
                **http_counts,
                "tasks_with_observed_http": http_covered,
                "tasks_without_observed_http": len(rows) - http_covered,
                "scope": "infersplice_transport_only",
            },
        }
        if task_id is not None:
            report["observed_cli"] = cli_details if covered else None
            report["inference_http"] = http_counts if http_covered else None
        return report

    def measurement_records(self, *, root_task_id: str | None = None) -> list[dict[str, Any]]:
        from .measurements import inference_http_measurements, task_measurements

        records: list[dict[str, Any]] = []
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT t.*, d.http_summary_json FROM tasks t LEFT JOIN task_execution_diagnostics d "
                "ON t.task_id=d.task_id WHERE (? IS NULL OR t.root_task_id=?) ORDER BY t.started_at,t.task_id",
                (root_task_id, root_task_id),
            )
            for row in rows:
                values = dict(row)
                counts = self._http_summary(values.pop("http_summary_json"))
                values["metrics"] = TaskMetrics(**json.loads(values.pop("metrics_json")))
                task = TaskRecord(**values)
                samples = task_measurements(task)
                samples += inference_http_measurements(
                    counts, observed_at=task.ended_at or task.started_at, task_id=task.task_id
                )
                records.extend(sample.to_dict() for sample in samples)
        return records

    def export_measurements(self, path: Path, *, format: str = "jsonl", root_task_id: str | None = None) -> int:
        if format not in ("jsonl", "csv"):
            raise ValueError("Invalid measurement export format")
        records = self.measurement_records(root_task_id=root_task_id)
        with self._export_file(path) as output:
            if format == "jsonl":
                for record in records:
                    output.write(json.dumps(record, allow_nan=False) + "\n")
            elif records:
                writer = csv.DictWriter(output, fieldnames=list(records[0]))
                writer.writeheader()
                for record in records:
                    writer.writerow(
                        {
                            key: json.dumps(value, allow_nan=False) if isinstance(value, (dict, list)) else value
                            for key, value in record.items()
                        }
                    )
        return len(records)

    def attach_issue(self, task_id: str, issue: Issue, *, owner_id: str | None = None) -> IssueRecord:
        """Attach an issue, checking a supplied trusted owner before inspecting existing metadata."""
        _validate_owner_id(owner_id)
        if not isinstance(task_id, str) or re.fullmatch(r"[a-f0-9]{32}", task_id) is None:
            raise ValueError("Invalid task identity")
        if not isinstance(issue, Issue):
            raise TypeError("issue must be Issue")
        issue = Issue(**asdict(issue))
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            task = connection.execute(
                "SELECT t.root_task_id,t.status FROM tasks t LEFT JOIN task_owners o ON o.task_id=t.task_id "
                "WHERE t.task_id=? AND (? IS NULL OR o.owner_id=?)",
                (task_id, owner_id, owner_id),
            ).fetchone()
            if task is None:
                raise KeyError("Unknown task")
            if task["status"] not in _TERMINAL_STATUSES:
                raise ValueError("Issue requires a finished task")
            existing = connection.execute(
                "SELECT state,recorded_at FROM task_issues WHERE task_id=? AND category=? AND basis=? AND component=?",
                (task_id, issue.category, issue.basis, issue.component),
            ).fetchone()
            if existing is not None:
                if existing["state"] != issue.state:
                    raise ValueError("Issue already recorded")
                recorded_at = existing["recorded_at"]
            else:
                recorded_at = datetime.now(timezone.utc).isoformat()
                connection.execute(
                    "INSERT INTO task_issues(task_id,category,basis,state,component,recorded_at) VALUES (?,?,?,?,?,?)",
                    (task_id, issue.category, issue.basis, issue.state, issue.component, recorded_at),
                )
            return IssueRecord(
                task_id, task["root_task_id"], issue.category, issue.basis, issue.state, issue.component, recorded_at
            )

    @staticmethod
    def _feedback_record(row: sqlite3.Row) -> FeedbackRecord:
        value = row["count_value"] if row["count_value"] is not None else row["enum_value"]
        feedback = Feedback(row["dimension"], value)
        return FeedbackRecord(
            row["task_id"], row["root_task_id"], feedback.dimension, feedback.value, row["recorded_at"]
        )

    def attach_feedback(self, task_id: str, feedback: Feedback, *, owner_id: str | None = None) -> FeedbackRecord:
        """Attach one observation; a supplied trusted owner must own the task."""
        return self.attach_feedback_batch(task_id, (feedback,), owner_id=owner_id)[0]

    def attach_feedback_batch(
        self, task_id: str, observations: Sequence[Feedback], *, owner_id: str | None = None
    ) -> list[FeedbackRecord]:
        """Attach one or more observations atomically; a supplied trusted owner must own the task."""
        _validate_owner_id(owner_id)
        if not isinstance(task_id, str) or re.fullmatch(r"[0-9a-f]{32}", task_id) is None:
            raise ValueError("Invalid task identity")
        if not observations:
            raise ValueError("At least one feedback observation is required")
        validated: list[Feedback] = []
        for feedback in observations:
            if not isinstance(feedback, Feedback):
                raise TypeError("feedback must be Feedback")
            # Revalidate at the persistence boundary, even if a caller bypassed the frozen dataclass.
            validated.append(Feedback(feedback.dimension, feedback.value))
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            task = connection.execute(
                "SELECT t.root_task_id,t.status FROM tasks t LEFT JOIN task_owners o ON o.task_id=t.task_id "
                "WHERE t.task_id=? AND (? IS NULL OR o.owner_id=?)",
                (task_id, owner_id, owner_id),
            ).fetchone()
            if task is None:
                raise KeyError("Task does not exist")
            if task["status"] not in _TERMINAL_STATUSES:
                raise ValueError("Feedback requires a finished task")
            records: list[FeedbackRecord] = []
            for feedback in validated:
                existing = connection.execute(
                    "SELECT f.*, t.root_task_id FROM task_feedback f JOIN tasks t ON t.task_id=f.task_id "
                    "WHERE f.task_id=? AND f.dimension=?",
                    (task_id, feedback.dimension),
                ).fetchone()
                if existing is not None:
                    record = self._feedback_record(existing)
                    if record.value != feedback.value:
                        raise ValueError("Feedback already recorded for this task and dimension")
                    records.append(record)
                else:
                    recorded_at = datetime.now(timezone.utc).isoformat()
                    connection.execute(
                        "INSERT INTO task_feedback (task_id,dimension,count_value,enum_value,recorded_at) "
                        "VALUES (?,?,?,?,?)",
                        (
                            task_id,
                            feedback.dimension,
                            feedback.value if type(feedback.value) is int else None,
                            feedback.value if type(feedback.value) is str else None,
                            recorded_at,
                        ),
                    )
                    records.append(
                        FeedbackRecord(task_id, task["root_task_id"], feedback.dimension, feedback.value, recorded_at)
                    )
            return records

    def _read_feedback(self, connection: sqlite3.Connection, root_task_id: str | None) -> list[FeedbackRecord]:
        rows = connection.execute(
            "SELECT f.*, t.root_task_id FROM task_feedback f JOIN tasks t ON t.task_id=f.task_id "
            "WHERE (? IS NULL OR t.root_task_id=?) ORDER BY f.task_id,f.dimension",
            (root_task_id, root_task_id),
        ).fetchall()
        return [self._feedback_record(row) for row in rows]

    def list_feedback(self, *, root_task_id: str | None = None) -> list[FeedbackRecord]:
        with self._connection() as connection:
            return self._read_feedback(connection, root_task_id)

    def feedback_report(self, *, root_task_id: str | None = None) -> dict[str, FeedbackScopeReport]:
        """Summarize attempts and observations without copying identifying backend metadata."""
        with self._connection() as connection:
            connection.execute("BEGIN")
            tasks = [
                self._record(row)
                for row in connection.execute(
                    "SELECT * FROM tasks WHERE (? IS NULL OR root_task_id=?)", (root_task_id, root_task_id)
                ).fetchall()
            ]
            feedback = self._read_feedback(connection, root_task_id)
        observations = {(record.task_id, record.dimension): record.value for record in feedback}
        report: dict[str, FeedbackScopeReport] = {}
        for scope in ("direct", "aggregate"):
            selected = [task for task in tasks if task.usage_scope == scope]
            task_ids = {task.task_id for task in selected}
            summary: FeedbackScopeReport = {
                "tasks": len(selected),
                "statuses": dict(Counter(task.status for task in selected)),
                "enums": {
                    dimension: dict(
                        Counter(
                            str(record.value)
                            for record in feedback
                            if record.task_id in task_ids and record.dimension == dimension
                        )
                    )
                    for dimension in ENUM_VALUES
                },
                "counters": {},
            }
            for dimension in COUNT_DIMENSIONS:
                values = []
                for task in selected:
                    value = observations.get((task.task_id, dimension))
                    # Explicit feedback replaces the same measurement; it is never added twice.
                    if value is None and dimension == "retries":
                        value = task.metrics.retries
                    if type(value) is int:
                        values.append(value)
                summary["counters"][dimension] = {
                    "total": sum(values) if values else None,
                    "observed_tasks": len(values),
                }
            report[scope] = summary
        return report

    @contextmanager
    def _export_file(self, path: Path) -> Iterator[IO[str]]:
        path = Path(path)
        protected = {
            self.path.resolve(),
            Path(str(self.path) + "-wal").resolve(),
            Path(str(self.path) + "-shm").resolve(),
        }
        if path.resolve() in protected:
            raise ValueError("Export must not overwrite the telemetry database")
        path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        temporary_path = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", newline="", dir=path.parent, prefix=".telemetry-", delete=False
            ) as output:
                temporary_path = Path(output.name)
                yield output.file
            os.replace(temporary_path, path)
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)

    def export_jsonl(self, path: Path, *, root_task_id: str | None = None) -> int:
        """Export a consistent snapshot; JSON null represents unavailable metrics."""
        records = self.list_tasks(root_task_id=root_task_id)
        with self._export_file(path) as output:
            for record in records:
                output.write(json.dumps(record.to_dict(), allow_nan=False) + "\n")
        return len(records)

    def export_csv(self, path: Path, *, root_task_id: str | None = None) -> int:
        """Export flat rows; empty CSV fields represent unavailable measurements."""
        records = self.list_tasks(root_task_id=root_task_id)
        columns = [field.name for field in fields(TaskRecord) if field.name != "metrics"]
        columns.extend(field.name for field in fields(TaskMetrics))
        columns.append("output_tokens_per_second")
        with self._export_file(path) as output:
            writer = csv.DictWriter(output, fieldnames=columns)
            writer.writeheader()
            for record in records:
                row = record.to_dict()
                row.update(row.pop("metrics"))
                writer.writerow(row)
        return len(records)

    def export_feedback_jsonl(self, path: Path, *, root_task_id: str | None = None) -> int:
        records = self.list_feedback(root_task_id=root_task_id)
        with self._export_file(path) as output:
            for record in records:
                output.write(json.dumps(record.to_dict(), allow_nan=False) + "\n")
        return len(records)

    def export_feedback_csv(self, path: Path, *, root_task_id: str | None = None) -> int:
        records = self.list_feedback(root_task_id=root_task_id)
        with self._export_file(path) as output:
            writer = csv.DictWriter(output, fieldnames=[field.name for field in fields(FeedbackRecord)])
            writer.writeheader()
            for record in records:
                writer.writerow(record.to_dict())
        return len(records)

    def export_feedback_report(self, path: Path, *, root_task_id: str | None = None) -> None:
        report = self.feedback_report(root_task_id=root_task_id)
        with self._export_file(path) as output:
            output.write(json.dumps(report, allow_nan=False, sort_keys=True) + "\n")


class _TelemetryArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        # argparse's default diagnostics repeat rejected argument values.
        self.print_usage(sys.stderr)
        self.exit(2, "Invalid telemetry arguments; use --help.\n")


def main(argv: list[str] | None = None) -> int:
    parser = _TelemetryArgumentParser(description="Inspect local FrontierEase task metadata and feedback")
    commands = parser.add_subparsers(dest="command", required=True)
    export = commands.add_parser("export", help="export a SQLite task journal")
    export.add_argument("--format", choices=("jsonl", "csv"), required=True)
    export.add_argument("--output", type=Path, required=True)
    diagnostics = commands.add_parser("diagnostics", help="summarize observed timeout phases and coverage")
    diagnostics.add_argument("--task-id", default=None, help="inspect relative event times for one task")
    measurements = commands.add_parser("measurements", help="export sourced metrics and explicit unknowns")
    measurements.add_argument("--format", choices=("jsonl", "csv"), default="jsonl")
    measurements.add_argument("--output", type=Path, default=None)
    measurements.add_argument("--root-task-id", default=None)
    feedback = commands.add_parser("feedback", help="attach, export or summarize allowlisted task observations")
    feedback_commands = feedback.add_subparsers(dest="feedback_command", required=True)
    attach = feedback_commands.add_parser("attach", help="attach an immutable observation to a finished task")
    attach.add_argument("--task-id", required=True)
    attach.add_argument("--dimension", required=True, help="one of: " + ", ".join(FEEDBACK_DIMENSIONS))
    value = attach.add_mutually_exclusive_group(required=True)
    value.add_argument("--count", help="nonnegative integer total for retries or rework")
    value.add_argument("--value", help="enum value allowed for the selected dimension")
    feedback_export = feedback_commands.add_parser(
        "export", help="export task-linked feedback without backend metadata"
    )
    feedback_export.add_argument("--format", choices=("jsonl", "csv"), required=True)
    feedback_export.add_argument("--output", type=Path, required=True)
    report = feedback_commands.add_parser("report", help="summarize outcomes and observed counters")
    report.add_argument("--output", type=Path, default=None, help="write private JSON instead of printing it")
    for subparser in (export, attach, feedback_export, report, diagnostics, measurements):
        subparser.add_argument("--database", type=Path, default=None)
    for subparser in (export, feedback_export, report):
        subparser.add_argument("--root-task-id", default=None)
    arguments = parser.parse_args(argv)
    database = arguments.database if arguments.database is not None else default_database_path()
    if not database.is_file():
        parser.exit(2, "Telemetry database does not exist.\n")
    try:
        store = TelemetryStore(database)
        if arguments.command == "export":
            if arguments.format == "jsonl":
                count = store.export_jsonl(arguments.output, root_task_id=arguments.root_task_id)
            else:
                count = store.export_csv(arguments.output, root_task_id=arguments.root_task_id)
            print(f"Exported {count} task records")
        elif arguments.command == "diagnostics":
            summary = store.timeout_report(task_id=arguments.task_id)
            summary["execution"] = store.diagnostics_report(task_id=arguments.task_id)
            summary["inference_http"] = summary["execution"]["inference_http"]
            print(json.dumps(summary, allow_nan=False, sort_keys=True))
        elif arguments.command == "measurements":
            if arguments.output is not None:
                count = store.export_measurements(
                    arguments.output, format=arguments.format, root_task_id=arguments.root_task_id
                )
                print(f"Exported {count} measurements")
            elif arguments.format == "jsonl":
                for row in store.measurement_records(root_task_id=arguments.root_task_id):
                    print(json.dumps(row, allow_nan=False))
            else:
                parser.exit(2, "CSV measurement export requires an output path.\n")
        elif arguments.feedback_command == "attach":
            supplied = int(arguments.count) if arguments.count is not None else arguments.value
            observation = Feedback(cast(FeedbackDimension, arguments.dimension), cast(FeedbackValue, supplied))
            store.attach_feedback(arguments.task_id, observation)
            print("Feedback recorded")
        elif arguments.feedback_command == "export":
            if arguments.format == "jsonl":
                count = store.export_feedback_jsonl(arguments.output, root_task_id=arguments.root_task_id)
            else:
                count = store.export_feedback_csv(arguments.output, root_task_id=arguments.root_task_id)
            print(f"Exported {count} feedback records")
        elif arguments.output is not None:
            store.export_feedback_report(arguments.output, root_task_id=arguments.root_task_id)
            print("Feedback report written")
        else:
            print(
                json.dumps(store.feedback_report(root_task_id=arguments.root_task_id), allow_nan=False, sort_keys=True)
            )
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError):
        parser.exit(2, "Telemetry operation failed; check task identity, allowed values and local paths.\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
