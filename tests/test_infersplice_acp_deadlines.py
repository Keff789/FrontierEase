"""ACP phase deadlines and cleanup ownership use deterministic local coroutine fixtures."""

import asyncio
import hashlib
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from infersplice import acp_runtime
from infersplice.config import AgentConfig, ModelConfig
from infersplice.diagnostics import capture_timeouts
from infersplice.errors import BackendError


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    executable = Path(sys.executable).resolve()
    with executable.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    agent = AgentConfig(
        backend="acp",
        locality="local",
        executable=str(executable),
        acp_executable_sha256=digest,
        initialize_timeout_seconds=0.1,
    )
    model = ModelConfig(name="default", provider="fixture")
    calls = SimpleNamespace(descriptor=None, closed=False, prompt_started=False, initialized=False)

    class Session:
        diagnostic = "waiting for proxy.example:443"

        def __init__(self, descriptor, **kwargs):
            calls.descriptor = descriptor

        async def open(self):
            await calls.open()
            calls.initialized = True

        async def prompt(self, text, *, timeout_s):
            calls.prompt_started = True
            await calls.prompt()
            return SimpleNamespace(ok=True, text="fixture result", stop_reason=None, provenance=None, duration_s=0.01)

        async def close(self):
            calls.closed = True

        def when_closed(self, callback):
            callback()

    async def immediate():
        pass

    async def sandbox_probe(*args, **kwargs):
        return 0, b"", b""

    calls.open = immediate
    calls.prompt = immediate
    monkeypatch.setattr(acp_runtime, "ACPSession", Session)
    monkeypatch.setattr("infersplice.cli._bwrap_command", lambda *args: ["fixture-sandbox"])
    monkeypatch.setattr("infersplice.cli._run_process", sandbox_probe)
    return agent, model, tmp_path, calls


async def test_acp_explicit_initialization_budget_replaces_historical_thirty_seconds(runtime):
    agent, model, workspace, calls = runtime
    agent = agent.model_copy(update={"initialize_timeout_seconds": 60.0})
    result = await acp_runtime.run_local_acp(agent, model, "fixture", workspace, False, 600)
    assert result.text == "fixture result"
    assert calls.descriptor.handshake_timeout_s == 60
    assert calls.closed


async def test_acp_initialization_deadline_is_separate_from_execution(runtime):
    agent, model, workspace, calls = runtime

    async def stalled():
        await asyncio.Event().wait()

    calls.open = stalled
    with capture_timeouts() as capture, pytest.raises(BackendError, match="initialization_timeout") as failure:
        await acp_runtime.run_local_acp(agent, model, "fixture", workspace, False, 2)
    assert failure.value.detail == {"message": "waiting for proxy.example:443"}
    assert calls.closed
    assert not calls.prompt_started
    assert len(capture.events) == 1
    assert (capture.events[0].source, capture.events[0].phase, capture.events[0].limit_seconds) == (
        "acp",
        "initialization",
        0.1,
    )


async def test_total_task_deadline_takes_precedence_over_initialization(runtime):
    agent, model, workspace, calls = runtime

    async def stalled():
        await asyncio.Event().wait()

    calls.open = stalled
    with capture_timeouts() as capture, pytest.raises(BackendError, match="^timeout$"):
        await acp_runtime.run_local_acp(agent, model, "fixture", workspace, False, 0.02)
    assert calls.closed
    assert calls.descriptor.handshake_timeout_s == 0.02
    assert capture.events == []  # The service owns recording the total task deadline.


async def test_silent_active_turn_can_outlast_initialization_budget(runtime):
    agent, model, workspace, calls = runtime

    async def slow_turn():
        await asyncio.sleep(0.06)

    calls.prompt = slow_turn
    agent = agent.model_copy(update={"initialize_timeout_seconds": 0.02})
    with capture_timeouts() as capture:
        result = await acp_runtime.run_local_acp(agent, model, "fixture", workspace, False, 1)
    assert result.text == "fixture result"
    assert calls.initialized and calls.closed
    assert capture.events == []


async def test_execution_timeout_still_closes_initialized_session(runtime):
    agent, model, workspace, calls = runtime

    async def stalled():
        await asyncio.Event().wait()

    calls.prompt = stalled
    with capture_timeouts() as capture, pytest.raises(BackendError, match="^timeout$"):
        await acp_runtime.run_local_acp(agent, model, "fixture", workspace, False, 0.02)
    assert calls.initialized and calls.closed
    assert capture.events == []


async def test_cleanup_waits_for_actual_teardown_after_close_returns():
    callback_ready = asyncio.Event()
    callbacks = []

    class LateCleanup:
        async def close(self):
            pass

        def when_closed(self, callback):
            callbacks.append(callback)
            callback_ready.set()

    closing = asyncio.create_task(acp_runtime._close_session(LateCleanup()))
    await callback_ready.wait()
    try:
        assert not closing.done()
        callbacks[0]()
        await closing
    finally:
        closing.cancel()
