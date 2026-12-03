"""CLI technical facts stay separate from verified artifacts and raw traces."""

from __future__ import annotations

import asyncio
import json
import signal
import sys
from dataclasses import asdict

import pytest

from infersplice import cli
from infersplice.cli_diagnostics import CLIObservation, CLIStreamCapture, observe_cli
from infersplice.diagnostics import capture_timeouts
from infersplice.errors import BackendError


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
