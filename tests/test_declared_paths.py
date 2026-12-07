"""Declared write paths let disjoint packages share one workspace concurrently."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path

import pytest

from frontierease.cli import AgentResult
from frontierease.config import AppConfig
from frontierease.errors import BackendError
from frontierease.jobs import JobManager
from frontierease.scheduler import SharedScheduler
from frontierease.service import Service, resolve_declared_paths
from frontierease.telemetry import TelemetryStore


def _make_service(tmp_path: Path) -> Service:
    data = {
        "workspaces": [str(tmp_path)],
        "allow_write": True,
        "max_parallel": 4,
        "providers": {"local": {"protocol": "openai-compatible"}},
        "endpoints": {"loopback": {"provider": "local", "base_url": "http://127.0.0.1:8000/v1", "max_parallel": 4}},
        "models": {"qwen": {"name": "qwen-model", "provider": "local", "endpoint": "loopback"}},
        "agents": {
            "left": {"backend": "opencode", "locality": "local", "models": ["qwen"]},
            "right": {"backend": "opencode", "locality": "local", "models": ["qwen"]},
        },
    }
    return Service(AppConfig.model_validate(data), TelemetryStore(tmp_path / "telemetry.sqlite3"))


def test_resolve_declared_paths(tmp_path: Path) -> None:
    ws = tmp_path.resolve()
    assert resolve_declared_paths(None, ws, True) is None
    assert resolve_declared_paths(["b.py", "pkg/", "b.py"], ws, True) == (ws / "b.py", ws / "pkg")
    for bad in (["/etc/passwd"], ["../x"], ["a/../../x"], ["."], [""], [], "a.py", [1]):
        with pytest.raises(BackendError, match="invalid_paths"):
            resolve_declared_paths(bad, ws, True)
    with pytest.raises(BackendError, match="invalid_paths"):
        resolve_declared_paths(["a.py"], ws, False)


def test_local_slot_allows_disjoint_and_blocks_overlap(tmp_path: Path) -> None:
    service = _make_service(tmp_path)
    ws = tmp_path.resolve()
    with service._slot({}, ws, True, (ws / "a.py",)):
        with service._slot({}, ws, True, (ws / "b.py",)):
            pass
        with pytest.raises(BackendError, match="workspace_busy"):
            with service._slot({}, ws, True):
                pass
        with pytest.raises(BackendError, match="workspace_busy"):
            with service._slot({}, ws, False):
                pass
    with service._slot({}, ws, True, (ws / "pkg",)):
        with pytest.raises(BackendError, match="workspace_busy"):
            with service._slot({}, ws, True, (ws / "pkg" / "mod.py",)):
                pass


async def test_scheduler_grants_disjoint_paths_concurrently(tmp_path: Path) -> None:
    ws = tmp_path / "repo"
    (ws / "pkg").mkdir(parents=True)
    first, second = SharedScheduler(tmp_path / "state"), SharedScheduler(tmp_path / "state")
    try:
        a = await first.acquire({}, workspace=ws, write=True, paths=[ws / "pkg" / "a.py"])
        b = await asyncio.wait_for(second.acquire({}, workspace=ws, write=True, paths=[ws / "pkg" / "b.py"]), 1)
        overlapping = asyncio.create_task(second.acquire({}, workspace=ws, write=True, paths=[ws / "pkg"]))
        whole = asyncio.create_task(first.acquire({}, workspace=ws, write=True))
        await asyncio.sleep(0.05)
        assert not overlapping.done() and not whole.done()
        a.release(cleanup_confirmed=True)
        b.release(cleanup_confirmed=True)
        (await asyncio.wait_for(overlapping, 1)).release(cleanup_confirmed=True)
        (await asyncio.wait_for(whole, 1)).release(cleanup_confirmed=True)
        with pytest.raises(BackendError, match="invalid_paths"):
            await first.acquire({}, workspace=ws, write=True, paths=[tmp_path / "elsewhere"])
        with pytest.raises(BackendError, match="invalid_paths"):
            await first.acquire({}, workspace=ws, write=False, paths=[ws / "pkg"])
    finally:
        first.close()
        second.close()


async def test_scheduler_adds_paths_column_to_existing_catalogue(tmp_path: Path) -> None:
    state = tmp_path / "state"
    SharedScheduler(state).close()
    with sqlite3.connect(state / "scheduler.sqlite3") as db:
        db.execute("ALTER TABLE tickets DROP COLUMN paths")
    scheduler = SharedScheduler(state)
    try:
        with sqlite3.connect(state / "scheduler.sqlite3") as db:
            assert "paths" in {row[1] for row in db.execute("PRAGMA table_info(tickets)")}
        ws = tmp_path / "repo"
        ws.mkdir()
        grant = await scheduler.acquire({}, workspace=ws, write=True, paths=[ws / "x.py"])
        with sqlite3.connect(state / "scheduler.sqlite3") as db:
            stored = db.execute("SELECT paths FROM tickets").fetchone()[0]
        assert json.loads(stored) == [str((ws / "x.py").resolve())]
        grant.release(cleanup_confirmed=True)
    finally:
        scheduler.close()


async def test_concurrent_packages_report_only_their_paths(tmp_path: Path, monkeypatch) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    service = _make_service(tmp_path)
    manager = JobManager.for_service(service)
    both_running = asyncio.Barrier(2)

    async def writer(agent, prompt, ws, write, *args, **kwargs):
        name = "a.py" if "left" in prompt else "b.py"
        (Path(ws) / name).write_text("x = 1\n", encoding="utf-8")
        # Both workers must be inside the workspace at the same time.
        async with asyncio.timeout(5):
            await both_running.wait()
        if "stray" in prompt:
            (Path(ws) / "stray.txt").write_text("oops\n", encoding="utf-8")
        await asyncio.sleep(0.05)
        return AgentResult("done", "1.2.21", {"input_tokens": 1})

    monkeypatch.setattr("frontierease.cli.run_agent", writer)
    common = {"workspace": str(workspace), "write": True}
    left = await manager.submit({**common, "agent": "left", "prompt": "left stray", "paths": ["a.py"]})
    right = await manager.submit({**common, "agent": "right", "prompt": "right", "paths": ["b.py"]})
    left_res = await manager.wait(left["job_id"], timeout_seconds=10)
    right_res = await manager.wait(right["job_id"], timeout_seconds=10)
    assert left_res["ok"] and right_res["ok"], (left_res, right_res)
    assert [item["path"] for item in left_res["changed_files"]] == ["a.py"]
    assert [item["path"] for item in right_res["changed_files"]] == ["b.py"]
    assert left_res["changed_lines"] == {"added": 1, "removed": 0}
    # b.py may or may not appear here, depending on when the other package wrote it.
    assert "stray.txt" in left_res["outside_paths"]
