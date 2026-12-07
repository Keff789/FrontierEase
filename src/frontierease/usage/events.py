"""Canonical usage event contract shared by ingestion, the ledger and reports.

Token categories are normalized to non-overlapping parts so sums never double count:

* ``input_tokens``: uncached input (provider fields that already include cached input are reduced by it).
* ``cache_read_tokens`` / ``cache_write_tokens``: cached input read and written.
* ``output_tokens``: all generated tokens including reasoning; ``reasoning_tokens`` is the informational subset.

Unknown stays ``None``; it is never coerced to zero. No prompts, source code, reasoning text or credentials
are ever stored.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import Any, Literal

Caller = Literal["claude_code", "codex", "other"]
Role = Literal["caller", "worker"]
Source = Literal["claude_otel", "codex_otel", "claude_json", "codex_json", "frontierease_task"]
CostKind = Literal["metered", "client_estimate", "api_equivalent", "subscription", "electricity", "unknown"]

TOKEN_FIELDS = ("input_tokens", "cache_read_tokens", "cache_write_tokens", "output_tokens", "reasoning_tokens")


@dataclass(frozen=True)
class UsageEvent:
    """One model request (or one aggregate turn when ``scope`` is ``turn``/``session``)."""

    source: Source
    caller: Caller
    role: Role
    session_id: str | None = None
    request_id: str | None = None  # provider/client request identity; the natural dedupe key when present
    model: str | None = None
    timestamp: str | None = None  # ISO-8601 UTC
    scope: Literal["request", "turn", "session"] = "request"
    prompt_id: str | None = None
    workflow_id: str | None = None
    project_id: str | None = None
    task_id: str | None = None  # FrontierEase task for worker events
    reasoning_setting: str | None = None
    input_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_write_tokens: int | None = None
    output_tokens: int | None = None
    reasoning_tokens: int | None = None
    requests: int | None = 1
    ttft_ms: float | None = None
    duration_ms: float | None = None
    cost_usd: float | None = None  # as reported by the client, if any
    cost_kind: CostKind = "unknown"
    attributes: dict[str, Any] = field(default_factory=dict)  # allowlisted scalar metadata only

    def dedupe_key(self) -> str:
        """Stable identity: the same request seen twice (retries, restarts, re-ingest) collapses to one event."""
        natural = self.request_id or "|".join(
            str(part) for part in (self.session_id, self.prompt_id, self.timestamp, self.model, self.output_tokens)
        )
        return hashlib.sha256(f"{self.source}\0{self.scope}\0{natural}".encode()).hexdigest()
