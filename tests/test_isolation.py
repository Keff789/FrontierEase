"""Tests for private workspace copies and conflict-checked application."""

from __future__ import annotations

import hashlib
import os
import stat
from pathlib import Path

import pytest

from frontierease.isolation import ISOLATION_DIR, IsolationError, apply_changes, create_copy, remove_copy
from frontierease.workspace_changes import FileChange


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _workspace(tmp_path: Path) -> Path:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    return workspace


def _copy_path(workspace: Path, job_id: str) -> Path:
    return workspace / ISOLATION_DIR / job_id


@pytest.mark.parametrize("job_id", ["", "a b", "a/b", "a" * 65, "..", "x.y"])
def test_create_copy_rejects_invalid_job_id(job_id: str, tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    with pytest.raises(ValueError):
        create_copy(workspace, job_id=job_id)


def test_create_copy_creates_isolation_dir_and_gitignore(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    (workspace / "hello.txt").write_text("hi", encoding="utf-8")
    copy = create_copy(workspace, "job-1")
    assert copy.workspace == workspace.resolve()
    assert copy.path == (workspace / ISOLATION_DIR / "job-1").resolve()
    assert (workspace / ISOLATION_DIR / ".gitignore").read_text(encoding="utf-8") == "*\n"
    assert (copy.path / "hello.txt").read_text(encoding="utf-8") == "hi"


def test_create_copy_rejects_existing_job_directory(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    (workspace / ISOLATION_DIR / "job-x").mkdir(parents=True)
    with pytest.raises(IsolationError) as excinfo:
        create_copy(workspace, "job-x")
    assert excinfo.value.code == "isolation_failed"


def test_create_copy_excludes_git_and_nested_isolation(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    (workspace / ".git").mkdir()
    (workspace / ".git" / "config").write_text("secret", encoding="utf-8")
    nested = workspace / "project" / ISOLATION_DIR
    nested.mkdir(parents=True)
    (nested / "leftover.txt").write_text("old", encoding="utf-8")
    (workspace / "project" / "app.py").write_text("print()\n", encoding="utf-8")
    copy = create_copy(workspace, "job-2")
    assert not (copy.path / ".git").exists()
    assert not (copy.path / "project" / ISOLATION_DIR).exists()
    assert (copy.path / "project" / "app.py").read_text(encoding="utf-8") == "print()\n"


def test_create_copy_links_dependency_directories(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    (workspace / "node_modules" / "pkg").mkdir(parents=True)
    (workspace / "node_modules" / "pkg" / "index.js").write_text("x", encoding="utf-8")
    (workspace / ".venv" / "bin").mkdir(parents=True)
    (workspace / ".venv" / "bin" / "python").write_text("", encoding="utf-8")
    (workspace / "sub" / "node_modules" / "pkg").mkdir(parents=True)
    (workspace / "sub" / "node_modules" / "pkg" / "dep.js").write_text("y", encoding="utf-8")
    copy = create_copy(workspace, "job-link")
    top = copy.path / "node_modules"
    assert top.is_symlink()
    assert os.readlink(top) == os.path.realpath(workspace / "node_modules")
    nested = copy.path / "sub" / "node_modules"
    assert nested.is_symlink()
    assert os.readlink(nested) == os.path.realpath(workspace / "sub" / "node_modules")
    venv = copy.path / ".venv"
    assert venv.is_symlink()
    assert os.readlink(venv) == os.path.realpath(workspace / ".venv")
    assert not os.path.exists(copy.path / "node_modules" / "pkg" / ".copied")


def test_create_copy_recreates_file_symlinks(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    (workspace / "real.txt").write_text("real", encoding="utf-8")
    os.symlink("real.txt", workspace / "link.txt")
    copy = create_copy(workspace, "job-sym")
    assert (copy.path / "link.txt").is_symlink()
    assert os.readlink(copy.path / "link.txt") == os.readlink(workspace / "link.txt")
    assert (copy.path / "link.txt").read_text(encoding="utf-8") == "real"


def test_create_copy_preserves_permission_bits(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    script = workspace / "script.sh"
    script.write_text("#!/bin/sh\n", encoding="utf-8")
    script.chmod(0o750)
    copy = create_copy(workspace, "job-mode")
    assert stat.S_IMODE(os.stat(copy.path / "script.sh").st_mode) == 0o750


def test_create_copy_rejects_too_many_files(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    for index in range(3):
        (workspace / f"f{index}.txt").write_text("x", encoding="utf-8")
    with pytest.raises(IsolationError) as excinfo:
        create_copy(workspace, "job-count", max_files=2)
    assert excinfo.value.code == "isolation_too_large"
    assert not _copy_path(workspace, "job-count").exists()


def test_create_copy_rejects_too_many_bytes(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    (workspace / "big.txt").write_text("x" * 64, encoding="utf-8")
    with pytest.raises(IsolationError) as excinfo:
        create_copy(workspace, "job-bytes", max_bytes=32)
    assert excinfo.value.code == "isolation_too_large"
    assert not _copy_path(workspace, "job-bytes").exists()


def test_apply_added_modified_deleted(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    (workspace / "mod.txt").write_text("old", encoding="utf-8")
    (workspace / "del.txt").write_text("gone", encoding="utf-8")
    base = {"mod.txt": _sha256(workspace / "mod.txt"), "del.txt": _sha256(workspace / "del.txt")}
    copy = create_copy(workspace, "job-apply")
    (copy.path / "mod.txt").write_text("new", encoding="utf-8")
    (copy.path / "mod.txt").chmod(0o640)
    (copy.path / "added.txt").write_text("fresh", encoding="utf-8")
    (copy.path / "added.txt").chmod(0o600)
    (copy.path / "del.txt").unlink()
    changes = (
        FileChange("mod.txt", "modified", None, None),
        FileChange("added.txt", "added", 1, 0),
        FileChange("del.txt", "deleted", 0, 1),
    )
    result = apply_changes(copy, changes, base, deletion_allowed=lambda path: path == "del.txt")
    assert result.applied == ("added.txt", "del.txt", "mod.txt")
    assert result.conflicts == ()
    assert result.skipped == ()
    assert (workspace / "mod.txt").read_text(encoding="utf-8") == "new"
    assert stat.S_IMODE(os.stat(workspace / "mod.txt").st_mode) == 0o640
    assert (workspace / "added.txt").read_text(encoding="utf-8") == "fresh"
    assert stat.S_IMODE(os.stat(workspace / "added.txt").st_mode) == 0o600
    assert not (workspace / "del.txt").exists()
    assert result.to_dict() == {
        "applied": ["added.txt", "del.txt", "mod.txt"],
        "conflicts": [],
        "skipped": [],
        "deletions_not_applied": [],
    }


def test_apply_deletion_requires_exact_declaration(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    (workspace / "pkg").mkdir()
    (workspace / "a.txt").write_text("gone-a", encoding="utf-8")
    (workspace / "pkg" / "b.txt").write_text("gone-b", encoding="utf-8")
    base = {"a.txt": _sha256(workspace / "a.txt"), "pkg/b.txt": _sha256(workspace / "pkg" / "b.txt")}
    copy = create_copy(workspace, "job-delete")
    (copy.path / "a.txt").unlink()
    (copy.path / "pkg" / "b.txt").unlink()
    changes = (FileChange("a.txt", "deleted", 0, 1), FileChange("pkg/b.txt", "deleted", 0, 1))
    result = apply_changes(copy, changes, base, deletion_allowed=lambda path: path == "a.txt")
    assert result.applied == ("a.txt",)
    assert result.deletions_not_applied == ("pkg/b.txt",)
    assert not (workspace / "a.txt").exists()
    assert (workspace / "pkg" / "b.txt").read_text(encoding="utf-8") == "gone-b"


def test_apply_deletion_without_declaration_is_not_applied(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    (workspace / "keep.txt").write_text("stay", encoding="utf-8")
    base = {"keep.txt": _sha256(workspace / "keep.txt")}
    copy = create_copy(workspace, "job-delete-none")
    (copy.path / "keep.txt").unlink()
    result = apply_changes(copy, (FileChange("keep.txt", "deleted", 0, 1),), base)
    assert result.applied == ()
    assert result.deletions_not_applied == ("keep.txt",)
    assert (workspace / "keep.txt").read_text(encoding="utf-8") == "stay"
    assert result.to_dict()["deletions_not_applied"] == ["keep.txt"]


def test_apply_conflict_when_real_file_changed(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    (workspace / "mod.txt").write_text("old", encoding="utf-8")
    base = {"mod.txt": _sha256(workspace / "mod.txt")}
    copy = create_copy(workspace, "job-conflict")
    (copy.path / "mod.txt").write_text("new", encoding="utf-8")
    (workspace / "mod.txt").write_text("changed", encoding="utf-8")
    result = apply_changes(copy, (FileChange("mod.txt", "modified", None, None),), base)
    assert result.conflicts == ("mod.txt",)
    assert result.applied == ()
    assert (workspace / "mod.txt").read_text(encoding="utf-8") == "changed"


def test_apply_conflict_when_real_file_appeared(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    copy = create_copy(workspace, "job-appeared")
    (copy.path / "new.txt").write_text("delegated", encoding="utf-8")
    (workspace / "new.txt").write_text("race", encoding="utf-8")
    result = apply_changes(copy, (FileChange("new.txt", "added", 1, 0),), {})
    assert result.conflicts == ("new.txt",)
    assert (workspace / "new.txt").read_text(encoding="utf-8") == "race"


def test_apply_allowed_filter_skips(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    copy = create_copy(workspace, "job-allowed")
    (copy.path / "keep.txt").write_text("k", encoding="utf-8")
    (copy.path / "drop.txt").write_text("d", encoding="utf-8")
    changes = (FileChange("keep.txt", "added", 1, 0), FileChange("drop.txt", "added", 1, 0))
    result = apply_changes(copy, changes, {}, allowed=lambda path: path != "drop.txt")
    assert result.applied == ("keep.txt",)
    assert result.skipped == ("drop.txt",)
    assert (workspace / "keep.txt").exists()
    assert not (workspace / "drop.txt").exists()


def test_apply_rejects_unsafe_paths(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "escape.txt").write_text("x", encoding="utf-8")
    os.symlink(outside, workspace / "linkdir")
    (workspace / "target.txt").write_text("t", encoding="utf-8")
    os.symlink(workspace / "target.txt", workspace / "symfile.txt")
    copy = create_copy(workspace, "job-unsafe")
    changes = (
        FileChange("../x", "added", 1, 0),
        FileChange(str(outside / "escape.txt"), "added", 1, 0),
        FileChange(f"{ISOLATION_DIR}/evil.txt", "added", 1, 0),
        FileChange("linkdir/e.txt", "added", 1, 0),
        FileChange("symfile.txt", "added", 1, 0),
        FileChange("", "added", 1, 0),
    )
    result = apply_changes(copy, changes, {})
    assert result.applied == ()
    assert result.conflicts == ()
    assert set(result.skipped) == {
        "../x",
        str(outside / "escape.txt"),
        f"{ISOLATION_DIR}/evil.txt",
        "linkdir/e.txt",
        "symfile.txt",
        "",
    }


def test_remove_copy_deletes_copy_and_isolated_dir(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    (workspace / "node_modules" / "pkg").mkdir(parents=True)
    (workspace / "node_modules" / "pkg" / "index.js").write_text("real", encoding="utf-8")
    copy = create_copy(workspace, "job-remove")
    remove_copy(copy)
    assert not copy.path.exists()
    assert not (workspace / ISOLATION_DIR).exists()
    assert (workspace / "node_modules" / "pkg" / "index.js").read_text(encoding="utf-8") == "real"
    assert (workspace / "node_modules" / "pkg").is_dir()
