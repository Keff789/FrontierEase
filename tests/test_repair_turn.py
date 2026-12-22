"""After a failed check, the worker that did the work gets one turn to fix it before anybody else takes over."""

from __future__ import annotations

import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from fakepi import needs_sandbox, pi_service, run
from frontierease import cli, verification
from frontierease.errors import BackendError
from frontierease.isolation import ISOLATION_DIR
from frontierease.service import Service

pytestmark = needs_sandbox

# The first turn fails its check. The session goes on with @SECOND@, another worker with @OTHER@.
WORKER = """
if "--session" in sys.argv:
    @SECOND@
elif "previous worker" in prompt:
    @OTHER@
else:
    Path("new.py").write_text("7")
    Path("tests/test_new.py").write_text("def test_answer():\\n    assert open('new.py').read() == '42'\\n")
    reply("first report")
"""
FIX = 'Path("new.py").write_text("42"); reply(prompt)'
STILL_WRONG = 'Path("new.py").write_text("8"); reply("second report")'
PACKAGE: dict[str, Any] = {
    "template": "feature",
    "vars": {"spec": "SPEC.md", "tests": "tests/test_new.py"},
    "verify": {"command": "check"},
}
OLD = "tests/test_old.py::test_broken"


def _service(tmp_path: Path, second: str = FIX, other: str = FIX, **agent: Any) -> tuple[Service, Path]:
    body = WORKER.replace("@SECOND@", second).replace("@OTHER@", other)
    service, workspace = pi_service(tmp_path, body, **{"pi_session_continuation": True, **agent})
    (workspace / "SPEC.md").write_text("spec")
    return service, workspace


def _second_worker(service: Service) -> None:
    agents = service.config.agents
    agents["other"] = agents["coder"].model_copy(update={"routing": "strong"})
    agents["coder"] = agents["coder"].model_copy(update={"routing": "standard"})


def _repair_ends_with(monkeypatch: pytest.MonkeyPatch, code: str, **details: Any) -> None:
    """The repair turn does its work and then fails."""
    real = cli.run_agent

    async def runner(*args: Any, **options: Any) -> Any:
        result = await real(*args, **options)
        if options.get("resume_session_id") is not None:
            raise BackendError(code, **details)
        return result

    monkeypatch.setattr(cli, "run_agent", runner)


def _limits(monkeypatch: pytest.MonkeyPatch, first_turn: Callable[[], None]) -> list[float]:
    """Record the time limit of every turn; the first one also does `first_turn`."""
    real, limits = cli.run_agent, []

    async def runner(*args: Any, **options: Any) -> Any:
        limits.append(args[5])
        result = await real(*args, **options)
        if len(limits) == 1:
            first_turn()
        return result

    monkeypatch.setattr(cli, "run_agent", runner)
    return limits


async def test_the_worker_fixes_its_failed_check_without_being_asked(tmp_path: Path) -> None:
    service, workspace = _service(tmp_path)
    _second_worker(service)
    result = await run(service, workspace, **PACKAGE, agent="auto", verbose=True)
    heard = result.pop("response")["result"]
    assert result["verification"]["status"] == "passed" and result["metrics"]["repair_attempts"] == 1
    assert (workspace / "new.py").read_text() == "42" and not (workspace / ISOLATION_DIR).exists()
    # It heard what failed, nobody else was needed, and the usage of both turns counts.
    assert heard.startswith("Verification 'check' failed") and "FAILED tests/test_new.py::test_answer" in heard
    assert result["routed_agent"] == "coder" and "fallback_chain" not in result
    assert result["metrics"]["output_tokens"] == 6 and result["session_handle"]


async def test_the_caller_can_switch_it_off(tmp_path: Path) -> None:
    service, workspace = _service(tmp_path)
    result = await run(service, workspace, **{**PACKAGE, "verify": {"command": "check", "repair_attempts": 0}})
    assert result["verification"]["status"] == "failed" and result["metrics"]["repair_attempts"] == 0
    assert result["summary"] == "first report" and result["session_handle"] and result["isolation"]["kept"]


async def test_a_worker_that_cannot_go_on_hands_over(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Also if the caller asks for a repair: it does not know which worker will take the package."""
    service, workspace = _service(tmp_path, pi_session_continuation=False)
    _second_worker(service)
    limits = _limits(monkeypatch, lambda: None)
    package = {**PACKAGE, "verify": {"command": "check", "repair_attempts": 1}, "agent": "auto"}
    result = await run(service, workspace, **package)
    assert result["verification"]["status"] == "passed" and result["routed_agent"] == "other"
    assert result["metrics"]["repair_attempts"] == 0 and len(result["fallback_chain"]) == 1 and len(limits) == 2


async def test_whoever_takes_over_gets_the_state_after_the_repair(tmp_path: Path) -> None:
    other = 'found = Path("new.py").read_text(); Path("new.py").write_text("42"); reply(found + prompt)'
    service, workspace = _service(tmp_path, STILL_WRONG, other)
    _second_worker(service)
    result = await run(service, workspace, **PACKAGE, agent="auto", verbose=True)
    response = result["response"]
    assert response["verification"]["status"] == "passed" and response["routed_agent"] == "other"
    assert response["result"][0] == "8" and "previous worker" in response["result"]
    assert "its acceptance check failed with this output" in response["result"]
    assert [(item["agent"], item["verification"]) for item in response["fallback_chain"]] == [("coder", "failed")]


async def test_only_the_last_check_is_reported(tmp_path: Path) -> None:
    service, workspace = _service(tmp_path)
    (workspace / "tests/test_old.py").write_text("def test_broken():\n    assert 0\n")
    verify = {"command": "check", "args": ["tests/test_new.py", "tests/test_old.py"]}
    check = (await run(service, workspace, **{**PACKAGE, "verify": verify}))["verification"]
    assert check["status"] == "passed" and check["known_failures"] == [OLD] and "new_failures" not in check


def _hanging(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *turns: str) -> tuple[Service, Path]:
    """The test waits for the right answer, so with a wrong one the check runs into its time limit."""
    waits = "print('1 passed in 0.01s', flush=True)\\n    while open('new.py').read() != '42': pass"
    waits = WORKER.replace("assert open('new.py').read() == '42'", waits)
    monkeypatch.setattr(sys.modules[__name__], "WORKER", waits)
    service, workspace = _service(tmp_path, *turns)
    commands = service.config.verification_commands
    commands["check"] = commands["check"].model_copy(update={"timeout_seconds": 3})
    return service, workspace


async def test_a_check_that_hangs_is_repaired_like_a_failed_one(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    service, workspace = _hanging(tmp_path, monkeypatch)
    result = await run(service, workspace, **PACKAGE, verbose=True)
    assert result["verification"]["status"] == "passed" and result["metrics"]["repair_attempts"] == 1
    heard = result["response"]["result"]
    assert heard.startswith("Verification 'check' was stopped after 3 seconds") and "hangs" in heard
    assert "Output until then:\n1 passed in 0.01s\n" in heard


async def test_the_first_result_stands_if_the_repair_of_a_hanging_check_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, workspace = _hanging(tmp_path, monkeypatch, STILL_WRONG)
    _repair_ends_with(monkeypatch, "acp_usage_limited")
    result = await run(service, workspace, **PACKAGE)
    assert result["ok"] is True and result["summary"] == "first report"
    assert result["verification"]["status"] == "timed_out"
    assert result["verification"]["repair_error"] == "acp_usage_limited"
    assert "tests" not in result["verification"]  # nobody knows what the rest would have done


@pytest.mark.parametrize("repairs", [0, 1])
async def test_work_that_hangs_is_not_applied(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, repairs: int) -> None:
    service, workspace = _hanging(tmp_path, monkeypatch, STILL_WRONG)
    result = await run(service, workspace, **{**PACKAGE, "verify": {"command": "check", "repair_attempts": repairs}})
    assert result["verification"]["status"] == "timed_out" and result["metrics"]["repair_attempts"] == repairs
    assert not (workspace / "new.py").exists()
    assert (workspace / result["isolation"]["kept"] / "new.py").read_text() == ("8" if repairs else "7")


async def test_whoever_takes_over_learns_that_the_check_never_finished(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, workspace = _hanging(tmp_path, monkeypatch, STILL_WRONG)
    _second_worker(service)
    result = await run(service, workspace, **PACKAGE, agent="auto", verbose=True)
    assert result["verification"]["status"] == "passed" and result["routed_agent"] == "other"
    heard = result["response"]["result"]
    assert "its acceptance check never finished; the check printed this until it was stopped:\n1 passed" in heard


async def test_work_is_kept_apart_if_the_check_cannot_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """That is not the fault of the worker, so nobody tries again. But nobody has checked the work either."""

    async def broken(*_: Any) -> tuple[None, str, str]:
        return None, "", "error"

    service, workspace = _service(tmp_path)
    _second_worker(service)
    monkeypatch.setattr(verification, "_run_command", broken)
    result = await run(service, workspace, **PACKAGE, agent="auto")
    assert result["verification"]["status"] == "error" and result["metrics"]["repair_attempts"] == 0
    assert result["routed_agent"] == "coder" and not (workspace / "new.py").exists()
    assert (workspace / result["isolation"]["kept"] / "new.py").read_text() == "7"


async def test_nothing_to_repair_in_a_read_only_package(tmp_path: Path) -> None:
    service, workspace = pi_service(tmp_path, "reply()", pi_session_continuation=True)
    verify = {"command": "check", "args": ["tests/test_missing.py"]}
    result = await run(service, workspace, write=False, verify=verify)
    assert result["verification"]["status"] == "failed" and result["metrics"]["repair_attempts"] == 0


# --- the repair turn itself goes wrong ----------------------------------------------------------------------------------


@pytest.mark.parametrize("code", ["timeout", "worker_stalled", "cli_failed", "acp_usage_limited"])
async def test_the_first_result_stands_if_the_repair_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: str
) -> None:
    service, workspace = _service(tmp_path, STILL_WRONG)
    _repair_ends_with(monkeypatch, code)
    result = await run(service, workspace, **PACKAGE)
    check = result["verification"]
    assert result["ok"] and check["status"] == "failed" and "test_answer" in check["output_tail"]
    assert check["repair_error"] == ("task_timeout" if code == "timeout" else code)
    assert result["summary"] == "first report" and "session_handle" not in result
    assert result["metrics"]["repair_attempts"] == 1 and result["metrics"]["output_tokens"] == 3
    assert (workspace / result["isolation"]["kept"] / "new.py").read_text() == "8" and not (workspace / "new.py").exists()
    report = service.telemetry.timeout_report(task_id=result["task_id"])
    assert report["tasks_with_timeout_events"] == (1 if code == "timeout" else 0)


async def test_a_used_up_allowance_in_the_repair_is_still_a_failed_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The next worker has to learn that somebody was there already, unlike after a worker that never started."""
    service, workspace = _service(tmp_path, STILL_WRONG)
    _second_worker(service)
    _repair_ends_with(monkeypatch, "acp_usage_limited")
    result = await run(service, workspace, **PACKAGE, agent="auto")
    assert result["verification"]["status"] == "passed" and result["routed_agent"] == "other"
    assert [(item["error"], item["verification"]) for item in result["fallback_chain"]] == [(None, "failed")]


async def test_a_repair_that_is_stopped_after_the_fix_counts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    service, workspace = _service(tmp_path)
    _repair_ends_with(monkeypatch, "worker_stalled")
    result = await run(service, workspace, **PACKAGE)
    check = result["verification"]
    assert result["ok"] and check["status"] == "passed" and check["worker_stopped"] == "worker_stalled"
    assert "repair_error" not in check and result["metrics"]["repair_attempts"] == 1
    assert (workspace / "new.py").read_text() == "42" and result["metrics"]["output_tokens"] == 3


async def test_a_crash_after_the_fix_stays_an_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """As in the first turn: the check passes, but nobody knows what the worker was about to do."""
    service, workspace = _service(tmp_path)
    _repair_ends_with(monkeypatch, "cli_failed", detail={"exit_code": 3})
    result = await run(service, workspace, **PACKAGE)
    assert not result["ok"] and result["error"] == {"code": "cli_failed", "detail": {"exit_code": 3}}
    assert result["verification"]["status"] == "passed" and result["metrics"]["output_tokens"] == 3
    assert result["isolation"]["applied"] == 0 and not (workspace / "new.py").exists()


async def test_a_closing_server_starts_nobody_else(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    service, workspace = _service(tmp_path, STILL_WRONG)
    _second_worker(service)
    _repair_ends_with(monkeypatch, "service_closed")
    result = await run(service, workspace, **PACKAGE, agent="auto")
    assert result["error"] == {"code": "service_closed"} and "fallback_chain" not in result


async def test_a_repair_cut_at_the_output_limit_goes_on(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    service, workspace = _service(tmp_path)
    real, prompts = cli.run_agent, []

    async def runner(*args: Any, **options: Any) -> Any:
        prompts.append(args[1])
        if len(prompts) == 2:
            raise BackendError("output_limit", session_id=options["resume_session_id"])
        return await real(*args, **options)

    monkeypatch.setattr(cli, "run_agent", runner)
    result = await run(service, workspace, **PACKAGE)
    assert result["verification"]["status"] == "passed" and result["metrics"]["repair_attempts"] == 1
    assert "stopped at the output limit" in prompts[2]


# --- time ---------------------------------------------------------------------------------------------------------------


async def test_both_turns_share_the_time_limit_of_the_worker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    service, workspace = _service(tmp_path)
    limits = _limits(monkeypatch, lambda: time.sleep(0.5))
    result = await run(service, workspace, **PACKAGE)
    assert result["verification"]["status"] == "passed"
    assert limits[0] == 30 and 0 < limits[1] <= 29.5


async def test_no_repair_without_time_left(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    service, workspace = _service(tmp_path, timeout=5)
    limits = _limits(monkeypatch, lambda: time.sleep(5))
    result = await run(service, workspace, **PACKAGE)
    assert result["verification"]["status"] == "failed" and "repair_error" not in result["verification"]
    assert len(limits) == 1 and result["metrics"]["repair_attempts"] == 0 and result["session_handle"]
