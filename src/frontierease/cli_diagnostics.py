"""Bounded observations of supervised CLI processes, never their transcript."""

from __future__ import annotations

import json
import math
import re
import time
from collections import Counter, deque
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Literal

from .debug_trace import write_tool_trace
from .errors import BackendError

CLI_BACKENDS = frozenset({"codex", "opencode", "pi"})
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
# "ran" is pi's shape: a call that started, with a tool detail (path or first command word) instead of a category.
CLI_TOOL_EVENT_STATES = CLI_TOOL_STATES | {"recovered", "ran"}
CLI_STDERR_SHAPES = frozenset({"empty", "text", "json", "mixed", "unavailable"})
MAX_COUNTER = 2**31 - 1
MAX_LINE_BYTES = 2 * 1024 * 1024
MAX_RECENT_TOOLS = 32
MAX_TOOL_DETAIL = 512
TOOL_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]{0,63}")
TOOL_ERROR_PATTERNS = {
    name: re.compile(pattern, re.IGNORECASE)
    for name, pattern in (
        ("read_before_write", r"\bmust read (?:the )?file\b|\bread[- ]before[- ]writ(?:e|ing)\b"),
        ("file_not_found", r"\b(?:file not found|no such file or directory|enoent)\b"),
        (
            "permission",
            r"\b(?:permission denied|access denied|not permitted|eacces|eperm)\b"
            r"|rule which prevents you from using|unavailable tool",
        ),
        (
            "invalid_arguments",
            r"\b(?:invalid (?:tool )?(?:arguments?|parameters?|input)|validation error|schema mismatch)\b",
        ),
        ("edit_mismatch", r"\b(?:old[_ ]?(?:string|text)|(?:exact )?match(?:ing text)? not found|edit mismatch)\b"),
        ("timeout", r"\b(?:timed? out|timeout|etimedout|deadline exceeded)\b"),
    )
}
TOOL_ERROR_CATEGORIES = frozenset(TOOL_ERROR_PATTERNS) | {"other"}
ITEM_TOOL_TYPES = frozenset({"command_execution", "file_change", "mcp_tool_call", "web_search", "collab_tool_call"})
Counts = tuple[tuple[str, int], ...]
ToolEvent = tuple[str | None, str, str | None]


def _tool_name(value: object) -> str | None:
    return value if isinstance(value, str) and TOOL_IDENTIFIER.fullmatch(value) else None


def tool_error_category(error: str | None) -> str | None:
    if not error:
        return None
    return next((name for name, pattern in TOOL_ERROR_PATTERNS.items() if pattern.search(error)), "other")


def _validate_recent_tools(value: object) -> tuple[ToolEvent, ...] | None:
    if value is None:
        return None
    if not isinstance(value, (tuple, list)) or len(value) > MAX_RECENT_TOOLS:
        raise ValueError("Invalid recent CLI tools")
    events: list[ToolEvent] = []
    for event in value:
        if not isinstance(event, (tuple, list)) or len(event) != 3:
            raise ValueError("Invalid recent CLI tool")
        tool, status, category = event
        if (
            (tool is not None and _tool_name(tool) is None)
            or not isinstance(status, str)
            or status not in CLI_TOOL_EVENT_STATES
        ):
            raise ValueError("Invalid recent CLI tool")
        if status == "ran":
            # The third field carries a sanitized tool detail, not an error category.
            if (
                not isinstance(category, str)
                or len(category) > MAX_TOOL_DETAIL
                or any(ord(char) < 32 or ord(char) == 127 for char in category)
            ):
                raise ValueError("Invalid recent CLI tool")
        elif category is not None and (not isinstance(category, str) or category not in TOOL_ERROR_CATEGORIES):
            raise ValueError("Invalid recent CLI tool")
        events.append((tool, status, category))
    return tuple(events)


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
    recent_tools: tuple[ToolEvent, ...] | None = None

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
        object.__setattr__(self, "recent_tools", _validate_recent_tools(self.recent_tools))


class CLIStreamCapture:
    """Count bounded pipe data incrementally and retain a short sanitized tool history."""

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
        self._recent_tools: deque[ToolEvent] = deque(maxlen=MAX_RECENT_TOOLS)
        self._stderr_json = self._stderr_text = self._malformed = 0

    def _tool_event(
        self,
        name: object,
        raw_status: object,
        raw_error: object,
        raw_inputs: object,
        raw_path: object = None,
        *,
        count: bool = True,
    ) -> None:
        tool = _tool_name(name)
        status = raw_status if isinstance(raw_status, str) and raw_status in CLI_TOOL_STATES else "other"
        error = raw_error if status == "error" and isinstance(raw_error, str) else None
        category = tool_error_category(error)
        if tool is not None and status == "completed":
            # A successful retry resolves earlier read-before-write errors for this tool.
            for index, event in enumerate(self._recent_tools):
                if event == (tool, "error", "read_before_write"):
                    self._recent_tools[index] = (tool, "recovered", "read_before_write")
        if count:
            self._tools[status] += 1
        self._recent_tools.append((tool, status, category))
        inputs = raw_inputs if isinstance(raw_inputs, dict) else None
        if raw_path is None and inputs is not None:
            raw_path = next(
                (inputs[key] for key in ("filePath", "file_path", "path") if isinstance(inputs.get(key), str)), None
            )
        write_tool_trace(tool, status, error, inputs, raw_path if isinstance(raw_path, str) else None)

    def _item_tool_event(self, item: dict[str, Any], *, final: bool) -> None:
        kind = item.get("type")
        if not isinstance(kind, str) or kind not in ITEM_TOOL_TYPES:
            return
        status = item.get("status")
        if status == "failed":
            status = "error"
        elif status == "in_progress":
            status = "running"
        error = item.get("error")
        changes = item.get("changes")
        path = None
        if isinstance(changes, list) and changes and isinstance(changes[0], dict):
            path = changes[0].get("path")
        self._tool_event(
            item.get("tool") if kind == "mcp_tool_call" else kind,
            status,
            error.get("message") if isinstance(error, dict) else error,
            item.get("arguments"),
            path,
            count=final,  # started/updated events show progress; only the completed event counts the call
        )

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
        if kind in ("item.started", "item.updated", "item.completed") and isinstance(event.get("item"), dict):
            self._item_tool_event(event["item"], final=kind == "item.completed")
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
            state = state if isinstance(state, dict) else {}
            self._tool_event(part.get("tool"), state.get("status"), state.get("error"), state.get("input"))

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

    def record_pi_tools(self, calls: Iterable[tuple[str, str]]) -> None:
        """Record pi tool calls (name, detail) seen by the stream filter, as started-with-detail events."""
        for name, detail in calls:
            text = detail if isinstance(detail, str) else ""
            text = "".join(char for char in text if 32 <= ord(char) != 127)[:MAX_TOOL_DETAIL]
            self._recent_tools.append((_tool_name(name), "ran", text))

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
                else "json" if self._stderr_json else "text" if self._stderr_text else "empty"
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
            recent_tools=tuple(self._recent_tools) if self.stage == "agent" else None,
        )


@contextmanager
def observe_cli(
    backend: str,
    stage: str,
    *,
    recent_tools: Callable[[], Iterable[tuple[str, str]]] | None = None,
) -> Iterator[CLIStreamCapture]:
    """Emit one observation into the existing task capture, including aborts.

    ``recent_tools`` is polled once at exit: pi tracks its tool calls in the stream filter rather than in the
    event protocol the capture parses, so timeout and cancellation observations still carry them.
    """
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
        if recent_tools is not None:
            capture.record_pi_tools(recent_tools())
        record_cli(capture.snapshot(reason))
