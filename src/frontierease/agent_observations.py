"""Read recent production delegation summaries without modifying either local journal."""

import json
import sqlite3
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from statistics import median
from time import monotonic
from typing import Literal, TypedDict

from .telemetry import TaskMetrics

_CACHE_SECONDS = 60
# Require one explicit workflow per task before classifying its origin.
_RECENT_PRODUCTION = """
    SELECT a.agent_id, t.status, t.duration_ms, t.metrics_json, d.disposition
    FROM task_agents AS a
    JOIN tasks AS t ON t.task_id = a.task_id
    JOIN usage.eval_dispositions AS d ON d.task_id = t.task_id
    LEFT JOIN usage.eval_workflows AS w ON w.workflow_id = d.workflow_id
    WHERE t.ended_at BETWEEN ? AND ? AND t.status != 'running'
      -- Requests refused by policy before a worker started say nothing about the worker.
      AND COALESCE(t.error_class, '') NOT IN (
        'external_denied', 'workspace_denied', 'permission_denied', 'model_not_allowed', 'agent_unavailable',
        'invalid_verification', 'invalid_paths', 'prompt_too_large', 'recursive_delegation'
      )
    GROUP BY t.task_id
    HAVING COUNT(*) = 1 AND MAX(w.workflow_id) IS NOT NULL AND MAX(w.arm) IS NULL
"""
_REVIEWED = {"accepted", "partially_accepted", "rejected"}


class AgentObservation(TypedDict):
    n: int
    technical_success: str
    accepted: str | None
    median_duration_s: float | None
    median_output_tokens_per_s: float | None
    median_lines_per_min: float | None
    timeouts: int
    basis: Literal["observed, descriptive"]


def _read_only_uri(path: Path) -> str:
    return path.absolute().as_uri() + "?mode=ro"


def _summarize(rows: list[sqlite3.Row]) -> AgentObservation:
    durations = [row["duration_ms"] / 1000 for row in rows if row["duration_ms"] is not None]
    rates = []
    lines_per_min = []
    for row in rows:
        try:
            metrics = TaskMetrics(**json.loads(row["metrics_json"]))
        except (ValueError, TypeError):
            continue
        if metrics.output_tokens_per_second is not None:
            rates.append(metrics.output_tokens_per_second)
        if (
            row["status"] == "completed"
            and row["duration_ms"]
            and metrics.lines_added
            and metrics.lines_added > 0
        ):
            lines_per_min.append(metrics.lines_added / (row["duration_ms"] / 60000))
    reviewed = sum(row["disposition"] in _REVIEWED for row in rows)
    accepted = sum(row["disposition"] == "accepted" for row in rows)
    completed = sum(row["status"] == "completed" for row in rows)
    return {
        "n": len(rows),
        "technical_success": f"{completed}/{len(rows)}",
        "accepted": f"{accepted}/{reviewed}" if reviewed else None,
        "median_duration_s": median(durations) if durations else None,
        "median_output_tokens_per_s": median(rates) if rates else None,
        "median_lines_per_min": median(lines_per_min) if lines_per_min else None,
        "timeouts": sum(row["status"] == "timed_out" for row in rows),
        "basis": "observed, descriptive",
    }


class AgentObservations:
    def __init__(self, telemetry_path: Path) -> None:
        self._telemetry_path = telemetry_path
        self._usage_path = telemetry_path.with_name("usage.sqlite3")
        self._expires = 0.0
        self._observed: dict[str, AgentObservation] = {}

    def get(self) -> dict[str, AgentObservation]:
        if monotonic() >= self._expires:
            self._observed = self._read()
            self._expires = monotonic() + _CACHE_SECONDS
        return self._observed

    def _read(self) -> dict[str, AgentObservation]:
        now = datetime.now(timezone.utc)
        cutoff = now - timedelta(days=30)
        by_agent: dict[str, list[sqlite3.Row]] = defaultdict(list)
        try:
            with closing(sqlite3.connect(_read_only_uri(self._telemetry_path), uri=True, timeout=0.1)) as db:
                db.row_factory = sqlite3.Row
                db.execute("ATTACH DATABASE ? AS usage", (_read_only_uri(self._usage_path),))
                for row in db.execute(_RECENT_PRODUCTION, (cutoff.isoformat(), now.isoformat())):
                    by_agent[row["agent_id"]].append(row)
        except (sqlite3.Error, OSError):
            return {}
        return {key: _summarize(rows) for key, rows in by_agent.items()}
