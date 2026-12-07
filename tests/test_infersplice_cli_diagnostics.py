"""CLI technical facts stay separate from verified artifacts and raw traces."""

from __future__ import annotations

import asyncio
import json
import signal
import sqlite3
import stat
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Literal

import pytest

from frontierease.cli_diagnostics import tool_error_category
from frontierease.debug_trace import capture_tool_trace
from infersplice import cli
from infersplice.cli_diagnostics import CLIObservation, CLIStreamCapture, observe_cli
from infersplice.diagnostics import capture_timeouts
from infersplice.errors import BackendError
from infersplice.telemetry import TelemetryStore


def _tool_event(tool: str, status: str, error: str | None = None, path: str = "private-path.txt") -> str:
    event = {
        "type": "tool_use",
        "part": {
            "tool": tool,
            "state": {
                "status": status,
                "error": error,
                "input": {"filePath": path, "content": "private-input-value"},
            },
        },
    }
    return json.dumps(event) + "\n"


def test_observation_roundtrip_has_fixed_dimensions_and_no_raw_strings():
    capture = CLIStreamCapture("opencode", "agent")
    events = [
        {"type": "tool_use", "part": {"state": {"status": "error", "error": "private-canary"}}},
        {"type": "text", "part": {"text": "private-canary-happy-final"}},
        {"type": "step_finish", "part": {"reason": "stop"}},
        {"type": "private-canary-event-type", "private-key": "private-canary"},
    ]
    stdout = "\n".join(json.dumps(event) for event in events) + "\n"
    stderr = '{"private-key":"private-canary"}\nprivate-canary-stderr\n'
    # Split inside JSON and UTF-8-agnostic pipe chunks, not at event boundaries.
    encoded = stdout.encode()
    capture.feed("stdout", encoded[:13])
    capture.feed("stdout", encoded[13:])
    capture.feed("stderr", stderr.encode())
    capture.eof("stdout")
    capture.eof("stderr")
    capture.result(0, stdout, stderr)
    observed = capture.snapshot("tool_event")
    assert observed.agent_state == "completion_reported"
    assert dict(observed.event_counts) == {"other": 1, "step_finish": 1, "text": 1, "tool_use": 1}
    assert dict(observed.finish_counts) == {"stop": 1}
    assert dict(observed.tool_state_counts) == {"error": 1}
    assert observed.stdout_bytes == len(encoded) and observed.stderr_bytes == len(stderr.encode())
    assert observed.stderr_shape == "mixed" and observed.output_complete is True
    serialized = json.dumps(asdict(observed))
    assert "private-canary" not in serialized
    assert CLIObservation(**json.loads(serialized)) == observed


@pytest.mark.parametrize(
    "overrides",
    [
        {"backend": "private-canary"},
        {"event_counts": (("private-canary", 1),)},
        {"event_counts": (("text", True),)},
        {"finish_counts": (("stop", -1),)},
        {"stderr_shape": "private-canary"},
        {"output_complete": 1},
        {"elapsed_ms": float("inf")},
        {"return_code": -9, "termination_signal": None},
        {"return_code": 137, "termination_signal": 9},
        {"recent_tools": (("/private/path", "error", "other"),)},
        {"recent_tools": (("edit", "private-canary", "other"),)},
        {"recent_tools": (("edit", "error", "private-canary"),)},
        {"recent_tools": (("edit", "completed", None),) * 33},
    ],
)
def test_observation_rejects_unstructured_or_unobserved_attribution(overrides):
    values = {
        "backend": "opencode",
        "stage": "agent",
        "return_code": 0,
        "termination_signal": None,
        "stop_reason": "completed",
        "agent_state": "unobserved",
        **overrides,
    }
    with pytest.raises(ValueError) as raised:
        CLIObservation(**values)
    assert "private-canary" not in str(raised.value)


@pytest.mark.parametrize(
    ("error", "category"),
    [
        ("You must read the file before writing", "read_before_write"),
        ("ENOENT: private path", "file_not_found"),
        ("Permission denied: private path", "permission"),
        ("Invalid tool arguments", "invalid_arguments"),
        ("Could not find oldString in the file", "edit_mismatch"),
        ("Tool TIMED OUT", "timeout"),
        ("private-canary", "other"),
        (None, None),
    ],
)
def test_tool_error_categories(error: str | None, category: str | None) -> None:
    assert tool_error_category(error) == category


def test_recent_tools_are_bounded_and_invalid_names_are_unknown() -> None:
    capture = CLIStreamCapture("opencode", "agent")
    for index in range(34):
        capture.feed("stdout", _tool_event(f"tool_{index}", "completed").encode())
    capture.feed("stdout", _tool_event("a" * 65, "error", "Permission denied").encode())
    recent = capture.snapshot("cancelled").recent_tools
    assert recent == (
        *((f"tool_{index}", "completed", None) for index in range(3, 34)),
        (None, "error", "permission"),
    )


def test_native_item_updates_are_recorded_in_stream_order() -> None:
    capture = CLIStreamCapture("codex", "agent")
    item: dict[str, object] = {"type": "mcp_tool_call", "tool": "read_file", "status": "in_progress"}
    for event_type in ("item.started", "item.completed"):
        capture.feed("stdout", json.dumps({"type": event_type, "item": item}).encode() + b"\n")
        item["status"] = "failed"
        item["error"] = {"message": "file not found"}
    snapshot = capture.snapshot("timeout")
    assert snapshot.recent_tools == (
        ("read_file", "running", None),
        ("read_file", "error", "file_not_found"),
    )
    assert dict(snapshot.tool_state_counts) == {"error": 1}  # one call, counted once on completion


@pytest.mark.asyncio
@pytest.mark.parametrize("trace_enabled", [False, True])
async def test_timeout_persists_sanitized_tools_and_optional_live_trace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, trace_enabled: bool
) -> None:
    directory = tmp_path / "traces"
    if trace_enabled:
        monkeypatch.setenv("FRONTIEREASE_DEBUG_TRACE_DIR", str(directory))
    else:
        monkeypatch.delenv("FRONTIEREASE_DEBUG_TRACE_DIR", raising=False)
    store = TelemetryStore(tmp_path / "telemetry.sqlite3")
    task = store.start_task(backend="opencode")
    trace_path = directory / f"{task.task_id}.jsonl"
    error = "Permission denied: private-error " + "x" * 600
    event = _tool_event("edit", "error", error)
    source = f"import sys,time; sys.stdout.write({event!r}); sys.stdout.flush(); time.sleep(30)"
    fed = asyncio.Event()
    original = CLIStreamCapture.feed

    def feed(capture: CLIStreamCapture, stream: Literal["stdout", "stderr"], chunk: bytes) -> None:
        original(capture, stream, chunk)
        if stream == "stdout" and b"\n" in chunk:
            fed.set()

    monkeypatch.setattr(CLIStreamCapture, "feed", feed)

    async def execute() -> None:
        with capture_tool_trace(task.task_id), observe_cli("opencode", "agent") as capture:
            await cli._run_process(
                [sys.executable, "-c", source], cwd=tmp_path, env=cli._environment(), timeout=0.5, capture=capture
            )

    with capture_timeouts() as diagnostics:
        worker = asyncio.create_task(execute())
        await asyncio.wait_for(fed.wait(), 2)
        assert not worker.done()
        if trace_enabled:
            assert json.loads(trace_path.read_text()) == {
                "tool": "edit",
                "status": "error",
                "error": error[:600],
                "input_keys": ["filePath", "content"],
                "file_path": "private-path.txt",
            }
        with pytest.raises(BackendError, match="^timeout$"):
            await worker

    store.finish_task(task.task_id, status="timed_out", diagnostics=diagnostics)
    result = store.diagnostics_report(task_id=task.task_id)["observed_cli"][0]
    assert result["stop_reason"] == "timeout"
    assert result["recent_tools"] == (("edit", "error", "permission"),)
    with sqlite3.connect(store.path) as connection:
        raw = connection.execute("SELECT cli_events FROM task_execution_diagnostics").fetchone()[0]
        assert "private-" not in raw
        # Simulate a diagnostics row from before tool histories were stored.
        old_events = json.loads(raw)
        old_events[0].pop("recent_tools")
        connection.execute("UPDATE task_execution_diagnostics SET cli_events=?", (json.dumps(old_events),))
    assert store.diagnostics_report(task_id=task.task_id)["observed_cli"][0]["recent_tools"] is None
    if trace_enabled:
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700
        assert stat.S_IMODE(trace_path.stat().st_mode) == 0o600
        assert len(trace_path.read_text().splitlines()) == 1
    else:
        assert not directory.exists()


def test_debug_trace_does_not_follow_symlink(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    actual = tmp_path / "actual"
    actual.mkdir(mode=0o700)
    alias = tmp_path / "alias"
    alias.symlink_to(actual, target_is_directory=True)
    monkeypatch.setenv("FRONTIEREASE_DEBUG_TRACE_DIR", f"{alias}/")
    with capture_tool_trace("a" * 32):
        CLIStreamCapture("opencode", "agent").feed("stdout", _tool_event("edit", "error", "private-error").encode())
    assert not list(actual.iterdir())


@pytest.mark.parametrize(("retry", "hard_error"), [(False, False), (True, False), (True, True)])
def test_read_before_write_error_remains_visible_after_retry(tmp_path: Path, retry: bool, hard_error: bool) -> None:
    store = TelemetryStore(tmp_path / "telemetry.sqlite3")
    task = store.start_task(backend="opencode")
    stdout = _tool_event("write", "error", "You must read file before overwriting it")
    if hard_error:
        stdout += _tool_event("write", "error", "Permission denied", path="other-private-path.txt")
    if retry:
        stdout += _tool_event("write", "completed")
    stdout += '{"type":"text","part":{"text":"Done"}}\n{"type":"step_finish","part":{"reason":"stop"}}\n'
    completed = retry and not hard_error
    with capture_timeouts() as diagnostics:
        if completed:
            with observe_cli("opencode", "agent") as capture:
                capture.result(0, stdout, "")
                assert cli._parse_cli_output(stdout, "opencode", 0).text == "Done"
        else:
            with pytest.raises(BackendError, match="^cli_failed$") as exc:
                with observe_cli("opencode", "agent") as capture:
                    capture.result(0, stdout, "")
                    cli._parse_cli_output(stdout, "opencode", 0)
            assert exc.value.failure_source == "tool_event"
    store.finish_task(task.task_id, status="completed" if completed else "failed", diagnostics=diagnostics)
    report = store.diagnostics_report(task_id=task.task_id)
    assert report["observed_cli"][0]["recent_tools"][0] == (
        "write",
        "recovered" if retry else "error",
        "read_before_write",
    )
    if hard_error:
        assert report["observed_cli"][0]["recent_tools"][1] == ("write", "error", "permission")
    assert report["completed_tasks_with_cli_symptoms"] == int(completed)


@pytest.mark.asyncio
async def test_supervised_signal_and_stderr_shape_are_observed_without_signal_guessing(tmp_path):
    source = (
        "import json,os,signal,sys; "
        "print(json.dumps({'type':'step_finish','part':{'reason':'stop'}}),flush=True); "
        "print('private-canary-stderr',file=sys.stderr,flush=True); "
        "os.kill(os.getpid(),signal.SIGTERM)"
    )
    with capture_timeouts() as trace:
        with pytest.raises(BackendError, match="^cli_failed$"):
            with observe_cli("opencode", "agent") as capture:
                result = await cli._run_process(
                    [sys.executable, "-c", source], cwd=tmp_path, env=cli._environment(), timeout=3, capture=capture
                )
                capture.result(*result)
                cli._parse_cli_output(result[1], "opencode", result[0])
    observed = trace.cli_events[0]
    assert observed.return_code == -signal.SIGTERM
    assert observed.termination_signal == signal.SIGTERM
    assert observed.stop_reason == "exit_status" and observed.agent_state == "completion_reported"
    assert observed.stderr_shape == "text" and observed.output_complete is True
    assert observed.cleanup_requested is True
    assert "private-canary" not in json.dumps(asdict(observed))


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["timeout", "cancelled", "output_limit"])
async def test_abort_keeps_bounded_partial_observations_and_actual_cleanup(tmp_path, monkeypatch, mode):
    ready = asyncio.Event()
    original = CLIStreamCapture.feed

    def feed(capture, stream, chunk):
        original(capture, stream, chunk)
        if stream == "stdout":
            ready.set()

    monkeypatch.setattr(CLIStreamCapture, "feed", feed)
    if mode == "output_limit":
        monkeypatch.setattr(cli, "MAX_OUTPUT_BYTES", 128)
    source = (
        "import json,sys,time; print(json.dumps({'type':'step_start'}),flush=True); "
        "print('private-canary',file=sys.stderr,flush=True); "
        + ("print('x'*1024,flush=True); " if mode == "output_limit" else "")
        + "time.sleep(30)"
    )

    async def execute():
        with observe_cli("opencode", "agent") as capture:
            await cli._run_process(
                [sys.executable, "-c", source],
                cwd=tmp_path,
                env=cli._environment(),
                timeout=0.15 if mode == "timeout" else 3,
                capture=capture,
            )

    with capture_timeouts() as trace:
        task = asyncio.create_task(execute())
        await asyncio.wait_for(ready.wait(), 2)
        if mode == "cancelled":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            with pytest.raises(BackendError):
                await task
    observed = trace.cli_events[0]
    assert observed.stop_reason == mode
    assert observed.return_code is not None and observed.return_code < 0
    assert observed.termination_signal == -observed.return_code
    assert dict(observed.event_counts)["step_start"] == 1
    assert observed.output_complete is False and observed.cleanup_requested is True
    assert observed.stdout_bytes > 0 and observed.elapsed_ms > 0
    assert "private-canary" not in json.dumps(asdict(observed))


@pytest.mark.asyncio
async def test_spawn_failure_has_no_invented_exit_or_signal(tmp_path):
    with capture_timeouts() as trace:
        with pytest.raises(BackendError, match="backend_unavailable"):
            with observe_cli("codex", "agent") as capture:
                await cli._run_process(
                    [str(tmp_path / "missing")], cwd=tmp_path, env=cli._environment(), timeout=1, capture=capture
                )
    observed = trace.cli_events[0]
    assert observed.stop_reason == "spawn_error"
    assert observed.return_code is None and observed.termination_signal is None
    assert observed.stderr_shape == "unavailable" and observed.agent_state == "unobserved"
    assert observed.cleanup_requested is False


@pytest.mark.asyncio
async def test_correct_artifact_and_happy_finish_do_not_erase_technical_tool_failure(tmp_path):
    artifact = tmp_path / "addition.py"
    events = [
        {"type": "tool_use", "part": {"state": {"status": "error", "error": "private-canary"}}},
        {"type": "text", "part": {"text": "All done"}},
        {"type": "step_finish", "part": {"reason": "stop", "tokens": {"input": 7, "output": 3, "total": 10}}},
    ]
    source = (
        "import pathlib,sys; pathlib.Path(sys.argv[1]).write_text('def add(a,b): return a+b\\n'); "
        "print(" + repr("\n".join(json.dumps(event) for event in events)) + ")"
    )
    with capture_timeouts() as trace:
        with pytest.raises(BackendError) as raised:
            with observe_cli("opencode", "agent") as capture:
                result = await cli._run_process(
                    [sys.executable, "-c", source, str(artifact)],
                    cwd=tmp_path,
                    env=cli._environment(),
                    timeout=3,
                    capture=capture,
                )
                capture.result(*result)
                cli._parse_cli_output(result[1], "opencode", result[0])
    assert raised.value.code == "cli_failed" and raised.value.failure_source == "tool_event"
    assert raised.value.metrics.total_tokens == 10
    observed = trace.cli_events[0]
    assert observed.return_code == 0 and observed.stop_reason == "tool_event"
    assert observed.agent_state == "completion_reported" and dict(observed.finish_counts) == {"stop": 1}
    # Independent functional verification is a separate fact, not a status rewrite.
    code = compile(artifact.read_text(), str(artifact), "exec")
    namespace = {}
    exec(code, namespace)
    assert namespace["add"](2, 3) == 5
    assert namespace["add"](-2, 3) == 1
    assert observed.stop_reason == "tool_event"


_CLEAN_END = '{"type":"text","part":{"text":"Done"}}\n{"type":"step_finish","part":{"reason":"stop"}}\n'


@pytest.mark.parametrize("tool", ["read", "grep", "glob", "list", "invalid"])
def test_failed_read_only_tool_does_not_fail_a_clean_run(tool: str) -> None:
    stdout = _tool_event(tool, "error", "The user has specified a rule which prevents you from using this") + _CLEAN_END
    assert cli._parse_cli_output(stdout, "opencode", 0).text == "Done"


def test_failed_edit_stays_fatal_unless_the_same_file_is_edited_later() -> None:
    failed = _tool_event("edit", "error", "oldString not found in content", path="a.py")
    with pytest.raises(BackendError, match="^cli_failed$"):
        cli._parse_cli_output(failed + _tool_event("edit", "completed", path="b.py") + _CLEAN_END, "opencode", 0)
    recovered = failed + _tool_event("edit", "completed", path="a.py") + _CLEAN_END
    assert cli._parse_cli_output(recovered, "opencode", 0).text == "Done"


def test_read_only_tool_failure_still_fails_an_unclean_run() -> None:
    stdout = _tool_event("grep", "error", "denied") + '{"type":"error","error":{"name":"x"}}\n' + _CLEAN_END
    with pytest.raises(BackendError, match="^cli_failed$"):
        cli._parse_cli_output(stdout, "opencode", 0)


_REFUSED = "Error: The user has specified a rule which prevents you from using this specific tool call."


def test_policy_refused_shell_call_never_ran_and_does_not_fail_a_clean_run() -> None:
    assert cli._parse_cli_output(_tool_event("bash", "error", _REFUSED) + _CLEAN_END, "opencode", 0).text == "Done"
    assert tool_error_category(_REFUSED) == "permission"


@pytest.mark.parametrize("tool", ["edit", "write"])
def test_policy_refused_edit_stays_fatal_because_its_success_could_be_claimed(tool: str) -> None:
    with pytest.raises(BackendError, match="^cli_failed$"):
        cli._parse_cli_output(_tool_event(tool, "error", _REFUSED) + _CLEAN_END, "opencode", 0)


def test_failed_write_that_ran_stays_fatal() -> None:
    stdout = _tool_event("write", "error", "EISDIR: illegal operation on a directory", path="pkg") + _CLEAN_END
    with pytest.raises(BackendError, match="^cli_failed$"):
        cli._parse_cli_output(stdout, "opencode", 0)
