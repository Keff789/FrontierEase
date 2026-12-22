"""pi coding agent as a sandboxed worker backend: private model config, fixed arguments, event parsing.

pi runs with a small system prompt and a handful of file tools, so a package costs far fewer worker tokens per
turn than agents with a large tool catalogue. It runs offline inside the same sandbox as the other CLI backends
and reaches only the one configured endpoint through the relay.
"""

from __future__ import annotations

import json
import re
from collections import deque
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from . import pytest_output
from .errors import BackendError
from .telemetry import TaskMetrics

SUPPORTED_PI_VERSION = "1.10.0"
PI_PROVIDER = "frontierease"
PI_CLI = Path("node_modules/@earendil-works/pi-coding-agent/dist/cli.js")
# No shell: the sandbox has no network and checks run server-side, like the other worker backends.
READ_TOOLS = ("read", "grep", "find", "ls")
WRITE_TOOLS = (*READ_TOOLS, "edit", "write")
_MUTATING = frozenset({"edit", "write"})
_THINKING = frozenset({"off", "minimal", "low", "medium", "high", "xhigh"})
_MAX = 2**63 - 1
PI_SESSION_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
# Tool calls kept for diagnostics: enough to see what a stuck or cancelled worker was doing, short enough to log.
MAX_PI_RECENT_TOOLS = 20
MAX_PI_TOOL_TEXT = 512


def pi_models_config(
    model_name: str,
    base_url: str,
    relay_port: int,
    *,
    context_window: int | None,
    max_output_tokens: int | None,
    reasoning: bool,
) -> dict[str, Any]:
    """`models.json` with exactly one provider and model, pointed at the in-sandbox relay."""
    definition: dict[str, Any] = {
        "id": model_name,
        "reasoning": reasoning,
        "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0},
    }
    if context_window:
        definition["contextWindow"] = context_window
    if max_output_tokens:
        definition["maxTokens"] = max_output_tokens
    return {
        "providers": {
            PI_PROVIDER: {
                "baseUrl": f"http://127.0.0.1:{relay_port}" + urlsplit(base_url).path,
                "api": "openai-completions",
                # A placeholder: the relay outside the sandbox adds the real credential, so neither pi nor a
                # shell command it runs can read it.
                "apiKey": "relay",
                "models": [definition],
            }
        }
    }


def pi_arguments(
    model_name: str,
    *,
    write: bool,
    thinking: str | None,
    shell: bool = False,
    context_files: bool = False,
    session_dir: Path | None = None,
    resume: str | None = None,
    mask_extension: Path | None = None,
) -> list[str]:
    """One-shot JSON run with file tools (and a shell if enabled) and no user, extension or network resources.

    Only an explicit `mask_extension` path is loaded despite `--no-extensions`; nothing else is discovered.
    """
    tools = (*(WRITE_TOOLS if write else READ_TOOLS), *(("bash",) if shell else ()))
    argv = [
        "--print", "--mode", "json", "--offline",
        "--provider", PI_PROVIDER, "--model", model_name,
        "--tools", ",".join(tools),
        "--no-extensions", "--no-skills", "--no-prompt-templates", "--no-themes", "--no-mcp", "--no-approve",
    ]  # fmt: skip
    if not context_files:
        argv.append("--no-context-files")
    if session_dir is None:
        argv.append("--no-session")
    else:
        argv += ["--session-dir", str(session_dir)]
        if resume is not None:
            argv += ["--session", resume]
    if thinking in _THINKING:
        argv += ["--thinking", thinking]
    if mask_extension is not None:
        argv += ["-e", str(mask_extension)]
    return argv


class PiStreamFilter:
    """Reduce pi's event stream to what the parser needs, as it arrives.

    pi repeats every message as streaming deltas, in `turn_end` and again in `agent_end`, and tool events carry
    whole file contents. Unfiltered, a normal package exceeds the bounded output capture.

    `recent_tools` keeps the last 20 tool calls as `(toolName, detail)` pairs for run diagnostics: the target
    path for file tools, the first word of the command for `bash`, and nothing else for other tools.
    """

    def __init__(self, stall_test_runs: int | None = None, known_failures: frozenset[str] = frozenset()) -> None:
        self._pending = b""
        # Stall detection (opt-in): consecutive shell test runs that showed nothing new. `known_failures` names
        # tests that failed before the worker started and are not its job.
        self.stall_test_runs = stall_test_runs
        self.known_failures = known_failures
        self.stalled: dict[str, Any] | None = None
        self._outcomes: dict[frozenset[str] | int, int] = {}
        self._best_failed: int | None = None
        self._streak = 0
        self.recent_tools: deque[tuple[str, str]] = deque(maxlen=MAX_PI_RECENT_TOOLS)

    def __call__(self, chunk: bytes) -> bytes:
        *lines, self._pending = (self._pending + chunk).split(b"\n")
        return b"".join(self._reduce(line) for line in lines)

    def flush(self) -> bytes:
        line, self._pending = self._pending, b""
        return self._reduce(line)

    def _reduce(self, line: bytes) -> bytes:
        if not line.strip():
            return b""
        try:
            event = json.loads(line)
        except ValueError:
            return line[:200] + b"\n"  # stays malformed for the parser, bounded
        if not isinstance(event, dict):
            return line[:200] + b"\n"
        kind = event.get("type")
        kept: dict[str, Any] | None = None
        message = event.get("message")
        if kind == "session":
            kept = {"type": kind, "id": event.get("id")}
        elif kind == "message_end" and isinstance(message, dict) and message.get("role") == "assistant":
            content = message.get("content")
            texts = [
                {"type": "text", "text": block.get("text")}
                for block in (content if isinstance(content, list) else [])
                if isinstance(block, dict) and block.get("type") == "text"
            ]
            reduced = {"role": "assistant", "content": texts, "usage": message.get("usage"),
                       "stopReason": message.get("stopReason")}
            kept = {"type": kind, "message": reduced}
        elif kind == "tool_execution_start":
            args = event.get("args")
            path = args.get("path") if isinstance(args, dict) else None
            self._record_tool(event.get("toolName"), args if isinstance(args, dict) else {}, path)
            kept = {"type": kind, "toolCallId": event.get("toolCallId"), "toolName": event.get("toolName"),
                    "args": {"path": path} if isinstance(path, str) else {}}
        elif kind == "tool_execution_end":
            kept = {"type": kind, "toolCallId": event.get("toolCallId"), "toolName": event.get("toolName"),
                    "isError": bool(event.get("isError"))}
            if event.get("toolName") == "bash":
                output = _tool_result_text(event.get("result"))
                tests = pytest_output.summary(output)
                if tests is not None:
                    kept["tests"] = tests
                    self._observe_tests(tests, pytest_output.failed_tests(output))
        elif kind == "agent_settled":
            kept = {"type": kind, "aborted": bool(event.get("aborted"))}
        return json.dumps(kept).encode("utf-8") + b"\n" if kept is not None else b""

    def _record_tool(self, name: object, args: dict[str, Any], path: object) -> None:
        """Remember a tool call as `(toolName, detail)`; detail never includes arguments or command tails."""
        if name == "bash":
            command = args.get("command")
            words = command.split() if isinstance(command, str) else []
            detail = words[0] if words else ""
        else:
            detail = path if isinstance(path, str) else ""
        self.recent_tools.append((str(name)[:MAX_PI_TOOL_TEXT], detail[:MAX_PI_TOOL_TEXT]))

    def _observe_tests(self, tests: dict[str, int], names: frozenset[str] | None) -> None:
        """Track progress across shell test runs; a streak of runs that show nothing new marks the worker stalled.

        A run shows nothing new when the same tests failed before, with at least as many passing tests, since the
        last clean run. Failure counts of different test selections say nothing about each other: after a clean run
        of its own tests, a worker may well run the whole suite and meet failures that were there all along.
        """
        if self.stall_test_runs is None or self.stalled is not None:
            return
        failed = tests["failed"]
        if names is not None:
            names -= self.known_failures
            failed = len(names)
        elif 0 < failed <= len(self.known_failures):
            return  # possibly only failures that were there before; the output does not name them
        if failed == 0:
            self._outcomes.clear()
            self._best_failed = None
            self._streak = 0
            return
        self._best_failed = failed if self._best_failed is None else min(self._best_failed, failed)
        outcome = failed if names is None else names
        if tests["passed"] > self._outcomes.get(outcome, -1):
            self._outcomes[outcome] = tests["passed"]
            self._streak = 0
            return
        self._streak += 1
        if self._streak >= self.stall_test_runs:
            self.stalled = {"reason": "no_test_progress", "best_failed": self._best_failed}


def _tool_result_text(result: object) -> str:
    """Concatenate the text blocks of a tool result; other shapes contribute nothing."""
    content = result.get("content") if isinstance(result, dict) else None
    return "\n".join(
        block["text"]
        for block in (content if isinstance(content, list) else [])
        if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)
    )


def _count(value: object) -> int:
    return value if type(value) is int and 0 <= value <= _MAX else 0


def parse_pi_output(stdout: str, code: int) -> tuple[str, dict[str, int], str | None]:
    """Return the final answer, summed usage and session ID; classify failures without keeping transcript text."""
    assistants: list[dict[str, Any]] = []
    session_id: str | None = None
    unrecovered: set[tuple[str, object]] = set()
    targets: dict[object, tuple[str, object]] = {}
    settled = aborted = malformed = False
    for line in stdout.split("\n"):
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            malformed = True
            continue
        if not isinstance(event, dict):
            malformed = True
            continue
        kind = event.get("type")
        message = event.get("message")
        if kind == "session":
            candidate = event.get("id")
            session_id = candidate if isinstance(candidate, str) and PI_SESSION_ID.fullmatch(candidate) else None
        elif kind == "message_end" and isinstance(message, dict) and message.get("role") == "assistant":
            assistants.append(message)
        elif kind == "tool_execution_start":
            args = event.get("args")
            path = args.get("path") if isinstance(args, dict) else None
            targets[event.get("toolCallId")] = (str(event.get("toolName")), path if isinstance(path, str) else None)
        elif kind == "tool_execution_end":
            key = targets.get(event.get("toolCallId"), (str(event.get("toolName")), None))
            if event.get("isError"):
                if key[0] in _MUTATING:
                    unrecovered.add(key)
            else:
                # A later successful call of the same tool on the same file recovers an earlier failure.
                unrecovered.discard(key)
        elif kind == "agent_settled":
            settled = True
            aborted = bool(event.get("aborted"))
    metrics: dict[str, int] = {}
    for target, source in (
        ("input_tokens", "input"),
        ("output_tokens", "output"),
        ("cache_read_tokens", "cacheRead"),
        ("reasoning_tokens", "reasoning"),
        ("total_tokens", "totalTokens"),
    ):
        usage = [m.get("usage") for m in assistants]
        metrics[target] = min(_MAX, sum(_count(u.get(source)) for u in usage if isinstance(u, dict)))
    if not assistants:
        metrics = {}

    def failure(
        error_code: str, source: str, detail: dict[str, Any] | None = None, session: str | None = None
    ) -> BackendError:
        exc = BackendError(
            error_code,
            metrics=TaskMetrics(**metrics),  # type: ignore[arg-type]
            failure_source=source,  # type: ignore[arg-type]
            agent_version=SUPPORTED_PI_VERSION,
            session_id=session,
        )
        exc.detail = detail
        return exc

    final = assistants[-1] if assistants else {}
    reason = final.get("stopReason")
    content = final.get("content")
    answer = "".join(
        block["text"]
        for block in (content if isinstance(content, list) else [])
        if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)
    ).strip()
    if reason == "length":
        # A reply cut at the output limit can be finished by resuming its session.
        raise failure("output_limit", "protocol", session=None if malformed else session_id)
    if code or aborted or reason in ("error", "aborted") or unrecovered:
        detail: dict[str, Any] = {}
        if unrecovered:
            detail["failed_tools"] = sorted({tool for tool, _ in unrecovered})
        if reason in ("error", "aborted") or aborted:
            detail["error_event"] = True
        if code:
            detail["exit_code"] = code if isinstance(code, int) and -255 <= code <= 255 else None
        source = "tool_event" if unrecovered else "error_event" if detail.get("error_event") else "exit_status"
        raise failure("cli_failed", source, detail or None)
    if malformed or not settled or reason != "stop" or not answer:
        raise failure("cli_protocol_error", "protocol")
    return answer, metrics, session_id
