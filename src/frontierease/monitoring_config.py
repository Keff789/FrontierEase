"""Explicit, optional Prometheus mappings; no provider-specific behavior."""

from __future__ import annotations

import re

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .measurements import MetricSample, SemanticType

_PROMETHEUS_NAME = re.compile(r"[A-Za-z_:][A-Za-z0-9_:]{0,127}\Z")
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z")
_LABEL = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}\Z")


class PrometheusMapping(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    source_metric: str = Field(repr=False)
    metric: str
    unit: str
    semantics: str
    semantic_type: SemanticType = "gauge"
    labels: dict[str, str] = Field(default_factory=dict, repr=False)
    scope_id: str | None = None
    scale: float = Field(default=1.0, gt=0, allow_inf_nan=False)
    min_value: float | None = Field(default=None, allow_inf_nan=False)
    max_value: float | None = Field(default=None, allow_inf_nan=False)
    aggregation: str = "single"

    @field_validator("source_metric")
    @classmethod
    def valid_source(cls, value: str) -> str:
        if not _PROMETHEUS_NAME.fullmatch(value):
            raise ValueError("Invalid Prometheus metric name")
        return value

    @field_validator("labels")
    @classmethod
    def valid_labels(cls, value: dict[str, str]) -> dict[str, str]:
        if len(value) > 16 or any(
            not _LABEL.fullmatch(key) or len(item) > 256 or any(ord(char) < 32 or ord(char) > 126 for char in item)
            for key, item in value.items()
        ):
            raise ValueError("Invalid fixed label selector")
        return value

    @model_validator(mode="after")
    def valid_mapping(self) -> PrometheusMapping:
        if self.aggregation not in {"single", "sum"}:
            raise ValueError("Unknown aggregation")
        if self.min_value is not None and self.max_value is not None and self.min_value > self.max_value:
            raise ValueError("Invalid measurement bounds")
        MetricSample(
            self.metric,
            None,
            self.unit,
            "monitoring",
            "configured_source",
            "server",
            self.semantic_type,
            self.semantics,
            "1970-01-01T00:00:00+00:00",
            scope_id=self.scope_id,
            quality="missing",
        )
        return self


class PrometheusCollectorConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    enabled: bool = False
    endpoint: str
    path: str = Field(repr=False)
    source_id: str
    mappings: list[PrometheusMapping] = Field(min_length=1, max_length=64)
    timeout_seconds: float = Field(default=10.0, gt=0, le=120, allow_inf_nan=False)
    max_age_seconds: float = Field(default=60.0, gt=0, le=3600, allow_inf_nan=False)
    max_response_bytes: int = Field(default=262_144, ge=1024, le=1_048_576)

    @field_validator("endpoint", "source_id")
    @classmethod
    def valid_id(cls, value: str) -> str:
        if not _IDENTIFIER.fullmatch(value):
            raise ValueError("Invalid monitoring registry identifier")
        return value

    @field_validator("path")
    @classmethod
    def valid_path(cls, value: str) -> str:
        if (
            not re.fullmatch(r"/[A-Za-z0-9._~/-]{0,255}", value)
            or value.startswith("//")
            or any(part in {".", ".."} for part in value.split("/"))
        ):
            raise ValueError("Monitoring requires one explicit same-origin absolute path")
        return value

    @model_validator(mode="after")
    def distinct_outputs(self) -> PrometheusCollectorConfig:
        keys = {(item.metric, item.scope_id) for item in self.mappings}
        if len(keys) != len(self.mappings):
            raise ValueError("Duplicate monitoring output series")
        return self
