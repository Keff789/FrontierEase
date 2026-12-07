"""Task-scoped observations of deadlines enforced by this process."""

from __future__ import annotations

import math
import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
from typing import Literal

from .cli_diagnostics import CLIObservation

TimeoutSource = Literal["api", "opencode_relay", "acp", "task"]
TimeoutPhase = Literal["connect", "initialization", "read", "inactivity", "first_token", "task"]


@dataclass(frozen=True)
class TimeoutObservation:
    source: TimeoutSource
    phase: TimeoutPhase
    limit_seconds: float
    elapsed_ms: float

    def __post_init__(self) -> None:
        if self.source not in ("api", "opencode_relay", "acp", "task") or self.phase not in (
            "connect",
            "initialization",
            "read",
            "inactivity",
            "first_token",
            "task",
        ):
            raise ValueError("Invalid timeout classification")
        if type(self.limit_seconds) not in (int, float) or not 0 < self.limit_seconds <= 3600:
            raise ValueError("Invalid timeout limit")
        if type(self.elapsed_ms) not in (float, int) or not math.isfinite(self.elapsed_ms) or self.elapsed_ms < 0:
            raise ValueError("Invalid elapsed time")


@dataclass
class TimeoutCapture:
    started: float
    events: list[TimeoutObservation]
    omitted: int = 0
    cli_events: list[CLIObservation] = field(default_factory=list)
    cli_omitted: int = 0
    http_attempts: int = 0
    http_headers: int = 0
    http_completed: int = 0


_active: ContextVar[TimeoutCapture | None] = ContextVar("timeout_observations", default=None)


@contextmanager
def capture_timeouts() -> Iterator[TimeoutCapture]:
    capture = TimeoutCapture(time.monotonic(), [])
    token = _active.set(capture)
    try:
        yield capture
    finally:
        _active.reset(token)


def record_timeout(source: TimeoutSource, phase: TimeoutPhase, limit_seconds: float) -> None:
    """Record the timer that fired, including during calls a CLI later retries."""
    capture = _active.get()
    if capture is None:
        return
    event = TimeoutObservation(source, phase, limit_seconds, (time.monotonic() - capture.started) * 1000)
    if len(capture.events) < 128:
        capture.events.append(event)
    else:
        capture.omitted += 1


def record_cli(observation: CLIObservation) -> None:
    """Retain bounded sanitized process observations in the current task context."""
    capture = _active.get()
    if capture is None:
        return
    if not isinstance(observation, CLIObservation):
        raise TypeError("observation must be CLIObservation")
    checked = CLIObservation(**asdict(observation))
    if len(capture.cli_events) < 128:
        capture.cli_events.append(checked)
    else:
        capture.cli_omitted += 1


def record_inference_http(phase: Literal["attempt", "headers", "completed"]) -> None:
    """Count local request milestones without accepting request metadata."""
    if phase not in ("attempt", "headers", "completed"):
        raise ValueError("Invalid HTTP observation phase")
    capture = _active.get()
    if capture is None:
        return
    if phase == "attempt":
        capture.http_attempts += 1
    elif phase == "headers":
        capture.http_headers += 1
    else:
        capture.http_completed += 1
