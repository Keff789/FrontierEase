"""Parse Codex OTLP log exports and exec JSONL into canonical usage events."""

from __future__ import annotations

import json
from collections.abc import Iterable
from typing import Any

from .events import UsageEvent
from .otlp import count, log_records

_KEEP = frozenset(
    {
        "event.name",
        "event.kind",
        "input_token_count",
        "output_token_count",
        "cached_token_count",
        "cache_write_token_count",
        "reasoning_token_count",
        "conversation.id",
        "model",
    }
)


def _uncached(input_value: Any, cached_value: Any) -> int | None:
    """Uncached input: provider input already includes cached; unknown or negative stays None."""
    total = count(input_value)
    cached = count(cached_value)
    if total is None or cached is None or total < cached:
        return None
    return total - cached


def parse_codex_otlp_logs(payload: dict[str, Any] | list[Any]) -> list[UsageEvent]:
    """Build request-scope events from ``codex.sse_event``/``response.completed`` records."""
    events: list[UsageEvent] = []
    for record in log_records(payload, _KEEP):
        if record.get("event.name") != "codex.sse_event":
            continue
        if record.get("event.kind") != "response.completed":
            continue
        input_count = count(record.get("input_token_count"))
        output_count = count(record.get("output_token_count"))
        if input_count is None and output_count is None:
            continue
        events.append(
            UsageEvent(
                source="codex_otel",
                caller="codex",
                role="caller",
                scope="request",
                session_id=record.get("conversation.id"),
                request_id=None,
                model=record.get("model"),
                timestamp=record.get("_time"),
                input_tokens=_uncached(record.get("input_token_count"), record.get("cached_token_count")),
                cache_read_tokens=count(record.get("cached_token_count")),
                cache_write_tokens=count(record.get("cache_write_token_count")),
                output_tokens=output_count,
                reasoning_tokens=count(record.get("reasoning_token_count")),
            )
        )
    return events


def parse_codex_exec_jsonl(lines: Iterable[str], project_id: str | None = None) -> list[UsageEvent]:
    """Build turn-scope events from ``turn.completed`` lines; thread id comes from ``thread.started``."""
    events: list[UsageEvent] = []
    thread_id: str | None = None
    turns = 0
    for line in lines:
        try:
            obj = json.loads(line)
        except (TypeError, ValueError):
            continue
        if not isinstance(obj, dict):
            continue
        kind = obj.get("type")
        if kind == "thread.started":
            candidate = obj.get("thread_id")
            thread_id = candidate if isinstance(candidate, str) else None
            continue
        if kind != "turn.completed":
            continue
        turns += 1
        usage = obj.get("usage")
        usage = usage if isinstance(usage, dict) else {}
        events.append(
            UsageEvent(
                source="codex_json",
                caller="codex",
                role="caller",
                scope="turn",
                session_id=thread_id,
                request_id=f"{thread_id}:turn{turns}",
                model=None,
                timestamp=None,
                project_id=project_id,
                input_tokens=_uncached(usage.get("input_tokens"), usage.get("cached_input_tokens")),
                cache_read_tokens=count(usage.get("cached_input_tokens")),
                cache_write_tokens=count(usage.get("cache_write_input_tokens")),
                output_tokens=count(usage.get("output_tokens")),
                reasoning_tokens=count(usage.get("reasoning_output_tokens")),
            )
        )
    return events
