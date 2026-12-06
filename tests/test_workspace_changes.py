"""Deterministic tests for server-side workspace change inventory and diffing."""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

import pytest

from frontierease.cli import AgentResult
from frontierease.config import AppConfig
from frontierease.errors import BackendError
from frontierease.jobs import JobManager
from frontierease.service import Service
from frontierease.telemetry import TaskMetrics, TelemetryStore
from frontierease.usage.autoeval import sync_telemetry
from frontierease.usage.evalstore import EvaluationStore
from frontierease.workspace_changes import SnapshotLimits, diff, snapshot


def _make_service(tmp_path: Path) -> Service:
    data = {
        "workspaces": [str(tmp_path)],
        "allow_write": True,
        "max_parallel": 2,
        "providers": {"local": {"protocol": "openai-compatible"}},
        "endpoints": {"loopback": {"provider": "local", "base_url": "http://127.0.0.1:8000/v1"}},
        "models": {"qwen": {"name": "qwen-model", "provider": "local", "endpoint": "loopback"}},
        "agents": {"coder": {"backend": "opencode", "locality": "local", "models": ["qwen"]}},
    }
    return Service(AppConfig.model_validate(data), TelemetryStore(tmp_path / "telemetry.sqlite3"))


def test_snapshot_and_diff_add_modify_delete_and_ignored(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "keep.txt").write_text("one\ntwo\n", encoding="utf-8")
    (workspace / "modify.txt").write_text("alpha\nbeta\ngamma\n", encoding="utf-8")
    (workspace / "delete.txt").write_text("gone1\ngone2\n", encoding="utf-8")
    for ignored in (".git", ".venv", "node_modules", "__pycache__", ".pytest_cache"):
        d = workspace / ignored
        d.mkdir()
        (d / "ignored.txt").write_text("secret\n", encoding="utf-8")

    before = snapshot(workspace)
    assert before.files is not None
    assert set(before.files) == {"keep.txt", "modify.txt", "delete.txt"}

    (workspace / "modify.txt").write_text("alpha\nBETA\ngamma\ndelta\n", encoding="utf-8")
    (workspace / "delete.txt").unlink()
    (workspace / "added.txt").write_text("new1\nnew2\n", encoding="utf-8")
    (workspace / ".git" / "ignored.txt").write_text("changed\n", encoding="utf-8")

    after = snapshot(workspace)
    changes = diff(before, after)
    assert changes.files is not None
    by_path = {item.path: item for item in changes.files}
    assert list(by_path) == ["added.txt", "delete.txt", "modify.txt"]
    assert by_path["added.txt"].status == "added"
    assert by_path["added.txt"].added == 2
    assert by_path["added.txt"].removed == 0
    assert by_path["delete.txt"].status == "deleted"
    assert by_path["delete.txt"].added == 0
    assert by_path["delete.txt"].removed == 2
    assert by_path["modify.txt"].status == "modified"
    assert by_path["modify.txt"].added == 2
    assert by_path["modify.txt"].removed == 1
    assert changes.lines_added == 4
    assert changes.lines_removed == 3


def test_binary_and_oversized_text_files_report_null_line_counts(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "data.bin").write_bytes(b"\x00\x01\x02")
    (workspace / "big.txt").write_text("a\n" * 200, encoding="utf-8")
    (workspace / "small.txt").write_text("hi\n", encoding="utf-8")

    limits = SnapshotLimits(max_text_file_bytes=64)
    before = snapshot(workspace, limits=limits)
    (workspace / "data.bin").write_bytes(b"\x00\x01\x03\x04")
    (workspace / "big.txt").write_text("b\n" * 200, encoding="utf-8")
    (workspace / "small.txt").write_text("hi\nthere\n", encoding="utf-8")
    after = snapshot(workspace, limits=limits)

    changes = diff(before, after)
    assert changes.files is not None
    by_path = {item.path: item for item in changes.files}
    assert by_path["data.bin"].added is None and by_path["data.bin"].removed is None
    assert by_path["big.txt"].added is None and by_path["big.txt"].removed is None
    assert by_path["small.txt"].added == 1 and by_path["small.txt"].removed == 0
    assert changes.lines_added is None
    assert changes.lines_removed is None


def test_symlinks_outside_workspace_are_not_read(tmp_path: Path) -> None:
    outside = tmp_path / "outside.txt"
    outside.write_text("outside secret", encoding="utf-8")
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    (outside_dir / "nested.txt").write_text("nested secret", encoding="utf-8")

    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "link_file.txt").symlink_to(outside)
    (workspace / "link_dir").symlink_to(outside_dir)
    (workspace / "real.txt").write_text("ok\n", encoding="utf-8")

    snap = snapshot(workspace)
    assert snap.files is not None
    assert set(snap.files) == {"real.txt"}


def test_workspace_over_file_limit_returns_null_with_reason(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    for idx in range(5):
        (workspace / f"f{idx}.txt").write_text("x\n", encoding="utf-8")

    before = snapshot(workspace, limits=SnapshotLimits(max_files=3))
    assert before.files is None
    assert before.reason == "workspace_too_large"
    changes = diff(before, before)
    assert changes.files is None
    assert changes.reason == "workspace_too_large"


def test_snapshot_5000_files_under_2_seconds(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    for bucket in range(50):
        sub = workspace / f"d{bucket}"
        sub.mkdir()
        for idx in range(100):
            (sub / f"f{idx}.txt").write_text(f"line {bucket}-{idx}\n", encoding="utf-8")

    started = time.monotonic()
    snap = snapshot(workspace)
    elapsed = time.monotonic() - started
    assert snap.files is not None
    assert len(snap.files) == 5000
    assert elapsed < 2.0


@pytest.mark.asyncio
async def test_service_and_jobs_read_only_failed_and_truncated_changes(tmp_path: Path, monkeypatch) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "base.txt").write_text("one\n", encoding="utf-8")
    service = _make_service(tmp_path)
    manager = JobManager.for_service(service)

    async def readonly_runner(*args, **kwargs):
        return AgentResult("ok", "1.2.21", {"input_tokens": 1})

    monkeypatch.setattr("frontierease.cli.run_agent", readonly_runner)
    ro_job = await manager.submit({"agent": "coder", "workspace": str(workspace), "prompt": "inspect", "write": False})
    ro_res = await manager.wait(ro_job["job_id"], timeout_seconds=5)
    assert ro_res["ok"] is True
    assert ro_res["changed_files"] is None
    assert ro_res["changed_files_truncated"] is False
    assert ro_res["changed_lines"] is None

    async def failing_writer(*args, **kwargs):
        (workspace / "partial.txt").write_text("partial1\npartial2\n", encoding="utf-8")
        raise BackendError("cli_failed")

    monkeypatch.setattr("frontierease.cli.run_agent", failing_writer)
    fail_job = await manager.submit({"agent": "coder", "workspace": str(workspace), "prompt": "edit", "write": True})
    fail_res = await manager.wait(fail_job["job_id"], timeout_seconds=5)
    assert fail_res["ok"] is False
    assert fail_res["changed_files"] == [{"path": "partial.txt", "status": "added", "added": 2, "removed": 0}]
    assert fail_res["changed_lines"] == {"added": 2, "removed": 0}

    async def many_files_writer(*args, **kwargs):
        for idx in range(55):
            (workspace / f"gen_{idx:02d}.txt").write_text("x\n", encoding="utf-8")
        return AgentResult("done", "1.2.21", {"input_tokens": 2})

    monkeypatch.setattr("frontierease.cli.run_agent", many_files_writer)
    trunc_job = await manager.submit({"agent": "coder", "workspace": str(workspace), "prompt": "many", "write": True})
    trunc_res = await manager.wait(trunc_job["job_id"], timeout_seconds=5)
    assert trunc_res["ok"] is True
    assert len(trunc_res["changed_files"]) == 50
    assert trunc_res["changed_files"] == sorted(trunc_res["changed_files"], key=lambda item: item["path"])
    assert trunc_res["changed_files_truncated"] is True
    assert trunc_res["changed_lines"] == {"added": 55, "removed": 0}
    assert trunc_res["metrics"]["files_changed"] == 55
    assert trunc_res["metrics"]["lines_added"] == 55
    assert trunc_res["metrics"]["lines_removed"] == 0

    eval_store = EvaluationStore(tmp_path / "usage.sqlite3")
    sync_telemetry(service.telemetry, eval_store)
    obs = [q for q in eval_store.quality(task_id=trunc_res["task_id"]) if q.dimension == "change_size"]
    assert len(obs) == 1
    assert obs[0].subject == "worker_result"
    assert obs[0].value == 55.0
    assert obs[0].basis == "measured"


def test_old_telemetry_metrics_json_remains_readable(tmp_path: Path) -> None:
    store = TelemetryStore(tmp_path / "telemetry.sqlite3")
    task = store.start_task(backend="opencode", model="qwen")
    store.finish_task(task.task_id, status="completed", metrics=TaskMetrics(input_tokens=5))
    with sqlite3.connect(store.path) as conn:
        conn.execute(
            "UPDATE tasks SET metrics_json = ? WHERE task_id = ?",
            (json.dumps({"input_tokens": 5, "output_tokens": 2}), task.task_id),
        )
    loaded = store.get_task(task.task_id)
    assert loaded.metrics.input_tokens == 5
    assert loaded.metrics.files_changed is None
    assert loaded.metrics.lines_added is None
    assert loaded.metrics.lines_removed is None
