"""Capability evidence and deterministic eligibility for an explicit route.

Matching never injects backend parameters, discovers providers or grants a
tool, execution permission or data-egress permission.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal, TypedDict

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

CapabilityStatus = Literal["supported", "unsupported", "unknown"]
Evidence = Literal["configured", "backend_reported", "verified", "unknown"]
MinimumEvidence = Literal["configured", "backend_reported", "verified"]
Scalar = str | bool | int | float
Scope = Literal["provider", "endpoint", "model", "agent", "adapter"]
NAME_PATTERN = r"[a-z][a-z0-9_]{0,63}"
VALUE_PATTERN = r"[A-Za-z0-9][A-Za-z0-9_.:+-]{0,127}"
KNOWN_CAPABILITIES = (
    "chat",
    "streaming",
    "reasoning",
    "tool_calling",
    "parallel_tool_calls",
    "vision",
    "structured_output",
    "session_resume",
    "workspace_write",
    "shell_execution",
    "token_usage",
    "cache_metrics",
    "hardware_metrics",
    "request_correlation",
    "cancellation",
)
_RANK: dict[Evidence, int] = {"unknown": 0, "configured": 1, "backend_reported": 2, "verified": 3}


def capability_name(value: str) -> str:
    if re.fullmatch(NAME_PATTERN, value) is None:
        raise ValueError("Invalid capability metadata identifier")
    return value


def _scalar(value: Scalar) -> Scalar:
    if isinstance(value, str):
        if re.fullmatch(VALUE_PATTERN, value) is None:
            raise ValueError("Capability values require bounded metadata identifiers")
    elif type(value) is int:
        if not -(2**63) <= value <= 2**63 - 1:
            raise ValueError("Capability integer is out of range")
    elif type(value) is float and not math.isfinite(value):
        raise ValueError("Capability number must be finite")
    return value


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class ParameterConstraint(_Record):
    type: Literal["string", "boolean", "integer", "number"]
    values: list[Scalar] | None = Field(default=None, min_length=1, max_length=64)
    minimum: int | float | None = Field(default=None, allow_inf_nan=False)
    maximum: int | float | None = Field(default=None, allow_inf_nan=False)

    def accepts(self, value: Scalar) -> bool:
        matches_type = {
            "string": type(value) is str,
            "boolean": type(value) is bool,
            "integer": type(value) is int,
            "number": type(value) in (int, float),
        }[self.type]
        if not matches_type:
            return False
        if self.values is not None and not any(
            item == value and (type(item) is type(value) or self.type == "number") for item in self.values
        ):
            return False
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return (self.minimum is None or value >= self.minimum) and (self.maximum is None or value <= self.maximum)
        return True

    @model_validator(mode="after")
    def consistent(self) -> ParameterConstraint:
        if self.type not in ("integer", "number") and (self.minimum is not None or self.maximum is not None):
            raise ValueError("Numeric bounds require a numeric capability parameter")
        if self.minimum is not None and self.maximum is not None and self.minimum > self.maximum:
            raise ValueError("Capability parameter bounds are reversed")
        if self.values is not None:
            for value in self.values:
                _scalar(value)
                if not self.accepts(value):
                    raise ValueError("Capability enum conflicts with its type or bounds")
        return self


class Capability(_Record):
    status: CapabilityStatus = "unknown"
    evidence: Evidence = "unknown"
    evidence_ref: str | None = None
    parameters: dict[str, ParameterConstraint] = Field(default_factory=dict, max_length=32)

    @field_validator("evidence_ref")
    @classmethod
    def valid_reference(cls, value: str | None) -> str | None:
        if value is not None and re.fullmatch(VALUE_PATTERN, value) is None:
            raise ValueError("Evidence reference must be a bounded metadata identifier")
        return value

    @field_validator("parameters")
    @classmethod
    def valid_parameters(cls, value: dict[str, ParameterConstraint]) -> dict[str, ParameterConstraint]:
        for name in value:
            capability_name(name)
        return value

    @model_validator(mode="after")
    def consistent(self) -> Capability:
        if self.status != "unknown" and self.evidence == "unknown":
            raise ValueError("Known capability status requires an evidence source")
        if self.evidence == "verified" and self.evidence_ref is None:
            raise ValueError("Verified capability requires an explicit evidence reference")
        if self.status != "supported" and self.parameters:
            raise ValueError("Only supported capabilities can declare parameter constraints")
        return self


class Requirement(_Record):
    minimum_evidence: MinimumEvidence = "configured"
    parameters: dict[str, Scalar] = Field(default_factory=dict, max_length=32)

    @field_validator("parameters")
    @classmethod
    def valid_parameters(cls, value: dict[str, Scalar]) -> dict[str, Scalar]:
        for name, item in value.items():
            capability_name(name)
            _scalar(item)
        return value


class RequirementInput(TypedDict, total=False):
    minimum_evidence: MinimumEvidence
    parameters: dict[str, Scalar]


class Requirements(_Record):
    required: dict[str, Requirement] = Field(default_factory=dict, max_length=64)
    optional: dict[str, Requirement] = Field(default_factory=dict, max_length=64)

    @field_validator("required", "optional")
    @classmethod
    def valid_names(cls, value: dict[str, Requirement]) -> dict[str, Requirement]:
        for name in value:
            capability_name(name)
        return value

    @model_validator(mode="after")
    def no_overlap(self) -> Requirements:
        if self.required.keys() & self.optional.keys():
            raise ValueError("Capability cannot be both required and optional")
        return self


@dataclass(frozen=True)
class Layer:
    scope: Scope
    capabilities: Mapping[str, Capability]


def _claims(name: str, layers: Sequence[Layer]) -> list[tuple[Scope, Capability]]:
    return [(layer.scope, layer.capabilities[name]) for layer in layers if name in layer.capabilities]


def describe_capabilities(layers: Sequence[Layer]) -> dict[str, Any]:
    """Preserve scoped evidence; a positive claim never overrides a denial."""
    names = set(KNOWN_CAPABILITIES).union(*(layer.capabilities.keys() for layer in layers))
    result: dict[str, Any] = {}
    for name in sorted(names):
        claims = _claims(name, layers)
        status: CapabilityStatus = "unknown"
        if any(cap.status == "unsupported" for _, cap in claims):
            status = "unsupported"
        elif claims and all(cap.status == "supported" for _, cap in claims):
            status = "supported"
        evidence = min((cap.evidence for _, cap in claims), key=lambda source: _RANK[source], default="unknown")
        parameters: dict[str, list[dict[str, Any]]] = {}
        for _, cap in claims:
            for key, constraint in cap.parameters.items():
                parameters.setdefault(key, []).append(constraint.model_dump(exclude_none=True))
        result[name] = {
            "status": status,
            "evidence": evidence,
            "sources": [
                {"scope": scope, "evidence": cap.evidence, "status": cap.status, "evidence_ref": cap.evidence_ref}
                for scope, cap in claims
            ],
            "parameters": parameters,
        }
    return result


def match_capabilities(layers: Sequence[Layer], requirements: Requirements) -> dict[str, Any]:
    catalog = describe_capabilities(layers)

    def match(name: str, requirement: Requirement) -> dict[str, str]:
        capability = catalog.get(name)
        if capability is None or capability["status"] == "unknown":
            return {"status": "unavailable", "reason": "unknown"}
        if capability["status"] == "unsupported":
            return {"status": "unavailable", "reason": "unsupported"}
        if _RANK[capability["evidence"]] < _RANK[requirement.minimum_evidence]:
            return {"status": "unavailable", "reason": "insufficient_evidence"}
        for parameter, value in requirement.parameters.items():
            constraints = [cap.parameters[parameter] for _, cap in _claims(name, layers) if parameter in cap.parameters]
            if not constraints:
                return {"status": "unavailable", "reason": "unknown_parameter"}
            if not all(constraint.accepts(value) for constraint in constraints):
                return {"status": "unavailable", "reason": "parameter_mismatch"}
        return {"status": "eligible", "evidence": capability["evidence"]}

    required = {name: match(name, requirement) for name, requirement in requirements.required.items()}
    optional = {name: match(name, requirement) for name, requirement in requirements.optional.items()}
    return {
        "eligible": all(result["status"] == "eligible" for result in required.values()),
        "required": required,
        "optional": optional,
        "degraded": [name for name, result in optional.items() if result["status"] == "unavailable"],
    }


def operation_layer(operation: str, *, write: bool = False, stream: bool = False) -> Layer:
    """Application limitations override configured backend capability claims."""
    unavailable = {"session_resume", "shell_execution"}
    if operation == "ask":
        unavailable.update({"tool_calling", "parallel_tool_calls", "vision", "structured_output"})
        if not stream:
            unavailable.add("streaming")
    if operation != "delegate" or not write:
        unavailable.add("workspace_write")
    return Layer(
        "adapter",
        {
            name: Capability(status="unsupported", evidence="verified", evidence_ref="native-operation-contract-v1")
            for name in unavailable
        },
    )


REQUIREMENTS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "maxProperties": 64,
    "propertyNames": {"pattern": "^" + NAME_PATTERN + "$"},
    "additionalProperties": {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "minimum_evidence": {"type": "string", "enum": ["configured", "backend_reported", "verified"]},
            "parameters": {
                "type": "object",
                "maxProperties": 32,
                "propertyNames": {"pattern": "^" + NAME_PATTERN + "$"},
                "additionalProperties": {
                    "anyOf": [
                        {"type": "string", "pattern": "^" + VALUE_PATTERN + "$"},
                        {"type": "boolean"},
                        {"type": "integer", "minimum": -(2**63), "maximum": 2**63 - 1},
                        {"type": "number"},
                    ]
                },
            },
        },
    },
}
