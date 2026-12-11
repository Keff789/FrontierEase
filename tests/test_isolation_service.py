"""Isolated write delegations: work in a private copy, apply only unchanged files, keep copies of failed work."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

from frontierease import cli
from frontierease.cli import AgentResult
from frontierease.config import AppConfig
from frontierease.errors import BackendError
from frontierease.isolation import ISOLATION_DIR
from frontierease.jobs import JobManager
from frontierease.service import Service
from frontierease.telemetry import TelemetryStore


def _python_bin() -> str:
    system_python = Path("/usr/bin/python3")
    return str(system_python.resolve()) if system_python.is_file() else sys.executable


def _service(tmp_path: Path, *, isolation: str = "copy") -> tuple[Service, Path]:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    py = _python_bin()
    data: dict[str, Any] = {
        "workspaces": [str(workspace)],
        "allow_write": True,
        "workspace_isolation": isolation,
        "max_parallel": 4,
        "providers": {"local": {"protocol": "cli"}},
        "models": {"m": {"name": "default", "provider": "local", "allowed_tasks": ["delegate"]}},
        "agents": {
            "coder": {
                "backend": "acp",
                "locality": "local",
                "executable": py,
                "acp_executable_sha256": "0" * 64,
                "models": ["m"],
            }
        },
        "verification_commands": {
            "check": {"argv": [py, "-c", "import pathlib,sys; sys.exit(0 if pathlib.Path('a.py').exists() else 3)"]}
        },
    }
    return Service(AppConfig.model_validate(data), TelemetryStore(tmp_path / "telemetry.sqlite3")), workspace


async def _run(service: Service, workspace: Path, **extra: Any) -> dict[str, Any]:
    jobs = JobManager.for_service(service)
    submitted = await jobs.submit({"agent": "coder", "workspace": str(workspace), "prompt": "p", "write": True, **extra})
    return await jobs.wait(submitted["job_id"], timeout_seconds=10)


async def test_worker_writes_in_copy_and_changes_are_applied(tmp_path: Path, monkeypatch) -> None:
    service, workspace = _service(tmp_path)
    (workspace / "keep.txt").write_text("old\n")
    seen: list[Path] = []

    async def runner(_agent: Any, _prompt: str, work_dir: Path, *_args: Any, **_kwargs: Any) -> AgentResult:
        seen.append(work_dir)
        assert not (work_dir / ISOLATION_DIR).exists()
        (work_dir / "a.py").write_text("print('ok')\n")
        (work_dir / "keep.txt").write_text("new\n")
        assert not (workspace / "a.py").exists()  # nothing reaches the real workspace while the job runs
        return AgentResult("done", "1.0", {})

    monkeypatch.setattr("frontierease.cli.run_agent", runner)
    result = await _run(service, workspace, verify={"command": "check"})
    assert result["ok"] and result["verification"]["status"] == "passed"
    assert seen[0].parent == workspace.resolve() / ISOLATION_DIR
    assert (workspace / "a.py").read_text() == "print('ok')\n"
    assert (workspace / "keep.txt").read_text() == "new\n"
    assert result["isolation"] == {"applied": 2}
    assert not (workspace / ISOLATION_DIR).exists()


async def test_concurrent_edit_is_a_conflict_and_copy_is_kept(tmp_path: Path, monkeypatch) -> None:
    service, workspace = _service(tmp_path)
    (workspace / "shared.py").write_text("base\n")

    async def runner(_agent: Any, _prompt: str, work_dir: Path, *_args: Any, **_kwargs: Any) -> AgentResult:
        (work_dir / "shared.py").write_text("mine\n")
        (work_dir / "a.py").write_text("x\n")
        (workspace / "shared.py").write_text("someone else\n")  # another package changed it meanwhile
        return AgentResult("done", "1.0", {})

    monkeypatch.setattr("frontierease.cli.run_agent", runner)
    result = await _run(service, workspace)
    assert (workspace / "shared.py").read_text() == "someone else\n"
    assert (workspace / "a.py").exists()
    isolation = result["isolation"]
    assert isolation["applied"] == 1 and isolation["conflicts"] == ["shared.py"]
    kept = workspace / isolation["kept"]
    assert (kept / "shared.py").read_text() == "mine\n"


async def test_failed_check_keeps_work_out_of_workspace(tmp_path: Path, monkeypatch) -> None:
    service, workspace = _service(tmp_path)

    async def runner(_agent: Any, _prompt: str, work_dir: Path, *_args: Any, **_kwargs: Any) -> AgentResult:
        (work_dir / "b.py").write_text("x\n")
        return AgentResult("done", "1.0", {})

    monkeypatch.setattr("frontierease.cli.run_agent", runner)
    result = await _run(service, workspace, verify={"command": "check"})
    assert result["verification"]["status"] == "failed"
    assert not (workspace / "b.py").exists()
    assert result["isolation"]["applied"] == 0 and "kept" in result["isolation"]


async def test_failed_run_is_not_applied(tmp_path: Path, monkeypatch) -> None:
    service, workspace = _service(tmp_path)

    async def runner(_agent: Any, _prompt: str, work_dir: Path, *_args: Any, **_kwargs: Any) -> AgentResult:
        (work_dir / "a.py").write_text("half\n")
        raise BackendError("cli_failed", failure_source="exit_status")

    monkeypatch.setattr("frontierease.cli.run_agent", runner)
    result = await _run(service, workspace)
    assert result["ok"] is False and not (workspace / "a.py").exists()
    assert result["isolation"]["kept"].startswith(ISOLATION_DIR + "/")


async def test_out_of_scope_changes_are_skipped(tmp_path: Path, monkeypatch) -> None:
    service, workspace = _service(tmp_path)
    (workspace / "mine").mkdir()

    async def runner(_agent: Any, _prompt: str, work_dir: Path, *_args: Any, **_kwargs: Any) -> AgentResult:
        (work_dir / "mine" / "a.py").write_text("x\n")
        (work_dir / "other.py").write_text("x\n")
        return AgentResult("done", "1.0", {})

    monkeypatch.setattr("frontierease.cli.run_agent", runner)
    result = await _run(service, workspace, paths=["mine"])
    assert (workspace / "mine" / "a.py").exists() and not (workspace / "other.py").exists()
    assert result["isolation"] == {"applied": 1, "skipped": ["other.py"]}


async def test_shared_mode_and_per_call_override(tmp_path: Path, monkeypatch) -> None:
    service, workspace = _service(tmp_path, isolation="shared")
    dirs: list[Path] = []

    async def runner(_agent: Any, _prompt: str, work_dir: Path, *_args: Any, **_kwargs: Any) -> AgentResult:
        dirs.append(work_dir)
        return AgentResult("done", "1.0", {})

    monkeypatch.setattr("frontierease.cli.run_agent", runner)
    first = await _run(service, workspace)
    second = await _run(service, workspace, isolate=True)
    assert dirs[0] == workspace.resolve() and dirs[1].parent.name == ISOLATION_DIR
    assert "isolation" not in first and second["isolation"] == {"applied": 0}


def test_sandbox_sees_linked_dependencies_read_only(tmp_path: Path) -> None:
    origin = tmp_path / "ws"
    (origin / ".venv").mkdir(parents=True)
    (origin / "node_modules").mkdir()
    copy = origin / ISOLATION_DIR / "job"
    copy.mkdir(parents=True)
    (copy / ".venv").symlink_to(origin / ".venv")
    (copy / "node_modules").symlink_to(tmp_path)  # planted link elsewhere: not exposed
    assert cli._linked_dependency_dirs(copy) == [origin / ".venv"]
    assert cli._linked_dependency_dirs(origin) == []
