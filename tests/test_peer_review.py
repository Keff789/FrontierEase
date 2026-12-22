"""Peer review before a write package returns: a fresh read-only session reviews the changes once."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Callable

import pytest

from frontierease import cli
from frontierease.cli import AgentResult
from frontierease.config import AppConfig
from frontierease.errors import BackendError
from frontierease.jobs import JobManager
from frontierease.mcp_server import _make_tools
from frontierease.service import OperationArguments, Service, _review_defects
from frontierease.telemetry import TaskMetrics, TelemetryStore

REVIEW_NOTES = "The acceptance check already passed; report only defects against the spec or clear bugs."
FIX_INSTRUCTION = "A reviewer found these possible defects."


def _python_bin() -> str:
    system_python = Path("/usr/bin/python3")
    if system_python.is_file():
        return str(system_python.resolve())
    return sys.executable


def _make_service(
    tmp_path: Path,
    *,
    continuation: bool = True,
    peer_review: bool = False,
    check: str = "pass",
) -> tuple[Service, Path]:
    workspace = tmp_path / "ws"
    workspace.mkdir(exist_ok=True)
    body = {
        "pass": "import pathlib,sys; sys.exit(0 if pathlib.Path('a.py').exists() else 1)",
        "needs_fix": "import pathlib,sys; sys.exit(0 if pathlib.Path('fixed.txt').exists() else 1)",
    }[check]
    data: dict[str, Any] = {
        "workspaces": [str(workspace)],
        "allow_write": True,
        "max_parallel": 2,
        "providers": {"local": {"protocol": "cli"}},
        "models": {"m": {"name": "default", "provider": "local", "allowed_tasks": ["delegate"]}},
        "agents": {
            "coder": {
                "backend": "acp",
                "locality": "local",
                "executable": _python_bin(),
                "acp_executable_sha256": "0" * 64,
                "models": ["m"],
                "acp_session_continuation": continuation,
                "peer_review": peer_review,
            }
        },
        "verification_commands": {"check": {"argv": [_python_bin(), "-c", body]}},
    }
    return Service(AppConfig.model_validate(data), TelemetryStore(tmp_path / "telemetry.sqlite3")), workspace


def _install(monkeypatch: pytest.MonkeyPatch, respond: Callable[[dict[str, Any]], AgentResult]) -> list[dict[str, Any]]:
    """Replace cli.run_agent with a recorder; the script sees each call before it happens."""
    calls: list[dict[str, Any]] = []

    async def fake_run_agent(
        _agent: Any,
        prompt: str,
        workspace: Path,
        write: bool,
        _model: Any,
        _timeout: float,
        *,
        endpoint: Any = None,
        resume_session_id: str | None = None,
        opencode_data_directory: Path | None = None,
        **_kwargs: Any,
    ) -> AgentResult:
        record = {
            "prompt": prompt,
            "workspace": workspace,
            "write": write,
            "endpoint": endpoint,
            "resume_session_id": resume_session_id,
            "opencode_data_directory": opencode_data_directory,
        }
        calls.append(record)
        return respond(record)

    monkeypatch.setattr(cli, "run_agent", fake_run_agent)
    return calls


def _install_verification(monkeypatch: pytest.MonkeyPatch, statuses: list[str]) -> list[str]:
    """Replace the sandboxed check execution with scripted results (this machine may lack user namespaces)."""
    seen: list[str] = []

    async def fake_run_verification(request: Any, *_: Any) -> dict[str, Any]:
        status = statuses[min(len(seen), len(statuses) - 1)]
        seen.append(status)
        return {
            "status": status,
            "command": request.command_id,
            "exit_code": 0 if status == "passed" else 1,
            "duration_ms": 5.0,
            "output_tail": "",
        }

    monkeypatch.setattr("frontierease.acceptance.run_verification", fake_run_verification)
    return seen


async def _run(service: Service, workspace: Path, **extra: Any) -> dict[str, Any]:
    from typing import cast

    args: dict[str, Any] = {"agent": "coder", "workspace": str(workspace), "prompt": "do work", "write": True}
    args.update(extra)
    return await service.execute("delegate", cast(OperationArguments, args))


async def test_clean_review_fixes_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    service, workspace = _make_service(tmp_path)

    def script(call: dict[str, Any]) -> AgentResult:
        seen.append(call)
        if len(seen) == 1:
            (workspace / "a.py").write_text("x\n")
            return AgentResult("worker done", "1.0", {"output_tokens": 10}, session_id="s1")
        return AgentResult("no defects", "1.0", {"output_tokens": 4}, session_id="r1")

    seen: list[dict[str, Any]] = []
    calls = _install(monkeypatch, script)
    res = await _run(service, workspace, peer_review=True)
    assert res["ok"] is True
    assert res["peer_review"] == {"status": "clean", "defects": 0}
    assert len(calls) == 2
    review = calls[1]
    assert review["write"] is False and review["resume_session_id"] is None
    assert "files: a.py" in review["prompt"]
    assert REVIEW_NOTES in review["prompt"]
    assert res["metrics"]["output_tokens"] == 14  # worker and review usage merged


async def test_review_prompt_carries_spec_and_scoped_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    service, workspace = _make_service(tmp_path)
    calls: list[dict[str, Any]] = []

    async def fake_run_agent(
        _agent: Any, prompt: str, ws: Path, write: bool, *_args: Any, **_kwargs: Any
    ) -> AgentResult:
        calls.append({"prompt": prompt, "write": write})
        if len(calls) == 1:
            (ws / "a.py").write_text("x\n")
            (ws / "other.py").write_text("x\n")
            return AgentResult("done", "1.0", {}, session_id="s1")
        return AgentResult("no defects", "1.0", {}, session_id="r1")

    monkeypatch.setattr(cli, "run_agent", fake_run_agent)
    res = await _run(
        service,
        workspace,
        peer_review=True,
        template="feature",
        vars={"spec": ".fe-specs/x.md", "tests": "tests/test_x.py", "files": "src/a.py"},
        paths=["a.py"],
    )
    assert res["peer_review"]["status"] == "clean"
    review_prompt = calls[1]["prompt"]
    assert "spec: .fe-specs/x.md" in review_prompt
    assert "files: a.py" in review_prompt and "other.py" not in review_prompt


async def test_defects_go_back_to_the_original_session_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    service, workspace = _make_service(tmp_path)

    def script(call: dict[str, Any]) -> AgentResult:
        n = len(seen)
        seen.append(call)
        if n == 0:
            (workspace / "a.py").write_text("x\n")
            return AgentResult("done", "1.0", {"output_tokens": 10}, session_id="s1")
        if n == 1:
            return AgentResult(
                "a.py:3 wrong boundary\nall good otherwise", "1.0", {"output_tokens": 4}, session_id="r1"
            )
        return AgentResult("fixed", "1.0", {"output_tokens": 2}, session_id="s1")

    seen: list[dict[str, Any]] = []
    calls = _install(monkeypatch, script)
    checks = _install_verification(monkeypatch, ["passed"])
    res = await _run(service, workspace, peer_review=True, verify={"command": "check"})
    assert res["ok"] is True
    assert res["peer_review"] == {"status": "fixed", "defects": 1}
    assert res["verification"]["status"] == "passed"
    assert checks == ["passed", "passed"]  # the acceptance check runs again after the fix turn
    assert res["metrics"]["repair_attempts"] == 0
    assert res["metrics"]["verification_ms"] == 10.0  # both durations are added up
    assert res["metrics"]["output_tokens"] == 16  # worker, review and fix usage merged
    assert len(calls) == 3
    fix = calls[2]
    assert fix["resume_session_id"] == "s1" and fix["write"] is True
    assert "a.py:3 wrong boundary" in fix["prompt"] and FIX_INSTRUCTION in fix["prompt"]


async def test_reverification_failure_is_fix_failed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    service, workspace = _make_service(tmp_path)

    def script(call: dict[str, Any]) -> AgentResult:
        seen.append(call)
        if len(seen) == 1:
            (workspace / "a.py").write_text("x\n")
            return AgentResult("done", "1.0", {}, session_id="s1")
        if len(seen) == 2:
            return AgentResult("a.py:1 off by one", "1.0", {}, session_id="r1")
        return AgentResult("fixed", "1.0", {}, session_id="s1")

    seen: list[dict[str, Any]] = []
    calls = _install(monkeypatch, script)
    checks = _install_verification(monkeypatch, ["passed", "failed"])
    res = await _run(service, workspace, peer_review=True, verify={"command": "check"})
    assert res["ok"] is True
    assert res["peer_review"] == {"status": "fix_failed", "defects": 1}
    assert res["verification"]["status"] == "failed"
    assert checks == ["passed", "failed"]
    assert len(calls) == 3


@pytest.mark.parametrize("still_good", [True, False])
async def test_a_fix_turn_that_breaks_off_does_not_lose_the_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, still_good: bool
) -> None:
    """It was accepted before. The check runs again, for the turn may have left half a change behind."""
    service, workspace = _make_service(tmp_path)

    def script(call: dict[str, Any]) -> AgentResult:
        seen.append(call)
        if len(seen) == 1:
            (workspace / "a.py").write_text("x\n")
            return AgentResult("done", "1.0", {"output_tokens": 10}, session_id="s1")
        if len(seen) == 2:
            return AgentResult("a.py:1 off by one", "1.0", {"output_tokens": 4}, session_id="r1")
        raise BackendError("worker_stalled", metrics=TaskMetrics(output_tokens=2))

    seen: list[dict[str, Any]] = []
    _install(monkeypatch, script)
    checks = _install_verification(monkeypatch, ["passed", "passed" if still_good else "failed"])
    res = await _run(service, workspace, peer_review=True, verify={"command": "check"})
    assert res["ok"] is True and res["result"] == "done" and len(checks) == 2
    assert res["peer_review"] == {"status": "fix_failed", "defects": 1}
    assert res["verification"]["status"] == checks[-1] and res["metrics"]["output_tokens"] == 16
    assert "session_handle" not in res  # nobody knows what the conversation looks like now


async def test_a_server_that_closes_during_the_fix_turn_says_so(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    service, workspace = _make_service(tmp_path)

    def script(call: dict[str, Any]) -> AgentResult:
        seen.append(call)
        if len(seen) == 1:
            (workspace / "a.py").write_text("x\n")
        if len(seen) == 3:
            raise BackendError("service_closed")
        return AgentResult("a.py:1 off by one", "1.0", {}, session_id="s1")

    seen: list[dict[str, Any]] = []
    _install(monkeypatch, script)
    checks = _install_verification(monkeypatch, ["passed"])
    res = await _run(service, workspace, peer_review=True, verify={"command": "check"})
    assert res["error"]["code"] == "service_closed" and checks == ["passed"]


async def test_failing_review_run_keeps_the_package(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    service, workspace = _make_service(tmp_path)

    def script(call: dict[str, Any]) -> AgentResult:
        seen.append(call)
        if len(seen) == 1:
            (workspace / "a.py").write_text("x\n")
            return AgentResult("done", "1.0", {}, session_id="s1")
        raise BackendError("cli_failed", failure_source="exit_status")

    seen: list[dict[str, Any]] = []
    calls = _install(monkeypatch, script)
    res = await _run(service, workspace, peer_review=True)
    assert res["ok"] is True
    assert res["peer_review"] == {"status": "review_failed"}
    assert len(calls) == 2  # no fix turn after a failing review


async def test_agent_without_continuation_is_skipped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    service, workspace = _make_service(tmp_path, continuation=False)

    def script(call: dict[str, Any]) -> AgentResult:
        (workspace / "a.py").write_text("x\n")
        return AgentResult("done", "1.0", {}, session_id="s1")

    calls = _install(monkeypatch, script)
    res = await _run(service, workspace, peer_review=True)
    assert res["ok"] is True
    assert res["peer_review"] == {"status": "skipped"}
    assert len(calls) == 1


async def test_missing_session_id_is_skipped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    service, workspace = _make_service(tmp_path)

    def script(call: dict[str, Any]) -> AgentResult:
        (workspace / "a.py").write_text("x\n")
        return AgentResult("done", "1.0", {})  # no session_id returned

    calls = _install(monkeypatch, script)
    res = await _run(service, workspace, peer_review=True)
    assert res["peer_review"] == {"status": "skipped"}
    assert len(calls) == 1


async def test_read_only_package_gets_no_review(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    service, workspace = _make_service(tmp_path)

    def script(call: dict[str, Any]) -> AgentResult:
        return AgentResult("answer", "1.0", {}, session_id="s1")

    calls = _install(monkeypatch, script)
    res = await _run(service, workspace, peer_review=True, write=False)
    assert res["ok"] is True
    assert res["peer_review"] == {"status": "skipped"}
    assert len(calls) == 1


async def test_no_changed_files_is_skipped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    service, workspace = _make_service(tmp_path)

    def script(call: dict[str, Any]) -> AgentResult:
        return AgentResult("done", "1.0", {}, session_id="s1")  # writes nothing

    calls = _install(monkeypatch, script)
    res = await _run(service, workspace, peer_review=True)
    assert res["peer_review"] == {"status": "skipped"}
    assert len(calls) == 1


async def test_false_overrides_the_agent_profile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    service, workspace = _make_service(tmp_path, peer_review=True)

    def script(call: dict[str, Any]) -> AgentResult:
        (workspace / "a.py").write_text("x\n")
        return AgentResult("done", "1.0", {}, session_id="s1")

    calls = _install(monkeypatch, script)
    res = await _run(service, workspace, peer_review=False)
    assert res["ok"] is True
    assert "peer_review" not in res
    assert len(calls) == 1


async def test_agent_profile_enables_without_argument(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    service, workspace = _make_service(tmp_path, peer_review=True)

    def script(call: dict[str, Any]) -> AgentResult:
        seen.append(call)
        if len(seen) == 1:
            (workspace / "a.py").write_text("x\n")
            return AgentResult("done", "1.0", {}, session_id="s1")
        return AgentResult("no defects", "1.0", {}, session_id="r1")

    seen: list[dict[str, Any]] = []
    calls = _install(monkeypatch, script)
    res = await _run(service, workspace)  # no peer_review argument; the profile turns it on
    assert res["peer_review"] == {"status": "clean", "defects": 0}
    assert len(calls) == 2


async def test_no_review_after_a_failed_check(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    service, workspace = _make_service(tmp_path)

    def script(call: dict[str, Any]) -> AgentResult:
        (workspace / "a.py").write_text("x\n")
        return AgentResult("done", "1.0", {}, session_id="s1")

    calls = _install(monkeypatch, script)
    _install_verification(monkeypatch, ["failed"])
    res = await _run(service, workspace, peer_review=True, verify={"command": "check", "repair_attempts": 0})
    assert res["verification"]["status"] == "failed"
    assert "peer_review" not in res
    assert len(calls) == 1


async def test_defect_count_is_capped_and_prose_ignored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    service, workspace = _make_service(tmp_path)
    lines = [f"a.py:{n} problem" for n in range(1, 19)]

    def script(call: dict[str, Any]) -> AgentResult:
        seen.append(call)
        if len(seen) == 1:
            (workspace / "a.py").write_text("x\n")
            return AgentResult("done", "1.0", {}, session_id="s1")
        if len(seen) == 2:
            return AgentResult("\n".join(lines) + "\n\nOverall the change looks good.", "1.0", {}, session_id="r1")
        return AgentResult("fixed", "1.0", {}, session_id="s1")

    seen: list[dict[str, Any]] = []
    calls = _install(monkeypatch, script)
    res = await _run(service, workspace, peer_review=True)
    assert res["peer_review"] == {"status": "fixed", "defects": 15, "defects_left_out": 3}
    fix_prompt = calls[2]["prompt"]
    assert "a.py:15 problem" in fix_prompt and "a.py:16 problem" not in fix_prompt
    assert "looks good" not in fix_prompt


async def test_job_projection_passes_peer_review_through(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    service, workspace = _make_service(tmp_path)

    def script(call: dict[str, Any]) -> AgentResult:
        seen.append(call)
        if len(seen) == 1:
            (workspace / "a.py").write_text("x\n")
            return AgentResult("done", "1.0", {}, session_id="s1")
        return AgentResult("no defects", "1.0", {}, session_id="r1")

    seen: list[dict[str, Any]] = []
    _install(monkeypatch, script)
    jobs = JobManager.for_service(service)
    submitted = await jobs.submit(
        {"agent": "coder", "workspace": str(workspace), "prompt": "p", "write": True, "peer_review": True}
    )
    projected = await jobs.wait(submitted["job_id"], timeout_seconds=10)
    assert projected["ok"] is True
    assert projected["peer_review"] == {"status": "clean", "defects": 0}

    plain = await jobs.submit({"agent": "coder", "workspace": str(workspace), "prompt": "p"})
    plain_result = await jobs.wait(plain["job_id"], timeout_seconds=10)
    assert "peer_review" not in plain_result


def test_delegation_tools_accept_peer_review() -> None:
    for tool in _make_tools(["coder"], ["check"]):
        if tool.name in {"delegate", "delegate_async", "delegate_blocking"}:
            assert tool.inputSchema["properties"]["peer_review"]["type"] == "boolean"


def test_review_defect_counting() -> None:
    assert _review_defects("  NO DEFECTS \n") == ([], 0)
    assert _review_defects("a.py:1 bad\n\nb.py:2 worse\nprose without a colon") == (["a.py:1 bad", "b.py:2 worse"], 0)
    many = [f"a.py:{n} x" for n in range(20)]
    assert _review_defects("\n".join(many)) == (many[:15], 5)
    # The reviewer may say itself that there is more.
    assert _review_defects("\n".join([*many[:15], "7 more defects: in b.py"])) == (many[:15], 7)
