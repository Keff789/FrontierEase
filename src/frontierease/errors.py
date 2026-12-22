from __future__ import annotations

import re
from typing import Any, TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from .telemetry import TaskMetrics

CLIFailureSource = Literal["tool_event", "error_event", "exit_status", "protocol"]


class BackendError(Exception):
    """Stable public error code. Provider or subprocess text must stay private."""

    def __init__(
        self,
        code: str,
        *,
        metrics: TaskMetrics | None = None,
        failure_source: CLIFailureSource | None = None,
        agent_version: str | None = None,
        session_id: str | None = None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        if metrics is not None:
            from .telemetry import TaskMetrics

            if not isinstance(metrics, TaskMetrics):
                raise TypeError("metrics must be TaskMetrics or None")
        if failure_source is not None and failure_source not in {
            "tool_event",
            "error_event",
            "exit_status",
            "protocol",
        }:
            raise ValueError("Invalid CLI failure source")
        if agent_version is not None and not re.fullmatch(r"[0-9]{1,6}\.[0-9]{1,6}\.[0-9]{1,6}", agent_version):
            raise ValueError("Invalid verified CLI version")
        self.code = code if re.fullmatch(r"[a-z][a-z0-9_]{0,63}", code) else "backend_error"
        self.metrics = metrics
        self.failure_source = failure_source
        self.agent_version = agent_version
        # Continuable native session, set only for failures a resumed session can finish (output_limit).
        self.session_id = session_id
        # Structured reason (tool names, categories, exit code); never provider or subprocess text, except for the
        # masked words of an ACP agent that did not start (see acp_runtime).
        self.detail = detail
        super().__init__(self.code)
