"""Parse Claude Code OTLP log exports and result JSON into canonical usage events."""

from __future__ import annotations

from typing import Any

from .events import UsageEvent
from .otlp import count, log_records, number

_KEEP = frozenset(
    {
        "event.name",
        "session.id",
        "prompt.id",
        "request_id",
        "model",
        "input_tokens",
        "output_tokens",
        "cache_read_tokens",
        "cache_creation_tokens",
        "cost_usd",
        "duration_ms",
        "ttft_ms",
        "speed",
    }
)


def parse_claude_otlp_logs(payload: dict[str, Any] | list[Any]) -> list[UsageEvent]:
    """Build request-scope events from ``api_request`` log records; all other events are ignored."""
    events: list[UsageEvent] = []
    for record in log_records(payload, _KEEP):
        if record.get("event.name") != "api_request":
            continue
        cost = number(record.get("cost_usd"))
        speed = record.get("speed")
        attributes = {"speed": speed} if speed is not None else {}
        events.append(
            UsageEvent(
                source="claude_otel",
                caller="claude_code",
                role="caller",
                scope="request",
                session_id=record.get("session.id"),
                prompt_id=record.get("prompt.id"),
                request_id=record.get("request_id"),
                model=record.get("model"),
                timestamp=record.get("_time"),
                input_tokens=count(record.get("input_tokens")),
                cache_read_tokens=count(record.get("cache_read_tokens")),
                cache_write_tokens=count(record.get("cache_creation_tokens")),
                output_tokens=count(record.get("output_tokens")),
                ttft_ms=number(record.get("ttft_ms")),
                duration_ms=number(record.get("duration_ms")),
                cost_usd=cost,
                cost_kind="client_estimate" if cost is not None else "unknown",
                attributes=attributes,
            )
        )
    return events


def parse_claude_result(obj: Any, project_id: str | None = None) -> list[UsageEvent]:
    """Build one turn-scope event from a Claude Code result object; ``[]`` without a usage block."""
    if not isinstance(obj, dict):
        return []
    usage = obj.get("usage")
    if not isinstance(usage, dict):
        return []
    details = usage.get("output_tokens_details")
    cost = number(obj.get("total_cost_usd"))
    model_usage = obj.get("modelUsage")
    model = next(iter(model_usage)) if isinstance(model_usage, dict) and len(model_usage) == 1 else None
    return [
        UsageEvent(
            source="claude_json",
            caller="claude_code",
            role="caller",
            scope="turn",
            session_id=obj.get("session_id"),
            project_id=project_id,
            model=model,
            input_tokens=count(usage.get("input_tokens")),
            cache_read_tokens=count(usage.get("cache_read_input_tokens")),
            cache_write_tokens=count(usage.get("cache_creation_input_tokens")),
            output_tokens=count(usage.get("output_tokens")),
            reasoning_tokens=count(details.get("thinking_tokens")) if isinstance(details, dict) else None,
            duration_ms=number(obj.get("duration_api_ms")),
            cost_usd=cost,
            cost_kind="client_estimate" if cost is not None else "unknown",
        )
    ]
