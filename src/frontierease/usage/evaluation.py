"""Contract for the multidimensional evaluation data model (quality, timing, interventions, contracts).

These records extend the usage ledger; they never duplicate the telemetry task ledger and are keyed by existing
identities (``task_id`` of a FrontierEase worker task, ``workflow_id``, ``session_id``). Dimensions are kept raw
and separate: nothing here combines quality, cost, duration, premium usage or energy into one score. Unknown stays
``None``; a value is always accompanied by its basis (measured / estimated / subjective / unknown) and provenance.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

Basis = Literal["measured", "estimated", "subjective", "unknown"]
Subject = Literal["worker_result", "final_result"]  # original delegated result vs final corrected workflow result
Disposition = Literal["accepted", "partially_accepted", "rejected", "not_evaluated"]
EvidenceSource = Literal[
    "unit_test", "integration_test", "hidden_test", "checklist", "linter", "type_checker", "static_security",
    "primary_review", "model_assessment", "human_feedback", "other",
]
QualityDimension = Literal[
    "functional_correctness", "requirement_completeness", "acceptance_tests", "hidden_tests", "first_pass_success",
    "code_quality", "static_analysis", "type_check", "maintainability", "architectural_consistency",
    "security_findings", "scope_adherence", "regression_failures",
]
InterventionKind = Literal[
    "worker_self_correction", "worker_retry", "other_worker_correction", "primary_correction", "human_intervention",
    "independent_verification",
]
FailureAttribution = Literal[
    "task_decomposition", "missing_requirement_in_delegation", "worker_defect", "runtime_or_provider_failure",
    "integration_mistake", "primary_correction", "unattributed",
]
SpanKind = Literal[
    "workflow", "primary_active", "primary_blocking_wait", "queue", "worker_startup", "remote_wait", "first_token",
    "inference", "tool_execution", "worker_execution", "verification", "rework", "retry",
]
TaskCategory = str  # configurable; defaults: implementation, debugging, refactoring, test_development,
# documentation, architecture_analysis, code_review
Complexity = Literal["XS", "S", "M", "L", "XL"]


@dataclass(frozen=True)
class QualityObservation:
    """One quality measurement of one subject by one evaluator (an individual dimension, never an aggregate)."""

    subject: Subject
    dimension: str  # a QualityDimension or a configured custom name
    workflow_id: str | None = None
    task_id: str | None = None  # worker task whose result is evaluated
    value: float | None = None  # normalized 0..1 when ratio-like, else a count (e.g. findings)
    passed: int | None = None  # for test-like evidence
    total: int | None = None
    mandatory: bool = False  # a mandatory gate (security/acceptance) failure is never offset by other dimensions
    gate_passed: bool | None = None
    basis: Basis = "unknown"
    evidence_source: EvidenceSource = "other"
    evaluator: str | None = None  # tool or person role identity
    evaluator_version: str | None = None
    rubric: str | None = None
    scope: str | None = None  # what was measured (files, spec version, test suite id)
    recorded_at: str | None = None


@dataclass(frozen=True)
class ResultDisposition:
    """Disposition of a delegated result and whether it counts as a clean first pass."""

    task_id: str
    disposition: Disposition = "not_evaluated"
    technical_success: bool | None = None  # agent run finished cleanly (not proof of quality)
    artifact_correct: bool | None = None  # independent verification of the artifact
    first_pass: bool | None = None  # False whenever any intervention/retry/correction preceded acceptance
    workflow_id: str | None = None
    recorded_at: str | None = None


@dataclass(frozen=True)
class Intervention:
    """Work done after the initial worker result; its resources count toward the workflow."""

    kind: InterventionKind
    task_id: str | None = None  # the worker task this corrects
    workflow_id: str | None = None
    actor: str | None = None  # agent/model/role label, no personal data
    attribution: FailureAttribution = "unattributed"
    input_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_write_tokens: int | None = None
    output_tokens: int | None = None
    duration_ms: float | None = None
    cost_usd: float | None = None
    recorded_at: str | None = None


@dataclass(frozen=True)
class TimeSpan:
    """An observed interval. ``side`` keeps client-side and server-side measurements distinct."""

    kind: SpanKind
    start_ms: float  # monotonic or epoch milliseconds, consistent within one workflow
    end_ms: float
    side: Literal["client", "server"] = "client"
    workflow_id: str | None = None
    task_id: str | None = None
    worker: str | None = None
    basis: Basis = "measured"


@dataclass(frozen=True)
class RequirementResult:
    """Result for one requirement of an immutable task contract, verified against the ORIGINAL specification."""

    contract_sha256: str  # hash of the complete original specification
    requirement_id: str
    mandatory: bool
    satisfied: bool | None  # None = not evaluated
    task_id: str | None = None
    workflow_id: str | None = None
    attribution: FailureAttribution = "unattributed"


@dataclass(frozen=True)
class WorkerConfigKey:
    """Identity of a worker configuration for performance profiles; incompatible keys are never merged."""

    provider: str | None = None
    endpoint: str | None = None
    model: str | None = None
    model_version: str | None = None
    runtime: str | None = None
    runtime_version: str | None = None
    reasoning_effort: str | None = None
    context_limit: int | None = None
    output_limit: int | None = None
    environment: str | None = None  # free-form deployment label, e.g. "local-gpu", "hosted"

    def label(self) -> str:
        parts = (self.provider, self.endpoint, self.model, self.model_version, self.runtime,
                 self.runtime_version, self.reasoning_effort, self.context_limit, self.output_limit, self.environment)
        return "|".join("?" if part is None else str(part) for part in parts)


@dataclass(frozen=True)
class WorkflowRecord:
    """Per-workflow facts that tie observations together (no prompts or code)."""

    workflow_id: str
    caller: str | None = None
    project_id: str | None = None
    task_category: str | None = None
    complexity: Complexity | None = None
    contract_sha256: str | None = None
    worker_config: WorkerConfigKey = field(default_factory=WorkerConfigKey)
    arm: Literal["direct_sequential", "native_parallel", "frontierease", "other"] | None = None
    recorded_at: str | None = None
