"""Bounded observations of supervised CLI processes, never their transcript."""

from __future__ import annotations

import json
import math
import time
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Literal

from .errors import BackendError

CLI_BACKENDS = frozenset({"codex", "opencode"})
CLI_STAGES = frozenset({"agent", "version", "sandbox_probe"})
CLI_STOP_REASONS = frozenset(
    {
        "completed",
        "tool_event",
        "error_event",
        "exit_status",
        "protocol",
        "timeout",
        "cancelled",
        "output_limit",
        "spawn_error",
        "cleanup_timeout",
        "unsupported_version",
        "sandbox_unavailable",
        "unknown",
    }
)
CLI_AGENT_STATES = frozenset({"completion_reported", "failure_reported", "incomplete", "unobserved"})
CLI_EVENT_KINDS = frozenset(
    {
        "step_start",
        "step_finish",
        "text",
        "tool_use",
        "error",
        "turn.completed",
        "turn.failed",
        "item.completed",
        "thread.started",
        "other",
    }
)
CLI_FINISH_KINDS = frozenset(
    {"stop", "tool-calls", "length", "content-filter", "error", "turn.completed", "turn.failed", "other"}
)
CLI_TOOL_STATES = frozenset({"completed", "error", "running", "pending", "other"})
CLI_STDERR_SHAPES = frozenset({"empty", "text", "json", "mixed", "unavailable"})
MAX_COUNTER = 2**31 - 1
MAX_LINE_BYTES = 2 * 1024 * 1024
Counts = tuple[tuple[str, int], ...]


def _counts(value: object, allowed: frozenset[str]) -> Counts:
    if not isinstance(value, (tuple, list)):
        raise ValueError("Invalid CLI counter dimensions")
    result: dict[str, int] = {}
    for pair in value:
        if not isinstance(pair, (tuple, list)) or len(pair) != 2:
            raise ValueError("Invalid CLI counter dimensions")
        key, count = pair
        if (
            not isinstance(key, str)
            or key not in allowed
            or key in result
            or type(count) is not int
            or not 0 <= count <= MAX_COUNTER
        ):
            raise ValueError("Invalid CLI counter dimensions")
        result[key] = count
    return tuple(sorted(result.items()))


@dataclass(frozen=True)
class CLIObservation:
    backend: str
    stage: str
    return_code: int | None
    termination_signal: int | None
    stop_reason: str
    agent_state: str
    event_counts: Counts = ()
    finish_counts: Counts = ()
    tool_state_counts: Counts = ()
    stdout_bytes: int = 0
    stderr_bytes: int = 0
    stdout_lines: int = 0
    stderr_lines: int = 0
    malformed_lines: int = 0
    stderr_shape: str = "unavailable"
    output_complete: bool = False
    cleanup_requested: bool = False
    elapsed_ms: float = 0.0

    def __post_init__(self) -> None:
        for value, allowed in (
            (self.backend, CLI_BACKENDS),
            (self.stage, CLI_STAGES),
            (self.stop_reason, CLI_STOP_REASONS),
            (self.agent_state, CLI_AGENT_STATES),
            (self.stderr_shape, CLI_STDERR_SHAPES),
        ):
            if not isinstance(value, str) or value not in allowed:
                raise ValueError("Invalid CLI observation enum")
        if self.return_code is not None and (type(self.return_code) is not int or not -255 <= self.return_code <= 255):
            raise ValueError("Invalid CLI return code")
        if self.termination_signal is not None and (
            type(self.termination_signal) is not int or not 1 <= self.termination_signal <= 255
        ):
            raise ValueError("Invalid CLI signal")
        expected_signal = -self.return_code if self.return_code is not None and self.return_code < 0 else None
        if self.termination_signal != expected_signal:
            raise ValueError("CLI signal does not match observed process return code")
        for counter_value in (
            self.stdout_bytes,
            self.stderr_bytes,
            self.stdout_lines,
            self.stderr_lines,
            self.malformed_lines,
        ):
            if type(counter_value) is not int or not 0 <= counter_value <= MAX_COUNTER:
                raise ValueError("Invalid CLI observation counter")
        if type(self.output_complete) is not bool or type(self.cleanup_requested) is not bool:
            raise ValueError("Invalid CLI observation flag")
        if (
            type(self.elapsed_ms) not in (int, float)
            or not 0 <= self.elapsed_ms <= 1e12
            or not math.isfinite(self.elapsed_ms)
        ):
            raise ValueError("Invalid CLI observation elapsed time")
        for name, allowed in (
            ("event_counts", CLI_EVENT_KINDS),
            ("finish_counts", CLI_FINISH_KINDS),
            ("tool_state_counts", CLI_TOOL_STATES),
        ):
            object.__setattr__(self, name, _counts(getattr(self, name), allowed))


class CLIStreamCapture:
    """Count bounded pipe data incrementally, retaining only an unfinished line."""

    def __init__(self, backend: str, stage: str) -> None:
        self.backend, self.stage = backend, stage
        self.started = time.monotonic()
        self.return_code: int | None = None
        self.cleanup_requested = False
        self._bytes = {"stdout": 0, "stderr": 0}
        self._lines = {"stdout": 0, "stderr": 0}
        self._buffers = {"stdout": bytearray(), "stderr": bytearray()}
        self._overlong = {"stdout": False, "stderr": False}
        self._seen: set[str] = set()
        self._eof: set[str] = set()
        self._events: Counter[str] = Counter()
        self._finishes: Counter[str] = Counter()
        self._tools: Counter[str] = Counter()
        self._stderr_json = self._stderr_text = self._malformed = 0

    def _line(self, stream: str, line: bytes, *, overlong: bool = False) -> None:
        self._lines[stream] += 1
        if stream == "stdout" and self.stage != "agent":
            return  # Version/probe output is not the native agent event protocol.
        try:
            event = json.loads(line) if not overlong else None
        except (ValueError, RecursionError, UnicodeDecodeError):
            event = None
        if stream == "stderr":
            if isinstance(event, (dict, list)):
                self._stderr_json += 1
            else:
                self._stderr_text += 1
            return
        if not isinstance(event, dict):
            self._malformed += 1
            return
        kind = event.get("type")
        kind = kind if isinstance(kind, str) and kind in CLI_EVENT_KINDS else "other"
        self._events[kind] += 1
        if kind in ("turn.completed", "turn.failed"):
            self._finishes[kind] += 1
        part = event.get("part")
        if not isinstance(part, dict):
            return
        if kind == "step_finish":
            reason = part.get("reason")
            reason = reason if isinstance(reason, str) and reason in CLI_FINISH_KINDS else "other"
            self._finishes[reason] += 1
        elif kind == "tool_use":
            state = part.get("state")
            status = state.get("status") if isinstance(state, dict) else None
            status = status if isinstance(status, str) and status in CLI_TOOL_STATES else "other"
            self._tools[status] += 1

    def feed(self, stream: Literal["stdout", "stderr"], chunk: bytes) -> None:
        self._seen.add(stream)
        self._bytes[stream] += len(chunk)
        for index, part in enumerate(chunk.split(b"\n")):
            if index:
                self._line(stream, bytes(self._buffers[stream]), overlong=self._overlong[stream])
                self._buffers[stream].clear()
                self._overlong[stream] = False
            if not self._overlong[stream]:
                if len(self._buffers[stream]) + len(part) > MAX_LINE_BYTES:
                    self._buffers[stream].clear()
                    self._overlong[stream] = True
                else:
                    self._buffers[stream].extend(part)

    def eof(self, stream: Literal["stdout", "stderr"]) -> None:
        self._seen.add(stream)
        self._eof.add(stream)

    def result(self, code: int, stdout: str, stderr: str) -> None:
        self.return_code = code
        # Supports deterministic executor fixtures without replacing real pipe
        # byte counts when the actual process supervisor has already fed them.
        for stream, value in (("stdout", stdout), ("stderr", stderr)):
            if stream not in self._seen:
                self.feed(stream, value.encode("utf-8"))  # type: ignore[arg-type]
                self.eof(stream)  # type: ignore[arg-type]

    def snapshot(self, stop_reason: str) -> CLIObservation:
        for stream in ("stdout", "stderr"):
            if self._buffers[stream] or self._overlong[stream]:
                self._line(stream, bytes(self._buffers[stream]), overlong=self._overlong[stream])
                self._buffers[stream].clear()
                self._overlong[stream] = False
        if self._finishes["stop"] or self._finishes["turn.completed"]:
            state = "completion_reported"
        elif self._events["error"] or self._events["turn.failed"]:
            state = "failure_reported"
        else:
            state = "incomplete" if self._events else "unobserved"
        shape = (
            "unavailable"
            if "stderr" not in self._seen
            else (
                "mixed"
                if self._stderr_json and self._stderr_text
                else "json"
                if self._stderr_json
                else "text"
                if self._stderr_text
                else "empty"
            )
        )
        code = self.return_code if self.return_code is None or -255 <= self.return_code <= 255 else None
        return CLIObservation(
            backend=self.backend,
            stage=self.stage,
            return_code=code,
            termination_signal=-code if code is not None and code < 0 else None,
            stop_reason=stop_reason,
            agent_state=state,
            event_counts=tuple(self._events.items()),
            finish_counts=tuple(self._finishes.items()),
            tool_state_counts=tuple(self._tools.items()),
            stdout_bytes=self._bytes["stdout"],
            stderr_bytes=self._bytes["stderr"],
            stdout_lines=self._lines["stdout"],
            stderr_lines=self._lines["stderr"],
            malformed_lines=self._malformed,
            stderr_shape=shape,
            output_complete=len(self._eof) == 2,
            cleanup_requested=self.cleanup_requested,
            elapsed_ms=(time.monotonic() - self.started) * 1000,
        )


@contextmanager
def observe_cli(backend: str, stage: str) -> Iterator[CLIStreamCapture]:
    """Emit one observation into the existing task capture, including aborts."""
    from .diagnostics import record_cli

    capture = CLIStreamCapture(backend, stage)
    reason = "completed"
    try:
        yield capture
    except BaseException as exc:
        if isinstance(exc, BackendError):
            reason = exc.failure_source or {
                "timeout": "timeout",
                "cli_output_limit": "output_limit",
                "backend_unavailable": "spawn_error",
                "cli_cleanup_timeout": "cleanup_timeout",
                "unsupported_cli_version": "unsupported_version",
                "sandbox_unavailable": "sandbox_unavailable",
            }.get(exc.code, "unknown")
        else:
            import asyncio

            reason = "cancelled" if isinstance(exc, asyncio.CancelledError) else "unknown"
        raise
    finally:
        record_cli(capture.snapshot(reason))
