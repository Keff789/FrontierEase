"""Shared-workspace fixes: failure detail, checks after a failed run, group-writable results, short listings."""

from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path
from typing import Any

import pytest

from frontierease import cli
from frontierease.config import AppConfig
from frontierease.errors import BackendError
from frontierease.jobs import JobManager
from frontierease.service import MAX_OUTSIDE_PATHS, Service, _make_group_writable
from frontierease.telemetry import TelemetryStore
from frontierease.workspace_changes import FileChange, snapshot



def _python_bin() -> str:
    # Checks run sandboxed; a system interpreter is visible there, a CI virtualenv may not be.
    system_python = Path("/usr/bin/python3")
    return str(system_python.resolve()) if system_python.is_file() else sys.executable


def _service(tmp_path: Path, *, group_writable: bool = False) -> tuple[Service, Path]:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    py = _python_bin()
    data: dict[str, Any] = {
        "workspaces": [str(workspace)],
        "allow_write": True,
        "workspace_group_writable": group_writable,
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


def test_cli_failure_names_failed_tools_without_provider_text() -> None:
    stdout = "\n".join(
        json.dumps(event)
        for event in (
            {"type": "step_start", "sessionID": "s"},
            {
                "type": "tool_use",
                "part": {"tool": "edit", "state": {"status": "error", "error": "permission denied: private-canary",
                                                     "input": {"filePath": "x.py"}}},
            },
            {"type": "text", "part": {"text": "done"}},
            {"type": "step_finish", "part": {"type": "step-finish", "reason": "stop"}},
        )
    )
    with pytest.raises(BackendError) as raised:
        cli._parse_cli_output(stdout, "opencode", 0)
    assert raised.value.code == "cli_failed"
    assert raised.value.detail == {"failed_tools": ["edit"], "tool_error_categories": ["permission"]}
    assert "private-canary" not in json.dumps(raised.value.detail)


def test_build_outputs_are_not_reported_as_changes(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.ts").write_text("x\n")
    for folder in ("dist", "build", "coverage", "test-results"):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / "font.woff2").write_bytes(b"\0")
    files = snapshot(tmp_path).files
    assert files is not None and set(files) == {"src/app.ts"}


def test_group_write_is_added_to_owned_results_only(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    (root / "pkg" / "sub").mkdir(parents=True)
    new = root / "pkg" / "sub" / "new.py"
    new.write_text("x\n")
    os.chmod(new, 0o644)
    os.chmod(root / "pkg", 0o755)
    os.chmod(root / "pkg" / "sub", 0o755)
    outside = tmp_path / "outside.txt"
    outside.write_text("x\n")
    os.chmod(outside, 0o644)
    (root / "link.py").symlink_to(outside)
    _make_group_writable(
        root,
        [
            FileChange("pkg/sub/new.py", "added", 1, 0),
            FileChange("link.py", "added", None, None),
            FileChange("gone.py", "deleted", 0, 1),
        ],
    )
    assert stat.S_IMODE(new.stat().st_mode) == 0o664
    assert stat.S_IMODE((root / "pkg" / "sub").stat().st_mode) == 0o775
    assert stat.S_IMODE((root / "pkg").stat().st_mode) == 0o775
    assert stat.S_IMODE(outside.stat().st_mode) == 0o644  # the link's target outside the workspace is untouched


async def test_failed_run_is_still_checked_and_files_made_group_writable(tmp_path: Path, monkeypatch) -> None:
    service, workspace = _service(tmp_path, group_writable=True)

    async def runner(*_args: Any, **_kwargs: Any):
        target = workspace / "a.py"
        target.write_text("print('ok')\n")
        os.chmod(target, 0o644)
        raise BackendError("cli_failed", failure_source="tool_event", detail={"failed_tools": ["bash"]})

    monkeypatch.setattr("frontierease.cli.run_agent", runner)
    jobs = JobManager.for_service(service)
    submitted = await jobs.submit(
        {"agent": "coder", "workspace": str(workspace), "prompt": "p", "write": True, "verify": {"command": "check"}}
    )
    result = await jobs.wait(submitted["job_id"], timeout_seconds=10)
    assert result["ok"] is False
    assert result["error"]["code"] == "cli_failed" and result["error"]["detail"] == {"failed_tools": ["bash"]}
    assert result["verification"]["status"] == "passed"
    assert stat.S_IMODE((workspace / "a.py").stat().st_mode) & stat.S_IWGRP


async def test_unrelated_changes_are_sampled(tmp_path: Path, monkeypatch) -> None:
    service, workspace = _service(tmp_path)
    (workspace / "mine").mkdir()

    async def runner(*_args: Any, **_kwargs: Any):
        from frontierease.cli import AgentResult

        (workspace / "mine" / "a.py").write_text("x\n")
        for index in range(MAX_OUTSIDE_PATHS + 5):
            (workspace / f"other{index}.txt").write_text("x\n")
        return AgentResult("done", "1.0", {})

    monkeypatch.setattr("frontierease.cli.run_agent", runner)
    jobs = JobManager.for_service(service)
    submitted = await jobs.submit(
        {"agent": "coder", "workspace": str(workspace), "prompt": "p", "write": True, "paths": ["mine"]}
    )
    result = await jobs.wait(submitted["job_id"], timeout_seconds=10)
    assert [item["path"] for item in result["changed_files"]] == ["mine/a.py"]
    assert len(result["outside_paths"]) == MAX_OUTSIDE_PATHS
    assert result["outside_paths_total"] == MAX_OUTSIDE_PATHS + 5
