"""Allowlisted observations about task outcomes, without user-authored text."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass
from types import MappingProxyType
from typing import Any, Literal, TypedDict

FeedbackDimension = Literal[
    "caller_evaluation",
    "verifier_verdict",
    "failure_category",
    "api_compatibility",
    "improvement_area",
    "requirement_completeness",
    "independent_tests",
    "corrective_actor",
    "final_quality",
    "retries",
    "rework",
]
FeedbackEnumValue = Literal[
    "accepted",
    "partially_accepted",
    "rejected",
    "not_evaluated",
    "passed",
    "failed",
    "inconclusive",
    "not_run",
    "none",
    "timeout",
    "cancelled",
    "permission_denied",
    "backend_unavailable",
    "api_incompatibility",
    "invalid_response",
    "execution_failure",
    "incorrect_result",
    "unknown",
    "compatible",
    "incompatible",
    "not_checked",
    "reasoning",
    "instruction_following",
    "tool_use",
    "implementation",
    "verification",
    "api_compatibility",
    "reliability",
    "performance",
    "resource_efficiency",
    "permissions",
    "configuration",
    "complete",
    "partial",
    "incomplete",
    "original_worker",
    "other_worker",
    "primary_agent",
    "human",
]
FeedbackValue = int | FeedbackEnumValue

COUNT_DIMENSIONS: tuple[FeedbackDimension, ...] = ("retries", "rework")
ENUM_VALUES: Mapping[FeedbackDimension, tuple[FeedbackEnumValue, ...]] = MappingProxyType(
    {
        "caller_evaluation": ("accepted", "partially_accepted", "rejected", "not_evaluated"),
        "verifier_verdict": ("passed", "failed", "inconclusive", "not_run"),
        "failure_category": (
            "none",
            "timeout",
            "cancelled",
            "permission_denied",
            "backend_unavailable",
            "api_incompatibility",
            "invalid_response",
            "execution_failure",
            "incorrect_result",
            "unknown",
        ),
        "api_compatibility": ("compatible", "incompatible", "not_checked"),
        "improvement_area": (
            "reasoning",
            "instruction_following",
            "tool_use",
            "implementation",
            "verification",
            "api_compatibility",
            "reliability",
            "performance",
            "resource_efficiency",
            "permissions",
            "configuration",
        ),
        "requirement_completeness": ("complete", "partial", "incomplete", "not_checked"),
        "independent_tests": ("passed", "failed", "not_run", "inconclusive"),
        "corrective_actor": ("none", "original_worker", "other_worker", "primary_agent", "human"),
        "final_quality": ("accepted", "partially_accepted", "rejected", "not_evaluated"),
    }
)
FEEDBACK_DIMENSIONS: tuple[FeedbackDimension, ...] = (*ENUM_VALUES, *COUNT_DIMENSIONS)


@dataclass(frozen=True)
class Feedback:
    """One final observation; counts are totals for this task, never increments."""

    dimension: FeedbackDimension
    value: FeedbackValue

    def __post_init__(self) -> None:
        dimension: object = self.dimension
        value: object = self.value
        if type(dimension) is not str or dimension not in FEEDBACK_DIMENSIONS:
            raise ValueError("Unknown feedback dimension")
        if self.dimension in COUNT_DIMENSIONS:
            valid = type(value) is int and 0 <= value <= 2**63 - 1
        else:
            valid = type(value) is str and value in ENUM_VALUES[self.dimension]
        if not valid:
            raise ValueError("Feedback value does not match the allowed dimension")


@dataclass(frozen=True)
class FeedbackRecord:
    """A task-linked observation; no backend names or model inventory are copied."""

    task_id: str
    root_task_id: str
    dimension: FeedbackDimension
    value: FeedbackValue
    recorded_at: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class CounterSummary(TypedDict):
    total: int | None
    observed_tasks: int


class FeedbackScopeReport(TypedDict):
    tasks: int
    statuses: dict[str, int]
    enums: dict[str, dict[str, int]]
    counters: dict[str, CounterSummary]


IssueCategory = Literal[
    "timeout",
    "transport_failure",
    "api_incompatibility",
    "invalid_response",
    "tool_failure",
    "execution_failure",
    "incorrect_result",
    "configuration",
    "permissions",
    "resource_limit",
    "unknown",
]
IssueBasis = Literal["observed_symptom", "hypothesis"]
IssueState = Literal["unresolved", "recovered"]
IssueComponent = Literal[
    "model", "api", "adapter", "agent_harness", "orchestration", "verification", "infrastructure", "unknown"
]
ISSUE_COMPONENTS: tuple[IssueComponent, ...] = (
    "model",
    "api",
    "adapter",
    "agent_harness",
    "orchestration",
    "verification",
    "infrastructure",
    "unknown",
)
ISSUE_CATEGORIES: tuple[IssueCategory, ...] = (
    "timeout",
    "transport_failure",
    "api_incompatibility",
    "invalid_response",
    "tool_failure",
    "execution_failure",
    "incorrect_result",
    "configuration",
    "permissions",
    "resource_limit",
    "unknown",
)
ISSUE_BASES: tuple[IssueBasis, ...] = ("observed_symptom", "hypothesis")
ISSUE_STATES: tuple[IssueState, ...] = ("unresolved", "recovered")


@dataclass(frozen=True)
class Issue:
    """A caller-reported classification; never inferred to be an observed cause."""

    category: IssueCategory
    basis: IssueBasis
    state: IssueState = "unresolved"
    component: IssueComponent = "unknown"

    def __post_init__(self) -> None:
        for value, allowed in (
            (self.category, ISSUE_CATEGORIES),
            (self.basis, ISSUE_BASES),
            (self.state, ISSUE_STATES),
            (self.component, ISSUE_COMPONENTS),
        ):
            if not isinstance(value, str) or value not in allowed:
                raise ValueError("Invalid issue classification")


@dataclass(frozen=True)
class IssueRecord:
    task_id: str
    root_task_id: str
    category: IssueCategory
    basis: IssueBasis
    state: IssueState
    component: IssueComponent
    recorded_at: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
