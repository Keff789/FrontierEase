"""Early stop of stalled pi workers: summary parsing, streak logic, enforcement, routing."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import pytest

from frontierease import cli
from frontierease.cli import AgentResult
from frontierease.config import AppConfig
from frontierease.errors import BackendError
from frontierease.pi_backend import PiStreamFilter
from frontierease.service import _NO_FALLBACK, _NO_VERIFY_AFTER_FAILURE, Service
from frontierease.telemetry import TelemetryStore


def bash_event(output: str, *, call_id: str = "c1", is_error: bool = False) -> dict[str, Any]:
    return {
        "type": "tool_execution_end",
        "toolCallId": call_id,
        "toolName": "bash",
        "isError": is_error,
        "result": {"content": [{"type": "text", "text": output}]},
    }


def reduce_events(reduce: PiStreamFilter, *events: dict[str, Any]) -> list[dict[str, Any]]:
    raw = "".join(json.dumps(event) + "\n" for event in events).encode()
    out = reduce(raw) + reduce.flush()
    return [json.loads(line) for line in out.decode().splitlines()]


# --- summary parsing -----------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("output", "tests"),
    [
        ("===== 3 failed, 10 passed in 1.20s =====", {"failed": 3, "passed": 10}),
        ("3 failed, 10 passed", {"failed": 3, "passed": 10}),
        ("12 passed in 0.3s", {"failed": 0, "passed": 12}),
        ("===== 1 error in 0.50s =====", {"failed": 1, "passed": 0}),
        ("1 error", {"failed": 1, "passed": 0}),
        ("no tests ran in 0.01s", {"failed": 0, "passed": 0}),
        ("no tests ran", {"failed": 0, "passed": 0}),
        # Errors count towards the failure total.
        ("===== 2 failed, 1 error, 4 passed in 2.00s =====", {"failed": 3, "passed": 4}),
    ],
)
def test_reduced_bash_result_carries_the_pytest_summary(output: str, tests: dict[str, int]) -> None:
    reduce = PiStreamFilter()
    [reduced] = reduce_events(reduce, bash_event(f"collecting ... \nFAILED tests/test_x.py::test_a\n{output}"))
    assert reduced["tests"] == tests
    assert reduce.stalled is None


def test_the_last_summary_in_one_result_wins() -> None:
    reduce = PiStreamFilter()
    [reduced] = reduce_events(
        reduce, bash_event("===== 1 failed, 2 passed in 0.9s =====\nre-running\n===== 5 failed in 1.1s =====")
    )
    assert reduced["tests"] == {"failed": 5, "passed": 0}


def test_output_without_a_summary_is_not_a_test_run() -> None:
    reduce = PiStreamFilter(stall_test_runs=2)
    [reduced] = reduce_events(reduce, bash_event("hello world\nnothing that looks like pytest"))
    assert "tests" not in reduced
    for _ in range(5):  # Repeated output without a summary never stalls.
        reduce_events(reduce, bash_event("still no summary"))
    assert reduce.stalled is None


def test_summaries_from_other_tools_are_ignored() -> None:
    reduce = PiStreamFilter(stall_test_runs=2)
    event = {
        "type": "tool_execution_end", "toolCallId": "c1", "toolName": "read", "isError": False,
        "result": {"content": [{"type": "text", "text": "===== 9 failed in 1s ====="}]},
    }  # fmt: skip
    [reduced] = reduce_events(reduce, event)
    assert "tests" not in reduced
    assert reduce.stalled is None


def test_non_text_result_blocks_do_not_count() -> None:
    reduce = PiStreamFilter(stall_test_runs=2)
    event = {
        "type": "tool_execution_end", "toolCallId": "c1", "toolName": "bash", "isError": True,
        "result": {"content": [{"type": "image", "text": "===== 9 failed in 1s ====="},
                               {"type": "text", "text": "done"}]},
    }  # fmt: skip
    [reduced] = reduce_events(reduce, event)
    assert "tests" not in reduced
    assert reduce.stalled is None


def test_a_failing_test_run_counts_even_when_the_tool_reports_an_error() -> None:
    reduce = PiStreamFilter()
    [reduced] = reduce_events(reduce, bash_event("===== 5 failed in 1s =====", is_error=True))
    assert reduced["tests"] == {"failed": 5, "passed": 0}


# --- streak logic --------------------------------------------------------------------------------------------------


def test_improving_runs_never_stall() -> None:
    reduce = PiStreamFilter(stall_test_runs=2)
    for failures in (7, 5, 3, 1):
        reduce_events(reduce, bash_event(f"===== {failures} failed in 1s ====="))
        assert reduce.stalled is None


def test_worse_runs_stall_once_the_limit_of_non_improving_runs_is_reached() -> None:
    reduce = PiStreamFilter(stall_test_runs=2)
    reduce_events(reduce, bash_event("===== 5 failed in 1s ====="))  # best = 5
    assert reduce.stalled is None
    reduce_events(reduce, bash_event("===== 5 failed in 1s ====="))  # streak 1
    assert reduce.stalled is None
    reduce_events(reduce, bash_event("===== 4 failed in 1s ====="))  # improvement resets the streak
    assert reduce.stalled is None
    reduce_events(reduce, bash_event("===== 6 failed in 1s ====="))  # something new, maybe other tests: no streak
    reduce_events(reduce, bash_event("===== 4 failed in 1s ====="))  # streak 1
    assert reduce.stalled is None
    reduce_events(reduce, bash_event("===== 6 failed in 1s ====="))  # streak 2 -> stalled
    assert reduce.stalled == {"reason": "no_test_progress", "best_failed": 4}


def test_a_passing_run_resets_the_streak() -> None:
    reduce = PiStreamFilter(stall_test_runs=2)
    reduce_events(reduce, bash_event("===== 5 failed in 1s ====="))  # best = 5
    reduce_events(reduce, bash_event("===== 5 failed in 1s ====="))  # streak 1
    reduce_events(reduce, bash_event("===== 2 passed in 1s ====="))  # 0 failures: a fresh start
    reduce_events(reduce, bash_event("===== 5 failed in 1s ====="))
    reduce_events(reduce, bash_event("===== 5 failed in 1s ====="))  # streak 1
    assert reduce.stalled is None
    reduce_events(reduce, bash_event("===== 5 failed in 1s ====="))  # streak 2 -> stalled
    assert reduce.stalled == {"reason": "no_test_progress", "best_failed": 5}


def test_a_zero_failure_run_at_the_best_value_resets_the_streak() -> None:
    reduce = PiStreamFilter(stall_test_runs=2)
    for _ in range(3):
        reduce_events(reduce, bash_event("no tests ran in 0.01s"))  # 0 failures resets
        reduce_events(reduce, bash_event("===== 1 failed in 1s ====="))
        reduce_events(reduce, bash_event("===== 1 failed in 1s ====="))  # streak 1
        assert reduce.stalled is None


def test_stall_detection_is_off_without_a_limit() -> None:
    reduce = PiStreamFilter()
    for _ in range(10):
        reduce_events(reduce, bash_event("===== 5 failed in 1s ====="))
    assert reduce.stalled is None


def test_stalled_is_reported_once_and_stays_set() -> None:
    reduce = PiStreamFilter(stall_test_runs=2)
    for _ in range(4):
        reduce_events(reduce, bash_event("===== 5 failed in 1s ====="))
    assert reduce.stalled == {"reason": "no_test_progress", "best_failed": 5}


# --- _run_process enforcement --------------------------------------------------------------------------------------


STALL_SCRIPT = """
import json, sys, time
for failures in (5, 5, 5):
    event = {
        "type": "tool_execution_end", "toolCallId": "c", "toolName": "bash", "isError": True,
        "result": {"content": [{"type": "text", "text": "===== %d failed in 1s =====" % failures}]},
    }
    sys.stdout.write(json.dumps(event) + "\\n")
    sys.stdout.flush()
time.sleep(120)  # a worker that keeps going must be killed, not waited for
"""


async def test_run_process_stops_a_stalled_test_loop(tmp_path: Path) -> None:
    async def call() -> tuple[int, str, str]:
        return await cli._run_process(
            [sys.executable, "-c", STALL_SCRIPT],
            cwd=tmp_path,
            env=cli._environment(),
            timeout=60,
            stdout_filter=PiStreamFilter(2),
        )

    # The wait_for guard below fails if the stalled child were not killed by the group cleanup.
    with pytest.raises(BackendError) as raised:
        await asyncio.wait_for(call(), 15)
    assert raised.value.code == "worker_stalled"
    assert raised.value.detail == {"reason": "no_test_progress", "best_failed": 5}


SILENCE_SCRIPT = """
import sys, time
sys.stdout.write("hello\\n")
sys.stdout.flush()
time.sleep(120)  # silent stdout must be stopped early and the process group killed
"""


async def test_run_process_stops_a_silent_worker(tmp_path: Path) -> None:
    async def call() -> tuple[int, str, str]:
        return await cli._run_process(
            [sys.executable, "-c", SILENCE_SCRIPT],
            cwd=tmp_path,
            env=cli._environment(),
            timeout=60,
            stdout_filter=PiStreamFilter(),
            stall_seconds=1,
        )

    with pytest.raises(BackendError) as raised:
        await asyncio.wait_for(call(), 15)
    assert raised.value.code == "worker_stalled"
    assert raised.value.detail == {"reason": "no_output", "seconds": 1}


async def test_run_process_stall_seconds_lets_a_busy_worker_finish(tmp_path: Path) -> None:
    script = "import time\nfor i in range(5):\n    print('tick', flush=True)\n    time.sleep(0.05)\n"
    code, stdout, stderr = await cli._run_process(
        [sys.executable, "-c", script],
        cwd=tmp_path,
        env=cli._environment(),
        timeout=30,
        stdout_filter=PiStreamFilter(),
        stall_seconds=2,
    )
    assert code == 0 and stdout.count("tick") == 5 and stderr == ""


# --- configuration -------------------------------------------------------------------------------------------------


def agent_config(agent: dict[str, Any]) -> dict[str, Any]:
    return {
        "providers": {"local": {"protocol": "openai-compatible"}},
        "endpoints": {"loopback": {"provider": "local", "base_url": "http://127.0.0.1:8000/v1"}},
        "models": {"m": {"name": "m", "provider": "local", "endpoint": "loopback"}},
        "agents": {"worker": {"locality": "local", "models": ["m"], **agent}},
    }


def test_stall_settings_are_accepted_for_a_pi_worker_with_a_shell(tmp_path: Path) -> None:
    ok = AppConfig.model_validate(
        agent_config(
            {
                "backend": "pi", "executable": "/usr/bin/node", "pi_package": str(tmp_path),
                "pi_shell": True, "pi_stall_test_runs": 2, "pi_stall_seconds": 30,
            }
        )
    )  # fmt: skip
    assert ok.agents["worker"].pi_stall_test_runs == 2 and ok.agents["worker"].pi_stall_seconds == 30
    # Boundary values are valid.
    AppConfig.model_validate(
        agent_config(
            {
                "backend": "pi", "executable": "/usr/bin/node", "pi_package": str(tmp_path),
                "pi_shell": True, "pi_stall_test_runs": 50, "pi_stall_seconds": 3600,
            }
        )
    )  # fmt: skip
    # Silence detection does not need the shell; the test-run counter does.
    AppConfig.model_validate(
        agent_config({"backend": "pi", "executable": "/usr/bin/node", "pi_package": str(tmp_path),
                      "pi_stall_seconds": 60})
    )


def test_stall_settings_are_rejected_outside_pi_without_shell_or_out_of_range(tmp_path: Path) -> None:
    pi = {"backend": "pi", "executable": "/usr/bin/node", "pi_package": str(tmp_path)}
    for bad in (
        {"backend": "opencode", "pi_stall_test_runs": 3},
        {"backend": "opencode", "pi_stall_seconds": 60},
        {**pi, "pi_stall_test_runs": 3},  # requires pi_shell
        {**pi, "pi_shell": False, "pi_stall_test_runs": 3},
        {**pi, "pi_shell": True, "pi_stall_test_runs": 1},
        {**pi, "pi_shell": True, "pi_stall_test_runs": 0},
        {**pi, "pi_shell": True, "pi_stall_test_runs": 51},
        {**pi, "pi_stall_seconds": 29},
        {**pi, "pi_stall_seconds": 0},
        {**pi, "pi_stall_seconds": 3601},
    ):
        with pytest.raises(ValueError):
            AppConfig.model_validate(agent_config(bad))


# --- fallback routing ----------------------------------------------------------------------------------------------


def _service(tmp_path: Path, monkeypatch) -> Service:
    # The recursion guard reads the ambient delegation depth; tests run as if no worker were active.
    monkeypatch.delenv("FRONTIEREASE_DELEGATION_DEPTH", raising=False)
    monkeypatch.delenv("INFERSPLICE_DELEGATION_DEPTH", raising=False)
    data = {
        "workspaces": [str(tmp_path)],
        "allow_write": True,
        "max_parallel": 8,
        "providers": {"local": {"protocol": "openai-compatible"}},
        "endpoints": {"loopback": {"provider": "local", "base_url": "http://127.0.0.1:8000/v1", "max_parallel": 8}},
        "models": {"m": {"name": "m", "provider": "local", "endpoint": "loopback"}},
        "agents": {
            "fast": {"backend": "opencode", "locality": "local", "models": ["m"], "routing": "standard",
                     "max_parallel": 2},
            "strong": {"backend": "opencode", "locality": "local", "models": ["m"], "routing": "strong",
                       "max_parallel": 1},
        },
    }  # fmt: skip
    return Service(AppConfig.model_validate(data), TelemetryStore(tmp_path / "telemetry.sqlite3"))


def test_worker_stalled_is_fallback_and_verify_friendly() -> None:
    assert "worker_stalled" not in _NO_FALLBACK
    assert "worker_stalled" not in _NO_VERIFY_AFTER_FAILURE
    # BackendError accepts a structured detail.
    assert BackendError("worker_stalled", detail={"reason": "no_output", "seconds": 30}).detail == {
        "reason": "no_output", "seconds": 30
    }


async def test_stalled_worker_hands_the_package_to_the_fallback(tmp_path: Path, monkeypatch) -> None:
    service = _service(tmp_path, monkeypatch)
    calls: list[str] = []

    async def runner(agent, *args, **kwargs):
        name = next(key for key, value in service.config.agents.items() if value is agent)
        calls.append(name)
        if name == "fast":
            raise BackendError("worker_stalled", detail={"reason": "no_test_progress", "best_failed": 5})
        return AgentResult("done", "1.2.21", {})

    monkeypatch.setattr("frontierease.cli.run_agent", runner)
    result = await service.execute("delegate", {"agent": "auto", "workspace": str(tmp_path), "prompt": "build x"})
    assert result["ok"] and result["routed_agent"] == "strong"
    assert result["fallback_from"]["agent"] == "fast" and result["fallback_from"]["error"] == "worker_stalled"
    assert calls == ["fast", "strong"]


async def test_stall_detail_reaches_the_job_result(tmp_path: Path, monkeypatch) -> None:
    service = _service(tmp_path, monkeypatch)

    async def runner(agent, *args, **kwargs):
        raise BackendError("worker_stalled", detail={"reason": "no_output", "seconds": 30})

    monkeypatch.setattr("frontierease.cli.run_agent", runner)
    result = await service.execute("delegate", {"agent": "strong", "workspace": str(tmp_path), "prompt": "p"})
    assert result["ok"] is False
    assert result["error"]["code"] == "worker_stalled"
    assert result["error"]["detail"] == {"reason": "no_output", "seconds": 30}
