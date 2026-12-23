"""Deterministic tests for server-side acceptance checks and single-repair continuation."""

from __future__ import annotations

import json
import sqlite3
import sys
import time
import uuid
from pathlib import Path
from typing import Any

import psutil
import pytest

from frontierease.cli import AgentResult
from frontierease.config import AppConfig
from frontierease.errors import BackendError
from frontierease.jobs import JobManager
from frontierease.mcp_server import _make_tools, make_server
from frontierease.service import OperationArguments, Service
from frontierease.telemetry import TelemetryStore
from frontierease.usage.autoeval import sync_telemetry
from frontierease.usage.evalstore import EvaluationStore
from frontierease.verification import run_verification, tail_output, validate_verification


def _python_bin() -> str:
    system_python = Path("/usr/bin/python3")
    if system_python.is_file():
        return str(system_python.resolve())
    return sys.executable


def _make_service(
    tmp_path: Path,
    *,
    verification_commands: dict[str, Any] | None = None,
    acp_continuation: bool = False,
) -> tuple[Service, Path]:
    workspace = tmp_path / "ws"
    workspace.mkdir(exist_ok=True)
    agent_cfg: dict[str, Any] = {
        "backend": "acp",
        "locality": "local",
        "executable": _python_bin(),
        "acp_executable_sha256": "0" * 64,
        "models": ["coder-model"],
        "acp_session_continuation": acp_continuation,
    }
    data: dict[str, Any] = {
        "workspaces": [str(workspace)],
        "allow_write": True,
        "max_parallel": 2,
        "providers": {"local": {"protocol": "cli"}},
        "models": {"coder-model": {"name": "default", "provider": "local", "allowed_tasks": ["delegate"]}},
        "agents": {"coder": agent_cfg},
        "verification_commands": verification_commands or {},
    }
    return Service(AppConfig.model_validate(data), TelemetryStore(tmp_path / "telemetry.sqlite3")), workspace


def test_tail_output_limits_lines_and_bytes() -> None:
    lines = "\n".join(f"line-{idx:02d}" for idx in range(30))
    tailed = tail_output(lines, max_bytes=4000, max_lines=20)
    assert tailed.splitlines() == [f"line-{idx:02d}" for idx in range(10, 30)]

    byte_limited = tail_output(lines, max_bytes=20, max_lines=20)
    assert len(byte_limited.encode("utf-8")) <= 20
    assert byte_limited.endswith("line-29")


async def test_verification_passed_and_autoeval(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    py = _python_bin()
    service, workspace = _make_service(
        tmp_path,
        verification_commands={
            "unit": {"argv": [py, "-c", "print('all-green')"], "max_output_bytes": 200},
        },
    )

    async def fake_run_agent(*_args: Any, **_kwargs: Any) -> AgentResult:
        return AgentResult(
            text="CHANGED: a.py\nCHECKS: none\nOPEN: none",
            agent_version="1.0",
            metrics={"output_tokens": 5},
        )

    monkeypatch.setattr("frontierease.cli.run_agent", fake_run_agent)
    jobs = JobManager.for_service(service)

    submitted = await jobs.submit(
        {
            "agent": "coder",
            "workspace": str(workspace),
            "prompt": "do work",
            "verify": {"command": "unit"},
        }
    )
    projected = await jobs.wait(submitted["job_id"])
    assert projected["ok"] is True
    assert projected["verification"]["status"] == "passed"
    assert projected["verification"]["command"] == "unit"
    assert projected["verification"]["exit_code"] == 0
    assert projected["verification"]["output_tail"] == "all-green"
    assert projected["metrics"]["verification_status"] == "passed"
    assert projected["metrics"]["repair_attempts"] == 0

    eval_store = EvaluationStore(tmp_path / "usage.sqlite3")
    sync_telemetry(service.telemetry, eval_store)
    qualities = [q for q in eval_store.quality(task_id=projected["task_id"]) if q.dimension == "acceptance_tests"]
    assert len(qualities) == 1
    assert qualities[0].subject == "worker_result"
    assert qualities[0].mandatory is True
    assert qualities[0].gate_passed is True
    assert qualities[0].basis == "measured"
    assert qualities[0].evaluator == "frontierease-verify:unit"

    dispositions = eval_store.dispositions(task_id=projected["task_id"])
    assert len(dispositions) == 1
    assert dispositions[0].artifact_correct is True
    assert dispositions[0].first_pass is True

    # Without verify, projection remains not_performed
    plain_job = await jobs.submit({"agent": "coder", "workspace": str(workspace), "prompt": "no verify"})
    plain_proj = await jobs.wait(plain_job["job_id"])
    assert plain_proj["verification"] == "not_performed"


async def test_verification_failed_excludes_output_from_telemetry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    py = _python_bin()
    secret_marker = "UNIQUE_VERIFY_OUTPUT_LINE"
    service, workspace = _make_service(
        tmp_path,
        verification_commands={
            "lint": {"argv": [py, "-c", f"import sys; print('{secret_marker}'); sys.exit(2)"]},
        },
    )

    async def fake_run_agent(*_args: Any, **_kwargs: Any) -> AgentResult:
        return AgentResult(text="done", agent_version="1.0", metrics={})

    monkeypatch.setattr("frontierease.cli.run_agent", fake_run_agent)
    res = await service.execute(
        "delegate",
        {
            "agent": "coder",
            "workspace": str(workspace),
            "prompt": "lint",
            "verify": {"command": "lint"},
        },
    )
    assert res["ok"] is True
    assert res["verification"]["status"] == "failed"
    assert res["verification"]["exit_code"] == 2
    assert secret_marker in res["verification"]["output_tail"]

    with sqlite3.connect(str(tmp_path / "telemetry.sqlite3")) as conn:
        rows = conn.execute("SELECT metrics_json FROM tasks").fetchall()
    assert len(rows) == 1
    assert secret_marker not in rows[0][0]
    metrics_dict = json.loads(rows[0][0])
    assert metrics_dict["verification_status"] == "failed"
    assert "output_tail" not in metrics_dict

    eval_store = EvaluationStore(tmp_path / "usage.sqlite3")
    sync_telemetry(service.telemetry, eval_store)
    dispositions = eval_store.dispositions(task_id=res["task_id"])
    assert dispositions[0].artifact_correct is False


@pytest.mark.parametrize(
    ("script", "seconds", "status", "shown", "end"),
    [
        ("import time; print('at step 3', flush=True); time.sleep(60)", 5, "timed_out", "at step 3", "at step 3"),
        # The limit may cut the last line anywhere.
        ("while True: print('again')", 60, "failed", "again\nagain\n", "\nStopped: more than 2097152 bytes of output."),
    ],
)
async def test_a_stopped_check_shows_how_far_it_came(
    tmp_path: Path, script: str, seconds: int, status: str, shown: str, end: str
) -> None:
    command = {"argv": [_python_bin(), "-c", script], "timeout_seconds": seconds}
    service, workspace = _make_service(tmp_path, verification_commands={"check": command})
    report = await run_verification(validate_verification({"command": "check"}, service.config, workspace), workspace)
    assert report["status"] == status and report["exit_code"] is None
    assert shown in report["output_tail"] and report["output_tail"].endswith(end)


async def test_verification_timeout_kills_child_process(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    py = _python_bin()
    pid_file = tmp_path / "ws" / "child.pid"
    marker = f"fe-verify-{uuid.uuid4().hex}"
    script = (
        "import pathlib, subprocess, sys, time; "
        f"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)', {marker!r}]); "
        f"pathlib.Path({str(pid_file)!r}).write_text(str(p.pid)); "
        "time.sleep(30)"
    )
    service, workspace = _make_service(
        tmp_path,
        verification_commands={
            "slow": {"argv": [py, "-c", script], "timeout_seconds": 0.3},
        },
    )

    async def fake_run_agent(*_args: Any, **_kwargs: Any) -> AgentResult:
        return AgentResult(text="done", agent_version="1.0", metrics={})

    monkeypatch.setattr("frontierease.cli.run_agent", fake_run_agent)
    res = await service.execute(
        "delegate",
        {
            "agent": "coder",
            "workspace": str(workspace),
            "prompt": "run slow",
            "verify": {"command": "slow"},
        },
    )
    assert res["ok"] is True
    assert res["verification"]["status"] == "timed_out"
    assert res["verification"]["exit_code"] is None

    # PIDs inside a bwrap PID namespace mean nothing on the host, so match the child by a unique marker.
    def survivors() -> list[int]:
        found = []
        for proc in psutil.process_iter(["pid", "cmdline"]):
            if marker in (proc.info["cmdline"] or []):
                found.append(proc.info["pid"])
        return found

    if pid_file.exists():
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and survivors():
            time.sleep(0.05)
        assert not survivors()


async def test_invalid_verification_rejects_without_running_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    py = _python_bin()
    sub_ws = tmp_path / "ws" / "sub"
    sub_ws.mkdir(parents=True)
    service, workspace = _make_service(
        tmp_path,
        verification_commands={
            "noargs": {"argv": [py, "-c", "print('ok')"], "allow_args": False},
            "withargs": {
                "argv": [py, "-c", "import sys; print(sys.argv[1])"],
                "allow_args": True,
                "allowed_flags": ["-k"],
            },
            "scoped": {"argv": [py, "-c", "print('ok')"], "workspaces": [str(sub_ws)]},
        },
        acp_continuation=False,
    )

    worker_calls = 0

    async def fake_run_agent(*_args: Any, **_kwargs: Any) -> AgentResult:
        nonlocal worker_calls
        worker_calls += 1
        return AgentResult(text="ok", agent_version="1.0", metrics={})

    monkeypatch.setattr("frontierease.cli.run_agent", fake_run_agent)

    bad_verifies: list[Any] = [
        {"command": "unknown"},
        {"command": "noargs", "args": ["foo"]},
        {"command": "withargs", "args": ["foo;rm"]},
        {"command": "withargs", "args": ["$(id)"]},
        {"command": "withargs", "args": ["-v"]},
        {"command": "noargs", "repair_attempts": 2},
        {"command": "noargs", "repair_attempts": True},
        {"command": "scoped"},
    ]
    for bad in bad_verifies:
        args: OperationArguments = {
            "agent": "coder",
            "workspace": str(workspace),
            "prompt": "test",
            "verify": bad,
        }
        res = await service.execute("delegate", args)
        assert res["ok"] is False
        assert res["error"]["code"] == "invalid_verification"
    assert worker_calls == 0

    # Allowed flag and positional arg work and pass literally without shell interpretation
    ok_res = await service.execute(
        "delegate",
        {
            "agent": "coder",
            "workspace": str(workspace),
            "prompt": "test",
            "verify": {"command": "withargs", "args": ["-k"]},
        },
    )
    assert ok_res["ok"] is True
    assert ok_res["verification"]["status"] == "passed"
    assert ok_res["verification"]["output_tail"] == "-k"
    assert worker_calls == 1


async def test_verification_repair_attempt_with_continuation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    py = _python_bin()
    service, workspace = _make_service(
        tmp_path,
        verification_commands={
            "check": {
                "argv": [py, "-c", "import pathlib, sys; sys.exit(0 if pathlib.Path('fixed.txt').exists() else 1)"],
            },
        },
        acp_continuation=True,
    )

    prompts_seen: list[tuple[str, str | None]] = []

    async def fake_run_agent(
        _agent: Any,
        prompt: str,
        ws: Path,
        _write: bool,
        _model: Any,
        _timeout: float,
        *,
        resume_session_id: str | None = None,
        **_kwargs: Any,
    ) -> AgentResult:
        prompts_seen.append((prompt, resume_session_id))
        if resume_session_id is None:
            return AgentResult(text="first try", agent_version="1.0", metrics={"output_tokens": 10}, session_id="s1")
        (ws / "fixed.txt").write_text("ok\n", encoding="utf-8")
        return AgentResult(text="repaired", agent_version="1.0", metrics={"output_tokens": 7}, session_id="s2")

    monkeypatch.setattr("frontierease.cli.run_agent", fake_run_agent)
    res = await service.execute(
        "delegate",
        {
            "agent": "coder",
            "workspace": str(workspace),
            "prompt": "fix bug",
            "write": True,
            "verify": {"command": "check", "repair_attempts": 1},
        },
    )
    assert res["ok"] is True
    assert res["verification"]["status"] == "passed"
    assert res["metrics"]["repair_attempts"] == 1
    assert res["metrics"]["output_tokens"] == 17
    assert len(prompts_seen) == 2
    assert prompts_seen[1][1] == "s1"
    assert "Verification 'check' failed, so your work is not accepted yet." in prompts_seen[1][0]

    eval_store = EvaluationStore(tmp_path / "usage.sqlite3")
    sync_telemetry(service.telemetry, eval_store)
    interventions = eval_store.interventions(task_id=res["task_id"])
    assert [item.kind for item in interventions] == ["worker_self_correction"]
    dispositions = eval_store.dispositions(task_id=res["task_id"])
    assert dispositions[0].artifact_correct is True
    assert dispositions[0].first_pass is False


@pytest.mark.parametrize("agents", [{"agent": "gone"}, {"agent": "off"}, {"agent": "auto"}, {"fallback_agent": "off"}])
def test_a_package_nobody_can_take_is_refused_before_it_waits(tmp_path: Path, agents: dict[str, str]) -> None:
    service, workspace = _make_service(tmp_path, verification_commands={"check": {"argv": [_python_bin(), "-c", "pass"]}})
    coder = service.config.agents["coder"]
    service.config.agents["off"] = coder.model_copy(update={"enabled": False})
    package = {"agent": "coder", "workspace": str(workspace), "write": True, "verify": {"command": "check"}}
    service.precheck_verification(package)
    with pytest.raises(BackendError, match="agent_unavailable"):  # "auto": no worker of this profile is in the pool
        service.precheck_verification({**package, **agents})


def test_mcp_schema_supports_verify(tmp_path: Path) -> None:
    service, _ = _make_service(tmp_path, verification_commands={"check": {"argv": [_python_bin(), "-c", "pass"]}})
    make_server(service)
    for tool_name in ("delegate", "delegate_async", "delegate_blocking"):
        tool = next(t for t in _make_tools(["worker"], ["pytest"]) if t.name == tool_name)
        assert "verify" in tool.inputSchema["properties"]
        verify_schema = tool.inputSchema["properties"]["verify"]
        repair = verify_schema["properties"]["repair_attempts"]
        assert repair["enum"] == [0, 1]
        # The schema has to tell callers what really happens without the argument.
        assert repair["default"] == validate_verification({"command": "check"}, service.config, tmp_path).repair_attempts


def test_verify_lists_configured_commands_and_is_absent_without_any() -> None:
    with_checks = {t.name: t for t in _make_tools(["worker"], ["lint", "pytest"])}
    assert with_checks["delegate_async"].inputSchema["properties"]["verify"]["properties"]["command"]["enum"] == [
        "lint",
        "pytest",
    ]
    without = {t.name: t for t in _make_tools(["worker"])}
    assert "verify" not in without["delegate_blocking"].inputSchema["properties"]


@pytest.mark.skipif(
    sys.platform != "linux" or not Path("/usr/bin/bwrap").exists() or not Path("/usr/bin/python3").exists(),
    reason="needs Linux bubblewrap and a system Python",
)
@pytest.mark.parametrize("mounted", [False, True])
async def test_read_only_paths_make_checker_tools_visible_in_the_sandbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mounted: bool
) -> None:
    tools = tmp_path / "checker"
    tools.mkdir()
    (tools / "check.py").write_text("import pathlib\nassert pathlib.Path('done.txt').exists()\n")
    command: dict[str, Any] = {"argv": ["/usr/bin/python3", "-I", str(tools / "check.py")]}
    if mounted:
        command["read_only_paths"] = [str(tools)]
    service, workspace = _make_service(tmp_path, verification_commands={"check": command})
    (workspace / "done.txt").write_text("x")

    async def fake_run_agent(*_args: Any, **_kwargs: Any) -> AgentResult:
        return AgentResult(text="done", agent_version="1.0", metrics={})

    monkeypatch.setattr("frontierease.cli.run_agent", fake_run_agent)
    res = await service.execute(
        "delegate", {"agent": "coder", "workspace": str(workspace), "prompt": "p", "verify": {"command": "check"}}
    )
    assert res["verification"]["status"] == ("passed" if mounted else "failed")


def test_read_only_paths_must_be_existing_directories(tmp_path: Path) -> None:
    for bad in ("relative", "/", str(tmp_path / "missing")):
        with pytest.raises(ValueError):
            _make_service(tmp_path, verification_commands={"c": {"argv": ["/usr/bin/true"], "read_only_paths": [bad]}})


def test_precheck_rejects_bad_verify_before_submission_and_explains_rules(tmp_path: Path) -> None:
    service, workspace = _make_service(
        tmp_path,
        verification_commands={"pytest": {"argv": ["/usr/bin/true"], "allow_args": True, "allowed_flags": ["-q"]}},
    )
    base = {"agent": "coder", "workspace": str(workspace), "prompt": "p"}
    service.precheck_verification(base)  # no verify: nothing to check
    service.precheck_verification({**base, "verify": {"command": "pytest", "args": ["-q", "tests"]}})
    for bad in ({"command": "pytest", "args": ["-x"]}, {"command": "missing"}):
        with pytest.raises(BackendError, match="^invalid_verification$"):
            service.precheck_verification({**base, "verify": bad})
    assert service.verification_rules() == {"pytest": {"allow_args": True, "allowed_flags": ["-q"]}}
