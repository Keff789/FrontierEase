"""SQLite-backed evaluation store extending the usage ledger database."""

from __future__ import annotations

import hashlib
import math
import os
import re
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, get_args, get_type_hints

from frontierease.usage.evaluation import (
    Basis,
    Complexity,
    Disposition,
    EvidenceSource,
    FailureAttribution,
    Intervention,
    InterventionKind,
    QualityObservation,
    RequirementResult,
    ResultDisposition,
    SpanKind,
    Subject,
    TimeSpan,
    WorkerConfigKey,
    WorkflowRecord,
)

_MAX_INT64 = 2**63 - 1
_MAX_STR_LEN = 256
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_SCHEMA_VERSION = "1"


def _literal_set(tp: Any) -> frozenset[str]:
    args = get_args(tp)
    if args and all(isinstance(a, str) for a in args):
        return frozenset(args)
    for arg in args:
        sub = get_args(arg)
        if sub and all(isinstance(s, str) for s in sub):
            return frozenset(sub)
    raise TypeError("expected Literal type")


_BASIS = _literal_set(Basis)
_SUBJECT = _literal_set(Subject)
_DISPOSITION = _literal_set(Disposition)
_EVIDENCE_SOURCE = _literal_set(EvidenceSource)
_INTERVENTION_KIND = _literal_set(InterventionKind)
_FAILURE_ATTRIBUTION = _literal_set(FailureAttribution)
_SPAN_KIND = _literal_set(SpanKind)
_COMPLEXITY = _literal_set(Complexity)
_SPAN_SIDE = _literal_set(get_type_hints(TimeSpan)["side"])
_WORKFLOW_ARM = _literal_set(get_type_hints(WorkflowRecord)["arm"])

_FIRST_PASS_DISQUALIFIERS = frozenset({
    "worker_retry",
    "worker_self_correction",
    "other_worker_correction",
    "primary_correction",
    "human_intervention",
})

_SCHEMA_SQL = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS eval_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS eval_workflows (
    dedupe_key TEXT PRIMARY KEY,
    workflow_id TEXT NOT NULL,
    caller TEXT,
    project_id TEXT,
    task_category TEXT,
    complexity TEXT,
    contract_sha256 TEXT,
    config_label TEXT,
    provider TEXT,
    endpoint TEXT,
    model TEXT,
    model_version TEXT,
    runtime TEXT,
    runtime_version TEXT,
    reasoning_effort TEXT,
    context_limit INTEGER,
    output_limit INTEGER,
    environment TEXT,
    arm TEXT,
    recorded_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_eval_workflows_wf ON eval_workflows (workflow_id);
CREATE TABLE IF NOT EXISTS eval_quality (
    dedupe_key TEXT PRIMARY KEY,
    subject TEXT NOT NULL,
    dimension TEXT NOT NULL,
    workflow_id TEXT,
    task_id TEXT,
    value REAL,
    passed INTEGER,
    total INTEGER,
    mandatory INTEGER,
    gate_passed INTEGER,
    basis TEXT,
    evidence_source TEXT,
    evaluator TEXT,
    evaluator_version TEXT,
    rubric TEXT,
    scope TEXT,
    recorded_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_eval_quality_wf ON eval_quality (workflow_id);
CREATE INDEX IF NOT EXISTS idx_eval_quality_task ON eval_quality (task_id);
CREATE TABLE IF NOT EXISTS eval_dispositions (
    dedupe_key TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    disposition TEXT,
    technical_success INTEGER,
    artifact_correct INTEGER,
    first_pass INTEGER,
    workflow_id TEXT,
    recorded_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_eval_dispositions_task ON eval_dispositions (task_id);
CREATE TABLE IF NOT EXISTS eval_interventions (
    dedupe_key TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    task_id TEXT,
    workflow_id TEXT,
    actor TEXT,
    attribution TEXT,
    input_tokens INTEGER,
    cache_read_tokens INTEGER,
    cache_write_tokens INTEGER,
    output_tokens INTEGER,
    duration_ms REAL,
    cost_usd REAL,
    recorded_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_eval_interventions_task ON eval_interventions (task_id);
CREATE TABLE IF NOT EXISTS eval_spans (
    dedupe_key TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    start_ms REAL NOT NULL,
    end_ms REAL NOT NULL,
    side TEXT NOT NULL,
    workflow_id TEXT,
    task_id TEXT,
    worker TEXT,
    basis TEXT
);
CREATE INDEX IF NOT EXISTS idx_eval_spans_wf ON eval_spans (workflow_id);
CREATE TABLE IF NOT EXISTS eval_requirements (
    dedupe_key TEXT PRIMARY KEY,
    contract_sha256 TEXT NOT NULL,
    requirement_id TEXT NOT NULL,
    mandatory INTEGER NOT NULL,
    satisfied INTEGER,
    task_id TEXT,
    workflow_id TEXT,
    attribution TEXT
);
CREATE INDEX IF NOT EXISTS idx_eval_requirements_contract ON eval_requirements (contract_sha256);
"""

_INSERT_WORKFLOW_SQL = """
INSERT OR IGNORE INTO eval_workflows (
    dedupe_key, workflow_id, caller, project_id, task_category, complexity, contract_sha256,
    config_label, provider, endpoint, model, model_version, runtime, runtime_version,
    reasoning_effort, context_limit, output_limit, environment, arm, recorded_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""

_INSERT_QUALITY_SQL = """
INSERT OR IGNORE INTO eval_quality (
    dedupe_key, subject, dimension, workflow_id, task_id, value, passed, total,
    mandatory, gate_passed, basis, evidence_source, evaluator, evaluator_version,
    rubric, scope, recorded_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""

_INSERT_DISPOSITION_SQL = """
INSERT OR IGNORE INTO eval_dispositions (
    dedupe_key, task_id, disposition, technical_success, artifact_correct,
    first_pass, workflow_id, recorded_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
"""

_REPLACE_DISPOSITION_SQL = """
INSERT INTO eval_dispositions (
    dedupe_key, task_id, disposition, technical_success, artifact_correct,
    first_pass, workflow_id, recorded_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(dedupe_key) DO UPDATE SET
    disposition = excluded.disposition,
    technical_success = excluded.technical_success,
    artifact_correct = excluded.artifact_correct,
    first_pass = excluded.first_pass,
    recorded_at = excluded.recorded_at
"""

_INSERT_INTERVENTION_SQL = """
INSERT OR IGNORE INTO eval_interventions (
    dedupe_key, kind, task_id, workflow_id, actor, attribution,
    input_tokens, cache_read_tokens, cache_write_tokens, output_tokens,
    duration_ms, cost_usd, recorded_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""

_INSERT_SPAN_SQL = """
INSERT OR IGNORE INTO eval_spans (
    dedupe_key, kind, start_ms, end_ms, side, workflow_id, task_id, worker, basis
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
"""

_INSERT_REQUIREMENT_SQL = """
INSERT OR IGNORE INTO eval_requirements (
    dedupe_key, contract_sha256, requirement_id, mandatory, satisfied,
    task_id, workflow_id, attribution
) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
"""


def _dedupe_key(*parts: object) -> str:
    payload = "\0".join("\x01" if part is None else str(part) for part in parts)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _check_str(name: str, val: Any, *, required: bool = False) -> str | None:
    if val is None:
        if required:
            raise ValueError(f"{name} is required")
        return None
    if not isinstance(val, str):
        raise ValueError(f"{name} must be a string")
    if len(val) > _MAX_STR_LEN:
        raise ValueError(f"{name} exceeds max length")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in val):
        raise ValueError(f"{name} contains control characters")
    return val


def _check_enum(name: str, val: Any, allowed: frozenset[str], *, required: bool = False) -> str | None:
    if val is None:
        if required:
            raise ValueError(f"{name} is required")
        return None
    if not isinstance(val, str) or val not in allowed:
        raise ValueError(f"invalid {name}")
    return val


def _check_sha256(name: str, val: Any, *, required: bool = False) -> str | None:
    if val is None:
        if required:
            raise ValueError(f"{name} is required")
        return None
    if not isinstance(val, str) or not _SHA256_RE.match(val):
        raise ValueError(f"invalid {name} sha256")
    return val


def _check_nonneg_int(name: str, val: Any) -> int | None:
    if val is None:
        return None
    if isinstance(val, bool) or not isinstance(val, int) or val < 0 or val > _MAX_INT64:
        raise ValueError(f"{name} must be a nonnegative 64-bit int")
    return val


def _check_finite_float(name: str, val: Any, *, nonneg: bool = False, required: bool = False) -> float | None:
    if val is None:
        if required:
            raise ValueError(f"{name} is required")
        return None
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ValueError(f"{name} must be a number")
    fval = float(val)
    if not math.isfinite(fval) or (nonneg and fval < 0):
        raise ValueError(f"invalid {name}")
    return fval


def _check_bool(name: str, val: Any, *, required: bool = False) -> int | None:
    if val is None:
        if required:
            raise ValueError(f"{name} is required")
        return None
    if not isinstance(val, bool):
        raise ValueError(f"{name} must be a bool")
    return 1 if val else 0


def _to_bool(val: int | None) -> bool | None:
    return None if val is None else bool(val)


def _workflow_to_row(r: WorkflowRecord) -> tuple[Any, ...]:
    wf_id = _check_str("workflow_id", r.workflow_id, required=True)
    caller = _check_str("caller", r.caller)
    project_id = _check_str("project_id", r.project_id)
    task_category = _check_str("task_category", r.task_category)
    complexity = _check_enum("complexity", r.complexity, _COMPLEXITY)
    contract_sha256 = _check_sha256("contract_sha256", r.contract_sha256)
    arm = _check_enum("arm", r.arm, _WORKFLOW_ARM)
    recorded_at = _check_str("recorded_at", r.recorded_at)
    wc = r.worker_config
    provider = _check_str("worker_config.provider", wc.provider)
    endpoint = _check_str("worker_config.endpoint", wc.endpoint)
    model = _check_str("worker_config.model", wc.model)
    model_version = _check_str("worker_config.model_version", wc.model_version)
    runtime = _check_str("worker_config.runtime", wc.runtime)
    runtime_version = _check_str("worker_config.runtime_version", wc.runtime_version)
    reasoning_effort = _check_str("worker_config.reasoning_effort", wc.reasoning_effort)
    context_limit = _check_nonneg_int("worker_config.context_limit", wc.context_limit)
    output_limit = _check_nonneg_int("worker_config.output_limit", wc.output_limit)
    environment = _check_str("worker_config.environment", wc.environment)
    return (
        _dedupe_key(wf_id),
        wf_id,
        caller,
        project_id,
        task_category,
        complexity,
        contract_sha256,
        wc.label(),
        provider,
        endpoint,
        model,
        model_version,
        runtime,
        runtime_version,
        reasoning_effort,
        context_limit,
        output_limit,
        environment,
        arm,
        recorded_at,
    )


def _row_to_workflow(row: sqlite3.Row) -> WorkflowRecord:
    wc = WorkerConfigKey(
        provider=row["provider"],
        endpoint=row["endpoint"],
        model=row["model"],
        model_version=row["model_version"],
        runtime=row["runtime"],
        runtime_version=row["runtime_version"],
        reasoning_effort=row["reasoning_effort"],
        context_limit=row["context_limit"],
        output_limit=row["output_limit"],
        environment=row["environment"],
    )
    return WorkflowRecord(
        workflow_id=row["workflow_id"],
        caller=row["caller"],
        project_id=row["project_id"],
        task_category=row["task_category"],
        complexity=row["complexity"],
        contract_sha256=row["contract_sha256"],
        worker_config=wc,
        arm=row["arm"],
        recorded_at=row["recorded_at"],
    )


def _quality_to_row(q: QualityObservation) -> tuple[Any, ...]:
    subject = _check_enum("subject", q.subject, _SUBJECT, required=True)
    dimension = _check_str("dimension", q.dimension, required=True)
    workflow_id = _check_str("workflow_id", q.workflow_id)
    task_id = _check_str("task_id", q.task_id)
    value = _check_finite_float("value", q.value)
    passed = _check_nonneg_int("passed", q.passed)
    total = _check_nonneg_int("total", q.total)
    if passed is not None and total is not None and passed > total:
        raise ValueError("passed must be <= total")
    mandatory = _check_bool("mandatory", q.mandatory, required=True)
    gate_passed = _check_bool("gate_passed", q.gate_passed)
    basis = _check_enum("basis", q.basis, _BASIS, required=True)
    evidence_source = _check_enum("evidence_source", q.evidence_source, _EVIDENCE_SOURCE, required=True)
    evaluator = _check_str("evaluator", q.evaluator)
    evaluator_version = _check_str("evaluator_version", q.evaluator_version)
    rubric = _check_str("rubric", q.rubric)
    scope = _check_str("scope", q.scope)
    recorded_at = _check_str("recorded_at", q.recorded_at)
    return (
        _dedupe_key(subject, workflow_id, task_id, dimension, evaluator, evidence_source, scope),
        subject,
        dimension,
        workflow_id,
        task_id,
        value,
        passed,
        total,
        mandatory,
        gate_passed,
        basis,
        evidence_source,
        evaluator,
        evaluator_version,
        rubric,
        scope,
        recorded_at,
    )


def _row_to_quality(row: sqlite3.Row) -> QualityObservation:
    return QualityObservation(
        subject=row["subject"],
        dimension=row["dimension"],
        workflow_id=row["workflow_id"],
        task_id=row["task_id"],
        value=row["value"],
        passed=row["passed"],
        total=row["total"],
        mandatory=bool(row["mandatory"]),
        gate_passed=_to_bool(row["gate_passed"]),
        basis=row["basis"],
        evidence_source=row["evidence_source"],
        evaluator=row["evaluator"],
        evaluator_version=row["evaluator_version"],
        rubric=row["rubric"],
        scope=row["scope"],
        recorded_at=row["recorded_at"],
    )


def _disposition_to_row(d: ResultDisposition) -> tuple[Any, ...]:
    task_id = _check_str("task_id", d.task_id, required=True)
    disposition = _check_enum("disposition", d.disposition, _DISPOSITION, required=True)
    technical_success = _check_bool("technical_success", d.technical_success)
    artifact_correct = _check_bool("artifact_correct", d.artifact_correct)
    first_pass = _check_bool("first_pass", d.first_pass)
    workflow_id = _check_str("workflow_id", d.workflow_id)
    recorded_at = _check_str("recorded_at", d.recorded_at)
    return (
        _dedupe_key(task_id, workflow_id),
        task_id,
        disposition,
        technical_success,
        artifact_correct,
        first_pass,
        workflow_id,
        recorded_at,
    )


def _row_to_disposition(row: sqlite3.Row) -> ResultDisposition:
    return ResultDisposition(
        task_id=row["task_id"],
        disposition=row["disposition"],
        technical_success=_to_bool(row["technical_success"]),
        artifact_correct=_to_bool(row["artifact_correct"]),
        first_pass=_to_bool(row["first_pass"]),
        workflow_id=row["workflow_id"],
        recorded_at=row["recorded_at"],
    )


def _intervention_to_row(i: Intervention) -> tuple[Any, ...]:
    kind = _check_enum("kind", i.kind, _INTERVENTION_KIND, required=True)
    task_id = _check_str("task_id", i.task_id)
    workflow_id = _check_str("workflow_id", i.workflow_id)
    actor = _check_str("actor", i.actor)
    attribution = _check_enum("attribution", i.attribution, _FAILURE_ATTRIBUTION, required=True)
    input_tokens = _check_nonneg_int("input_tokens", i.input_tokens)
    cache_read_tokens = _check_nonneg_int("cache_read_tokens", i.cache_read_tokens)
    cache_write_tokens = _check_nonneg_int("cache_write_tokens", i.cache_write_tokens)
    output_tokens = _check_nonneg_int("output_tokens", i.output_tokens)
    duration_ms = _check_finite_float("duration_ms", i.duration_ms, nonneg=True)
    cost_usd = _check_finite_float("cost_usd", i.cost_usd, nonneg=True)
    recorded_at = _check_str("recorded_at", i.recorded_at)
    return (
        _dedupe_key(kind, task_id, workflow_id, actor, recorded_at),
        kind,
        task_id,
        workflow_id,
        actor,
        attribution,
        input_tokens,
        cache_read_tokens,
        cache_write_tokens,
        output_tokens,
        duration_ms,
        cost_usd,
        recorded_at,
    )


def _row_to_intervention(row: sqlite3.Row) -> Intervention:
    return Intervention(
        kind=row["kind"],
        task_id=row["task_id"],
        workflow_id=row["workflow_id"],
        actor=row["actor"],
        attribution=row["attribution"],
        input_tokens=row["input_tokens"],
        cache_read_tokens=row["cache_read_tokens"],
        cache_write_tokens=row["cache_write_tokens"],
        output_tokens=row["output_tokens"],
        duration_ms=row["duration_ms"],
        cost_usd=row["cost_usd"],
        recorded_at=row["recorded_at"],
    )


def _span_to_row(s: TimeSpan) -> tuple[Any, ...]:
    kind = _check_enum("kind", s.kind, _SPAN_KIND, required=True)
    start_ms = _check_finite_float("start_ms", s.start_ms, nonneg=True, required=True)
    end_ms = _check_finite_float("end_ms", s.end_ms, nonneg=True, required=True)
    assert start_ms is not None and end_ms is not None
    if end_ms < start_ms:
        raise ValueError("end_ms must be >= start_ms")
    side = _check_enum("side", s.side, _SPAN_SIDE, required=True)
    workflow_id = _check_str("workflow_id", s.workflow_id)
    task_id = _check_str("task_id", s.task_id)
    worker = _check_str("worker", s.worker)
    basis = _check_enum("basis", s.basis, _BASIS, required=True)
    return (
        _dedupe_key(kind, side, workflow_id, task_id, worker, start_ms, end_ms),
        kind,
        start_ms,
        end_ms,
        side,
        workflow_id,
        task_id,
        worker,
        basis,
    )


def _row_to_span(row: sqlite3.Row) -> TimeSpan:
    return TimeSpan(
        kind=row["kind"],
        start_ms=row["start_ms"],
        end_ms=row["end_ms"],
        side=row["side"],
        workflow_id=row["workflow_id"],
        task_id=row["task_id"],
        worker=row["worker"],
        basis=row["basis"],
    )


def _requirement_to_row(r: RequirementResult) -> tuple[Any, ...]:
    contract_sha256 = _check_sha256("contract_sha256", r.contract_sha256, required=True)
    requirement_id = _check_str("requirement_id", r.requirement_id, required=True)
    mandatory = _check_bool("mandatory", r.mandatory, required=True)
    satisfied = _check_bool("satisfied", r.satisfied)
    task_id = _check_str("task_id", r.task_id)
    workflow_id = _check_str("workflow_id", r.workflow_id)
    attribution = _check_enum("attribution", r.attribution, _FAILURE_ATTRIBUTION, required=True)
    return (
        _dedupe_key(contract_sha256, requirement_id, task_id, workflow_id),
        contract_sha256,
        requirement_id,
        mandatory,
        satisfied,
        task_id,
        workflow_id,
        attribution,
    )


def _row_to_requirement(row: sqlite3.Row) -> RequirementResult:
    return RequirementResult(
        contract_sha256=row["contract_sha256"],
        requirement_id=row["requirement_id"],
        mandatory=bool(row["mandatory"]),
        satisfied=_to_bool(row["satisfied"]),
        task_id=row["task_id"],
        workflow_id=row["workflow_id"],
        attribution=row["attribution"],
    )


class EvaluationStore:
    """Persistent SQLite store for multidimensional evaluation records sharing the usage ledger DB."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(self.path.parent, 0o700)
        with self._connect() as conn:
            conn.executescript(_SCHEMA_SQL)
            conn.execute(
                "INSERT OR IGNORE INTO eval_meta (key, value) VALUES ('schema_version', ?)",
                (_SCHEMA_VERSION,),
            )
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

    def _insert_many(self, sql: str, rows: list[tuple[Any, ...]]) -> tuple[int, int]:
        if not rows:
            return (0, 0)
        with self._connect() as conn:
            before = conn.total_changes
            conn.executemany(sql, rows)
            inserted = conn.total_changes - before
        return (inserted, len(rows) - inserted)

    def _query(
        self,
        table: str,
        order_by: str,
        filters: tuple[tuple[str, str | None], ...],
    ) -> list[sqlite3.Row]:
        clauses: list[str] = []
        params: list[str] = []
        for col, val in filters:
            if val is not None:
                clauses.append(f"{col} = ?")
                params.append(val)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM {table} {where} ORDER BY {order_by}"
        with self._connect() as conn:
            return conn.execute(sql, params).fetchall()

    def add_workflow(self, r: WorkflowRecord) -> tuple[int, int]:
        """Insert a workflow record idempotently; return (inserted, duplicates)."""
        return self._insert_many(_INSERT_WORKFLOW_SQL, [_workflow_to_row(r)])

    def add_quality(self, items: Iterable[QualityObservation]) -> tuple[int, int]:
        """Insert quality observations idempotently; return (inserted, duplicates)."""
        return self._insert_many(_INSERT_QUALITY_SQL, [_quality_to_row(item) for item in items])

    def replace_quality(self, items: Iterable[QualityObservation]) -> None:
        """Upsert quality observations so a superseding report replaces the earlier value for the same key."""
        rows = [_quality_to_row(item) for item in items]
        if rows:
            with self._connect() as conn:
                conn.executemany(_INSERT_QUALITY_SQL.replace("INSERT OR IGNORE", "INSERT OR REPLACE", 1), rows)

    def add_disposition(self, r: ResultDisposition) -> tuple[int, int]:
        """Insert a result disposition idempotently; return (inserted, duplicates)."""
        return self._insert_many(_INSERT_DISPOSITION_SQL, [_disposition_to_row(r)])

    def replace_disposition(self, r: ResultDisposition) -> None:
        """Upsert a result disposition in place so later verification supersedes earlier state."""
        row = _disposition_to_row(r)
        with self._connect() as conn:
            conn.execute(_REPLACE_DISPOSITION_SQL, row)

    def add_interventions(self, items: Iterable[Intervention]) -> tuple[int, int]:
        """Insert interventions idempotently; return (inserted, duplicates)."""
        return self._insert_many(_INSERT_INTERVENTION_SQL, [_intervention_to_row(item) for item in items])

    def add_spans(self, items: Iterable[TimeSpan]) -> tuple[int, int]:
        """Insert time spans idempotently; return (inserted, duplicates)."""
        return self._insert_many(_INSERT_SPAN_SQL, [_span_to_row(item) for item in items])

    def add_requirements(self, items: Iterable[RequirementResult]) -> tuple[int, int]:
        """Insert requirement results idempotently; return (inserted, duplicates)."""
        return self._insert_many(_INSERT_REQUIREMENT_SQL, [_requirement_to_row(item) for item in items])

    def workflows(
        self,
        workflow_id: str | None = None,
        project_id: str | None = None,
    ) -> list[WorkflowRecord]:
        """Return matching workflow records ordered by recorded_at, workflow_id, dedupe_key."""
        rows = self._query(
            "eval_workflows",
            "recorded_at ASC, workflow_id ASC, dedupe_key ASC",
            (("workflow_id", workflow_id), ("project_id", project_id)),
        )
        return [_row_to_workflow(row) for row in rows]

    def quality(
        self,
        workflow_id: str | None = None,
        task_id: str | None = None,
        subject: Subject | None = None,
    ) -> list[QualityObservation]:
        """Return matching quality observations ordered by recorded_at, dedupe_key."""
        rows = self._query(
            "eval_quality",
            "recorded_at ASC, dedupe_key ASC",
            (("workflow_id", workflow_id), ("task_id", task_id), ("subject", subject)),
        )
        return [_row_to_quality(row) for row in rows]

    def dispositions(
        self,
        workflow_id: str | None = None,
        task_id: str | None = None,
    ) -> list[ResultDisposition]:
        """Return matching dispositions ordered by recorded_at, dedupe_key."""
        rows = self._query(
            "eval_dispositions",
            "recorded_at ASC, dedupe_key ASC",
            (("workflow_id", workflow_id), ("task_id", task_id)),
        )
        return [_row_to_disposition(row) for row in rows]

    def interventions(
        self,
        workflow_id: str | None = None,
        task_id: str | None = None,
    ) -> list[Intervention]:
        """Return matching interventions ordered by recorded_at, dedupe_key."""
        rows = self._query(
            "eval_interventions",
            "recorded_at ASC, dedupe_key ASC",
            (("workflow_id", workflow_id), ("task_id", task_id)),
        )
        return [_row_to_intervention(row) for row in rows]

    def spans(
        self,
        workflow_id: str | None = None,
        task_id: str | None = None,
    ) -> list[TimeSpan]:
        """Return matching spans ordered by start_ms, end_ms, dedupe_key."""
        rows = self._query(
            "eval_spans",
            "start_ms ASC, end_ms ASC, dedupe_key ASC",
            (("workflow_id", workflow_id), ("task_id", task_id)),
        )
        return [_row_to_span(row) for row in rows]

    def requirements(
        self,
        workflow_id: str | None = None,
        task_id: str | None = None,
        contract_sha256: str | None = None,
    ) -> list[RequirementResult]:
        """Return matching requirement results ordered by contract_sha256, requirement_id, dedupe_key."""
        rows = self._query(
            "eval_requirements",
            "contract_sha256 ASC, requirement_id ASC, dedupe_key ASC",
            (("workflow_id", workflow_id), ("task_id", task_id), ("contract_sha256", contract_sha256)),
        )
        return [_row_to_requirement(row) for row in rows]


def derive_first_pass(task_id: str, store: EvaluationStore) -> bool | None:
    """Derive whether a task succeeded on first pass without any retry or correction."""
    if any(item.kind in _FIRST_PASS_DISQUALIFIERS for item in store.interventions(task_id=task_id)):
        return False
    dispositions = store.dispositions(task_id=task_id)
    if not dispositions:
        return None
    if any(d.technical_success is False or d.artifact_correct is False for d in dispositions):
        return False
    if any(d.technical_success is True and d.artifact_correct is True for d in dispositions):
        return True
    return None


def mandatory_gates_ok(items: Iterable[QualityObservation]) -> bool | None:
    """Return False if any mandatory gate failed, None if no mandatory observations, else True."""
    has_mandatory = False
    for item in items:
        if not item.mandatory:
            continue
        has_mandatory = True
        if item.gate_passed is False:
            return False
    return True if has_mandatory else None
