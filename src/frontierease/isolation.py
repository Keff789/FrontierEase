"""Private workspace copies with conflict-checked application of write changes."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import stat
import tempfile
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Literal

from .workspace_changes import FileChange

ISOLATION_DIR = ".frontierease-jobs"
LINKED_DIRS = frozenset({"node_modules", ".venv"})
EXCLUDED_NAMES = frozenset({".git", ISOLATION_DIR})
MAX_COPY_FILES = 20_000
MAX_COPY_BYTES = 512 * 1024 * 1024
_JOB_ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,64}")
_GITIGNORE_CONTENT = "*\n"
_CHUNK_SIZE = 65_536


class IsolationError(Exception):
    """Failure while creating or applying an isolated workspace copy."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class IsolatedCopy:
    """One private copy rooted below the real workspace's isolation directory."""

    workspace: Path
    path: Path


@dataclass(frozen=True)
class EarlierWork:
    """An earlier private copy and those of its changes that did not reach the workspace."""

    copy: IsolatedCopy
    changes: tuple[FileChange, ...] = ()
    base_hashes: Mapping[str, str] = field(default_factory=dict)
    # Tests that failed before any of this work was done.
    failed_before: frozenset[str] = frozenset()


@dataclass(frozen=True)
class ApplyResult:
    """Outcome of applying delegated changes back to the real workspace."""

    applied: tuple[str, ...]
    conflicts: tuple[str, ...]
    skipped: tuple[str, ...]
    deletions_not_applied: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, list[str]]:
        return {
            "applied": list(self.applied),
            "conflicts": list(self.conflicts),
            "skipped": list(self.skipped),
            "deletions_not_applied": list(self.deletions_not_applied),
        }


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(_CHUNK_SIZE):
            digest.update(chunk)
    return digest.hexdigest()


def _current_hash(target: Path) -> str | None:
    if not os.path.isfile(target):
        return None
    return _file_sha256(target)


def _safe_parts(path: str) -> tuple[str, ...] | None:
    pure = PurePosixPath(path)
    if pure.is_absolute():
        return None
    parts = pure.parts
    if not parts or any(part == ".." for part in parts):
        return None
    if parts[0] == ISOLATION_DIR:
        return None
    return parts


def _target_path(workspace: Path, path: str) -> Path | None:
    parts = _safe_parts(path)
    if parts is None:
        return None
    target = workspace.joinpath(*parts)
    if target.is_symlink():
        return None
    current = workspace
    for part in parts[:-1]:
        current = current / part
        if current.is_symlink():
            return None
    return target


def read_original(workspace: Path, path: str) -> tuple[bytes, int] | None:
    """Content and mode of a regular file inside the workspace; None for anything else, links included."""
    target = _target_path(workspace, path)
    try:
        if target is not None and target.is_file():
            return target.read_bytes(), stat.S_IMODE(target.stat().st_mode)
    except OSError:
        pass
    return None


def restore_original(workspace: Path, path: str, original: tuple[bytes, int]) -> bool | None:
    """Put a file back in place of whatever is there; whether that was needed, None if a link leads elsewhere."""
    if read_original(workspace, path) == original:
        return False
    parts = _safe_parts(path)
    folder = workspace.joinpath(*parts[:-1]) if parts else workspace
    if not parts or folder.resolve(strict=False) != folder:
        return None
    target = folder / parts[-1]
    if target.is_dir() and not target.is_symlink():
        shutil.rmtree(target)
    else:
        target.unlink(missing_ok=True)
    folder.mkdir(parents=True, exist_ok=True)
    target.write_bytes(original[0])
    os.chmod(target, original[1])
    return True


def in_scope(workspace: Path, path: str, paths: tuple[Path, ...] | None) -> bool:
    """Whether a package may change this file; without declared paths it may change all of them."""
    target = workspace / path
    return paths is None or any(target == item or target.is_relative_to(item) for item in paths)


def may_delete(workspace: Path, path: str, paths: tuple[Path, ...] | None) -> bool:
    """Whether a deletion reaches the workspace: only if the package declares exactly this file.

    A declared folder is not enough, and without declared paths nothing is deleted.
    """
    return paths is not None and (workspace / path).resolve(strict=False) in paths


def stays_behind(workspace: Path, change: FileChange, paths: tuple[Path, ...] | None) -> bool:
    """Whether a change in a private copy does not reach the workspace."""
    if change.status == "deleted" and not may_delete(workspace, change.path, paths):
        return True
    return not in_scope(workspace, change.path, paths)


def take_back(folder: Path, workspace: Path, changes: Iterable[FileChange]) -> bool:
    """Give the files of these changes in `folder` the state they have in the workspace; whether that was possible."""
    try:
        for change in changes:
            original = read_original(workspace, change.path)
            if original is None:
                (folder / change.path).unlink(missing_ok=True)
            elif restore_original(folder, change.path, original) is None:
                return False
    except OSError:
        return False
    return True


def _copy_tree(src: Path, dst: Path, counters: list[int], max_files: int, max_bytes: int) -> None:
    with os.scandir(src) as entries:
        for entry in entries:
            name = entry.name
            if name in EXCLUDED_NAMES:
                continue
            dest = dst / name
            if entry.is_symlink():
                os.symlink(os.readlink(entry.path), dest)
            elif entry.is_dir(follow_symlinks=False):
                if name in LINKED_DIRS:
                    os.symlink(os.path.abspath(entry.path), dest)
                else:
                    dest.mkdir()
                    os.chmod(dest, stat.S_IMODE(entry.stat(follow_symlinks=False).st_mode))
                    _copy_tree(Path(entry.path), dest, counters, max_files, max_bytes)
            elif entry.is_file(follow_symlinks=False):
                size = entry.stat(follow_symlinks=False).st_size
                if counters[0] + 1 > max_files or counters[1] + size > max_bytes:
                    raise IsolationError("isolation_too_large")
                shutil.copy2(entry.path, dest)
                counters[0] += 1
                counters[1] += size


def create_copy(
    workspace: Path,
    job_id: str,
    *,
    source: Path | None = None,
    max_files: int = MAX_COPY_FILES,
    max_bytes: int = MAX_COPY_BYTES,
) -> IsolatedCopy:
    """Create a private, bounded copy of ``workspace`` for one job, or of ``source``, an earlier copy of it."""
    if _JOB_ID_PATTERN.fullmatch(job_id) is None:
        raise ValueError(f"invalid job_id: {job_id!r}")
    resolved = workspace.resolve()
    isolation = resolved / ISOLATION_DIR
    isolation.mkdir(mode=0o755, exist_ok=True)
    gitignore = isolation / ".gitignore"
    if not gitignore.exists():
        gitignore.write_text(_GITIGNORE_CONTENT, encoding="utf-8")
    copy_path = isolation / job_id
    if os.path.lexists(copy_path):
        raise IsolationError("isolation_failed")
    try:
        copy_path.mkdir()
        os.chmod(copy_path, stat.S_IMODE(resolved.stat().st_mode))
        _copy_tree(source or resolved, copy_path, [0, 0], max_files, max_bytes)
    except IsolationError:
        shutil.rmtree(copy_path, ignore_errors=True)
        raise
    except OSError:
        shutil.rmtree(copy_path, ignore_errors=True)
        raise IsolationError("isolation_failed") from None
    return IsolatedCopy(workspace=resolved, path=copy_path.resolve())


def _apply_one(
    copy: IsolatedCopy,
    change: FileChange,
    base_hashes: Mapping[str, str],
) -> Literal["applied", "conflict", "skipped"]:
    path = change.path
    target = _target_path(copy.workspace, path)
    if target is None:
        return "skipped"
    if _current_hash(target) != base_hashes.get(path):
        return "conflict"
    if change.status == "deleted":
        try:
            target.unlink()
        except FileNotFoundError:
            pass
        return "applied"
    source = copy.path / PurePosixPath(path)
    if source.is_symlink() or not source.is_file():
        return "skipped"
    target.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(dir=target.parent, prefix=".frontierease-", suffix=".tmp")
    os.close(descriptor)
    temp_path = Path(temporary)
    try:
        shutil.copyfile(source, temp_path)
        os.chmod(temp_path, stat.S_IMODE(source.stat().st_mode))
        os.replace(temp_path, target)
    finally:
        try:
            temp_path.unlink()
        except OSError:
            pass
    return "applied"


def apply_changes(
    copy: IsolatedCopy,
    changes: Iterable[FileChange],
    base_hashes: Mapping[str, str],
    *,
    allowed: Callable[[str], bool] | None = None,
    deletion_allowed: Callable[[str], bool] | None = None,
) -> ApplyResult:
    """Apply delegated changes to the real workspace, reporting conflicts.

    A deletion is applied only when ``deletion_allowed`` accepts its exact file path; every other deletion
    leaves the workspace untouched and is reported as ``deletions_not_applied``. Without the callable no
    deletion is applied. Additions and modifications keep the ordinary rules.
    """
    applied: list[str] = []
    conflicts: list[str] = []
    skipped: list[str] = []
    deletions_not_applied: list[str] = []
    for change in sorted(changes, key=lambda item: item.path):
        path = change.path
        if allowed is not None and not allowed(path):
            skipped.append(path)
            continue
        if change.status == "deleted" and (deletion_allowed is None or not deletion_allowed(path)):
            deletions_not_applied.append(path)
            continue
        try:
            outcome = _apply_one(copy, change, base_hashes)
        except OSError:
            skipped.append(path)
            continue
        if outcome == "applied":
            applied.append(path)
        elif outcome == "conflict":
            conflicts.append(path)
        else:
            skipped.append(path)
    return ApplyResult(
        applied=tuple(applied),
        conflicts=tuple(conflicts),
        skipped=tuple(skipped),
        deletions_not_applied=tuple(deletions_not_applied),
    )


def _same_content(first: Path, second: Path) -> bool:
    try:
        return _current_hash(first) == _current_hash(second)
    except OSError:
        return False


def continue_copy(workspace: Path, job_id: str, earlier: EarlierWork) -> tuple[IsolatedCopy, tuple[str, ...]]:
    """Copy the workspace as it is now and put the earlier work on top, at the path where it was before.

    A file that someone else changed in the meantime keeps their version. Returns the copy and the files whose
    earlier version is gone.
    """
    copy = create_copy(workspace, job_id)
    old, new = earlier.copy.path, copy.path
    exists = old.is_dir()
    if exists:
        apply_changes(
            IsolatedCopy(workspace=new, path=old),
            earlier.changes,
            earlier.base_hashes,
            deletion_allowed=lambda _: True,
        )
    lost = tuple(
        change.path
        for change in earlier.changes
        if not exists or not _same_content(old / change.path, new / change.path)
    )
    try:
        if exists:
            shutil.rmtree(old)
        # A conversation is full of absolute paths; they stay valid.
        new.rename(old)
    except OSError:
        return copy, lost
    return IsolatedCopy(workspace=copy.workspace, path=old), lost


def remove_copy(copy: IsolatedCopy) -> None:
    """Remove a private copy without following its linked directories."""
    shutil.rmtree(copy.path, ignore_errors=True)
    isolation = copy.workspace / ISOLATION_DIR
    try:
        with os.scandir(isolation) as entries:
            names = {entry.name for entry in entries}
    except OSError:
        return
    if names == {".gitignore"}:
        shutil.rmtree(isolation, ignore_errors=True)
