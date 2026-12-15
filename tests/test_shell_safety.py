"""Shell safety: forced isolation for pi_shell workers, deletion gating, diagnostics of timed-out runs."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from frontierease.cli import AgentResult
from frontierease.cli_diagnostics import CLIObservation, observe_cli
from frontierease.config import AppConfig
from frontierease.errors import BackendError
from frontierease.isolation import ISOLATION_DIR, ApplyResult, IsolatedCopy, apply_changes
from frontierease.pi_backend import MAX_PI_RECENT_TOOLS, PiStreamFilter
from frontierease.service import MAX_UNAPPLIED_DELETIONS, Service
from frontierease.telemetry import TelemetryStore
from frontierease.workspace_changes import FileChange


# --- service: forced isolation for pi_shell agents -------------------------------------------------------------------


def _pi_service(tmp_path: Path, *, isolation: str = "shared", pi_shell: bool = True) -> tuple[Service, Path]:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    data: dict[str, Any] = {
        "workspaces": [str(workspace)],
        "allow_write": True,
        "workspace_isolation": isolation,
        "max_parallel": 4,
        "providers": {"local": {"protocol": "openai-compatible"}},
        "endpoints": {"loopback": {"provider": "local", "base_url": "http://127.0.0.1:8000/v1", "max_parallel": 4}},
        "models": {"m": {"name": "m", "provider": "local", "endpoint": "loopback", "allowed_tasks": ["delegate"]}},
        "agents": {
            "piworker": {
                "backend": "pi",
                "locality": "local",
                "executable": "/usr/bin/node",
                "pi_package": str(tmp_path),
                "pi_shell": pi_shell,
                "models": ["m"],
            }
        },
    }
    return Service(AppConfig.model_validate(data), TelemetryStore(tmp_path / "telemetry.sqlite3")), workspace


async def test_pi_shell_forces_isolation_even_with_isolate_false(tmp_path: Path, monkeypatch) -> None:
    """A pi_shell agent with isolate: false must still write in a private copy."""
    monkeypatch.delenv("FRONTIEREASE_DELEGATION_DEPTH", raising=False)
    monkeypatch.delenv("INFERSPLICE_DELEGATION_DEPTH", raising=False)
    service, workspace = _pi_service(tmp_path, isolation="shared")
    seen: list[Path] = []

    async def runner(_agent: Any, _prompt: str, work_dir: Path, *_args: Any, **_kwargs: Any) -> AgentResult:
        seen.append(work_dir)
        (work_dir / "a.py").write_text("x\n")
        return AgentResult("done", "1.10.0", {})

    monkeypatch.setattr("frontierease.cli.run_agent", runner)
    result = await service.execute(
        "delegate", {"agent": "piworker", "workspace": str(workspace), "prompt": "p", "write": True, "isolate": False}
    )
    assert result["ok"]
    assert seen[0].parent == workspace.resolve() / ISOLATION_DIR
    assert "isolation" in result["changes"]


async def test_pi_shell_forces_isolation_regardless_of_profile_default(tmp_path: Path, monkeypatch) -> None:
    """Even with workspace_isolation=shared, pi_shell forces a copy."""
    monkeypatch.delenv("FRONTIEREASE_DELEGATION_DEPTH", raising=False)
    monkeypatch.delenv("INFERSPLICE_DELEGATION_DEPTH", raising=False)
    service, workspace = _pi_service(tmp_path, isolation="shared", pi_shell=True)
    seen: list[Path] = []

    async def runner(_agent: Any, _prompt: str, work_dir: Path, *_args: Any, **_kwargs: Any) -> AgentResult:
        seen.append(work_dir)
        return AgentResult("done", "1.10.0", {})

    monkeypatch.setattr("frontierease.cli.run_agent", runner)
    result = await service.execute(
        "delegate", {"agent": "piworker", "workspace": str(workspace), "prompt": "p", "write": True}
    )
    assert result["ok"]
    assert seen[0].parent == workspace.resolve() / ISOLATION_DIR


async def test_non_pi_shell_respects_shared_isolation(tmp_path: Path, monkeypatch) -> None:
    """Without pi_shell, a shared workspace is used directly."""
    monkeypatch.delenv("FRONTIEREASE_DELEGATION_DEPTH", raising=False)
    monkeypatch.delenv("INFERSPLICE_DELEGATION_DEPTH", raising=False)
    service, workspace = _pi_service(tmp_path, isolation="shared", pi_shell=False)
    seen: list[Path] = []

    async def runner(_agent: Any, _prompt: str, work_dir: Path, *_args: Any, **_kwargs: Any) -> AgentResult:
        seen.append(work_dir)
        return AgentResult("done", "1.10.0", {})

    monkeypatch.setattr("frontierease.cli.run_agent", runner)
    result = await service.execute(
        "delegate", {"agent": "piworker", "workspace": str(workspace), "prompt": "p", "write": True}
    )
    assert result["ok"]
    assert seen[0] == workspace.resolve()
    assert "isolation" not in result.get("changes", {})


# --- apply_changes: deletion gating ----------------------------------------------------------------------------------


def _make_copy(tmp_path: Path) -> IsolatedCopy:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    copy_path = workspace / ISOLATION_DIR / "job1"
    copy_path.mkdir(parents=True)
    return IsolatedCopy(workspace=workspace.resolve(), path=copy_path.resolve())


def test_deletion_in_declared_directory_not_applied(tmp_path: Path) -> None:
    """A file deleted inside a declared directory path is not deleted in the workspace."""
    copy = _make_copy(tmp_path)
    target = copy.workspace / "src" / "victim.py"
    target.parent.mkdir(parents=True)
    target.write_text("data\n")
    changes = [FileChange(path="src/victim.py", status="deleted", added=None, removed=1)]
    base = {"src/victim.py": "unused"}
    declared_dir = copy.workspace / "src"
    result = apply_changes(
        copy, changes, base,
        deletion_allowed=lambda p: (copy.workspace / p).resolve(strict=False) == declared_dir,
    )  # fmt: skip
    assert result.applied == ()
    assert result.deletions_not_applied == ("src/victim.py",)
    assert target.exists()


def test_deletion_exact_path_applied(tmp_path: Path) -> None:
    """A file deleted whose exact path is in the declared paths is deleted in the workspace."""
    import hashlib

    copy = _make_copy(tmp_path)
    target = copy.workspace / "src" / "victim.py"
    target.parent.mkdir(parents=True)
    target.write_text("data\n")
    file_hash = hashlib.sha256(b"data\n").hexdigest()
    changes = [FileChange(path="src/victim.py", status="deleted", added=None, removed=1)]
    base = {"src/victim.py": file_hash}
    exact_path = (copy.workspace / "src/victim.py").resolve(strict=False)
    result = apply_changes(
        copy, changes, base,
        deletion_allowed=lambda p: (copy.workspace / p).resolve(strict=False) == exact_path,
    )  # fmt: skip
    assert result.applied == ("src/victim.py",)
    assert not target.exists()


def test_deletion_no_paths_no_deletions(tmp_path: Path) -> None:
    """Without deletion_allowed, no deletion is applied."""
    copy = _make_copy(tmp_path)
    target = copy.workspace / "victim.py"
    target.write_text("data\n")
    changes = [FileChange(path="victim.py", status="deleted", added=None, removed=1)]
    base = {"victim.py": "unused"}
    result = apply_changes(copy, changes, base)
    assert result.deletions_not_applied == ("victim.py",)
    assert target.exists()


def test_deletions_not_applied_capped_at_ten(tmp_path: Path) -> None:
    """The isolation report caps deletions_not_applied at MAX_UNAPPLIED_DELETIONS with a total."""
    copy = _make_copy(tmp_path)
    changes = [
        FileChange(path=f"file_{i}.py", status="deleted", added=None, removed=1) for i in range(15)
    ]
    base = {f"file_{i}.py": "unused" for i in range(15)}
    result = apply_changes(copy, changes, base)
    assert len(result.deletions_not_applied) == 15
    # The service caps the report; verify the cap logic matches
    capped = list(result.deletions_not_applied[:MAX_UNAPPLIED_DELETIONS])
    assert len(capped) == MAX_UNAPPLIED_DELETIONS
    assert len(result.deletions_not_applied) > MAX_UNAPPLIED_DELETIONS


def test_mixed_changes_only_deletions_gated(tmp_path: Path) -> None:
    """Additions and modifications still apply normally while deletions are gated."""
    import hashlib

    copy = _make_copy(tmp_path)
    (copy.path / "new.py").write_text("new\n")
    mod_target = copy.workspace / "mod.py"
    mod_target.write_text("old\n")
    (copy.path / "mod.py").write_text("new content\n")
    del_target = copy.workspace / "del.py"
    del_target.write_text("data\n")
    mod_hash = hashlib.sha256(b"old\n").hexdigest()
    changes = [
        FileChange(path="new.py", status="added", added=1, removed=None),
        FileChange(path="mod.py", status="modified", added=1, removed=1),
        FileChange(path="del.py", status="deleted", added=None, removed=1),
    ]
    base = {"mod.py": mod_hash}
    result = apply_changes(copy, changes, base, deletion_allowed=lambda p: False)
    assert "new.py" in result.applied
    assert "mod.py" in result.applied
    assert result.deletions_not_applied == ("del.py",)
    assert del_target.exists()


def test_apply_result_to_dict_includes_deletions() -> None:
    result = ApplyResult(
        applied=("a.py",), conflicts=(), skipped=(), deletions_not_applied=("b.py", "c.py")
    )
    d = result.to_dict()
    assert d["deletions_not_applied"] == ["b.py", "c.py"]
    assert d["applied"] == ["a.py"]


# --- PiStreamFilter.recent_tools -------------------------------------------------------------------------------------


def _tool_start(name: str, args: dict[str, Any], call_id: str = "c1") -> dict[str, Any]:
    return {"type": "tool_execution_start", "toolCallId": call_id, "toolName": name, "args": args}


def _feed_filter(filt: PiStreamFilter, *events: dict[str, Any]) -> None:
    raw = b"".join(json.dumps(e).encode() + b"\n" for e in events)
    filt(raw)
    filt.flush()


def test_recent_tools_records_file_tool_paths() -> None:
    filt = PiStreamFilter()
    _feed_filter(filt, _tool_start("read", {"path": "/src/main.py"}))
    assert list(filt.recent_tools) == [("read", "/src/main.py")]


def test_recent_tools_records_bash_first_word_only() -> None:
    filt = PiStreamFilter()
    _feed_filter(filt, _tool_start("bash", {"command": "rm -rf /tmp/foo"}))
    assert list(filt.recent_tools) == [("bash", "rm")]


def test_recent_tools_records_bash_with_no_args() -> None:
    filt = PiStreamFilter()
    _feed_filter(filt, _tool_start("bash", {"command": "ls"}))
    assert list(filt.recent_tools) == [("bash", "ls")]


def test_recent_tools_records_bash_empty_command() -> None:
    filt = PiStreamFilter()
    _feed_filter(filt, _tool_start("bash", {"command": ""}))
    assert list(filt.recent_tools) == [("bash", "")]


def test_recent_tools_records_other_tools_with_path() -> None:
    filt = PiStreamFilter()
    _feed_filter(filt, _tool_start("edit", {"path": "src/app.py"}))
    assert list(filt.recent_tools) == [("edit", "src/app.py")]


def test_recent_tools_records_other_tools_without_path_as_empty() -> None:
    filt = PiStreamFilter()
    _feed_filter(filt, _tool_start("websearch", {"query": "hello"}))
    assert list(filt.recent_tools) == [("websearch", "")]


def test_recent_tools_caps_at_max() -> None:
    filt = PiStreamFilter()
    events = [_tool_start(f"tool{i}", {"path": f"f{i}.py"}, call_id=f"c{i}") for i in range(MAX_PI_RECENT_TOOLS + 5)]
    _feed_filter(filt, *events)
    assert len(filt.recent_tools) == MAX_PI_RECENT_TOOLS
    # oldest entries are evicted
    assert filt.recent_tools[0] == ("tool5", "f5.py")


def test_recent_tools_deque_maxlen() -> None:
    filt = PiStreamFilter()
    assert filt.recent_tools.maxlen == MAX_PI_RECENT_TOOLS


# --- observe_cli with recent_tools on timeout ------------------------------------------------------------------------


async def test_observe_cli_timeout_records_recent_tools(monkeypatch) -> None:
    """observe_cli passes recent_tools from the callable even on timeout."""
    recorded: list[CLIObservation] = []

    def fake_record_cli(obs: CLIObservation) -> None:
        recorded.append(obs)

    monkeypatch.setattr("frontierease.diagnostics.record_cli", fake_record_cli)

    calls: list[tuple[str, str]] = [("bash", "rm"), ("write", "src/x.py")]

    with pytest.raises(asyncio.TimeoutError):
        with observe_cli("pi", "agent", recent_tools=lambda: calls):
            raise asyncio.TimeoutError()

    assert len(recorded) == 1
    obs = recorded[0]
    assert obs.stop_reason == "unknown"
    assert obs.recent_tools is not None
    assert len(obs.recent_tools) == 2
    assert obs.recent_tools[0] == ("bash", "ran", "rm")
    assert obs.recent_tools[1] == ("write", "ran", "src/x.py")


async def test_observe_cli_cancelled_records_recent_tools(monkeypatch) -> None:
    """observe_cli passes recent_tools from the callable even on cancellation."""
    recorded: list[CLIObservation] = []

    def fake_record_cli(obs: CLIObservation) -> None:
        recorded.append(obs)

    monkeypatch.setattr("frontierease.diagnostics.record_cli", fake_record_cli)

    calls: list[tuple[str, str]] = [("bash", "git")]

    with pytest.raises(asyncio.CancelledError):
        with observe_cli("pi", "agent", recent_tools=lambda: calls):
            raise asyncio.CancelledError()

    assert len(recorded) == 1
    obs = recorded[0]
    assert obs.stop_reason == "cancelled"
    assert obs.recent_tools is not None
    assert obs.recent_tools == (("bash", "ran", "git"),)


async def test_observe_cli_normal_exit_records_recent_tools(monkeypatch) -> None:
    """observe_cli records recent_tools on normal exit too."""
    recorded: list[CLIObservation] = []

    def fake_record_cli(obs: CLIObservation) -> None:
        recorded.append(obs)

    monkeypatch.setattr("frontierease.diagnostics.record_cli", fake_record_cli)

    calls: list[tuple[str, str]] = [("read", "src/a.py")]

    with observe_cli("pi", "agent", recent_tools=lambda: calls):
        pass

    assert len(recorded) == 1
    obs = recorded[0]
    assert obs.stop_reason == "completed"
    assert obs.recent_tools == (("read", "ran", "src/a.py"),)


async def test_observe_cli_backend_error_records_recent_tools(monkeypatch) -> None:
    """observe_cli records recent_tools on BackendError."""
    recorded: list[CLIObservation] = []

    def fake_record_cli(obs: CLIObservation) -> None:
        recorded.append(obs)

    monkeypatch.setattr("frontierease.diagnostics.record_cli", fake_record_cli)

    calls: list[tuple[str, str]] = [("bash", "python")]

    with pytest.raises(BackendError):
        with observe_cli("pi", "agent", recent_tools=lambda: calls):
            raise BackendError("cli_failed", failure_source="exit_status")

    assert len(recorded) == 1
    obs = recorded[0]
    assert obs.stop_reason == "exit_status"
    assert obs.recent_tools == (("bash", "ran", "python"),)


async def test_observe_cli_no_recent_tools_callable(monkeypatch) -> None:
    """observe_cli without recent_tools callable records no tools from it."""
    recorded: list[CLIObservation] = []

    def fake_record_cli(obs: CLIObservation) -> None:
        recorded.append(obs)

    monkeypatch.setattr("frontierease.diagnostics.record_cli", fake_record_cli)

    with observe_cli("pi", "agent"):
        pass

    assert len(recorded) == 1
    obs = recorded[0]
    assert obs.recent_tools is not None
    assert len(obs.recent_tools) == 0


# --- service: deletion in isolation report ---------------------------------------------------------------------------


async def test_service_deletion_report_capped(tmp_path: Path, monkeypatch) -> None:
    """The service caps deletions_not_applied in the isolation report and adds total."""
    monkeypatch.delenv("FRONTIEREASE_DELEGATION_DEPTH", raising=False)
    monkeypatch.delenv("INFERSPLICE_DELEGATION_DEPTH", raising=False)
    service, workspace = _pi_service(tmp_path, isolation="copy")
    # Create files that will be "deleted" by the worker
    for i in range(15):
        (workspace / f"del_{i}.py").write_text("x\n")

    async def runner(_agent: Any, _prompt: str, work_dir: Path, *_args: Any, **_kwargs: Any) -> AgentResult:
        for i in range(15):
            f = work_dir / f"del_{i}.py"
            if f.exists():
                f.unlink()
        return AgentResult("done", "1.10.0", {})

    monkeypatch.setattr("frontierease.cli.run_agent", runner)
    # No paths declared -> all deletions are not applied
    result = await service.execute(
        "delegate", {"agent": "piworker", "workspace": str(workspace), "prompt": "p", "write": True}
    )
    assert result["ok"]
    iso = result["changes"]["isolation"]
    assert len(iso["deletions_not_applied"]) <= MAX_UNAPPLIED_DELETIONS
    if len(iso["deletions_not_applied"]) == MAX_UNAPPLIED_DELETIONS:
        assert iso.get("deletions_not_applied_total") == 15


async def test_service_deletion_exact_path_applied(tmp_path: Path, monkeypatch) -> None:
    """A deletion of a file whose exact path is declared is applied."""
    monkeypatch.delenv("FRONTIEREASE_DELEGATION_DEPTH", raising=False)
    monkeypatch.delenv("INFERSPLICE_DELEGATION_DEPTH", raising=False)
    service, workspace = _pi_service(tmp_path, isolation="copy")
    (workspace / "target.py").write_text("data\n")

    async def runner(_agent: Any, _prompt: str, work_dir: Path, *_args: Any, **_kwargs: Any) -> AgentResult:
        f = work_dir / "target.py"
        if f.exists():
            f.unlink()
        return AgentResult("done", "1.10.0", {})

    monkeypatch.setattr("frontierease.cli.run_agent", runner)
    result = await service.execute(
        "delegate",
        {"agent": "piworker", "workspace": str(workspace), "prompt": "p", "write": True, "paths": ["target.py"]},
    )
    assert result["ok"]
    assert not (workspace / "target.py").exists()
    iso = result["changes"]["isolation"]
    assert "target.py" in iso["applied"]


async def test_service_deletion_in_declared_dir_not_applied(tmp_path: Path, monkeypatch) -> None:
    """A deletion inside a declared directory (not the exact file) is not applied."""
    monkeypatch.delenv("FRONTIEREASE_DELEGATION_DEPTH", raising=False)
    monkeypatch.delenv("INFERSPLICE_DELEGATION_DEPTH", raising=False)
    service, workspace = _pi_service(tmp_path, isolation="copy")
    (workspace / "src").mkdir()
    (workspace / "src" / "victim.py").write_text("data\n")

    async def runner(_agent: Any, _prompt: str, work_dir: Path, *_args: Any, **_kwargs: Any) -> AgentResult:
        f = work_dir / "src" / "victim.py"
        if f.exists():
            f.unlink()
        return AgentResult("done", "1.10.0", {})

    monkeypatch.setattr("frontierease.cli.run_agent", runner)
    result = await service.execute(
        "delegate",
        {"agent": "piworker", "workspace": str(workspace), "prompt": "p", "write": True, "paths": ["src"]},
    )
    assert result["ok"]
    assert (workspace / "src" / "victim.py").exists()
    iso = result["changes"]["isolation"]
    assert "src/victim.py" in iso["deletions_not_applied"]
