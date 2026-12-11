"""Deterministic, read-only workspace inventory and line-diff calculation."""

from __future__ import annotations

import difflib
import fnmatch
import hashlib
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

DEFAULT_IGNORE_PATTERNS: tuple[str, ...] = (
    ".git", ".venv", "node_modules", "__pycache__", ".*cache",
    # Build and test outputs: reporting them buries the source changes (for example hundreds of bundled fonts).
    "dist", "build", "coverage", ".next", ".turbo", "playwright-report", "test-results",
    # Private job copies (see isolation.py) belong to running or kept delegations, never to the workspace.
    ".frontierease-jobs",
)
MAX_FILES_DEFAULT = 20_000
MAX_TEXT_FILE_BYTES_DEFAULT = 256 * 1024
MAX_TOTAL_TEXT_BYTES_DEFAULT = 32 * 1024 * 1024
MAX_REPORTED_FILES = 50
_CHUNK_SIZE = 65_536


@dataclass(frozen=True)
class SnapshotLimits:
    """Bounds for recursive workspace snapshots."""

    max_files: int = MAX_FILES_DEFAULT
    max_text_file_bytes: int = MAX_TEXT_FILE_BYTES_DEFAULT
    max_total_text_bytes: int = MAX_TOTAL_TEXT_BYTES_DEFAULT
    ignore_patterns: tuple[str, ...] = DEFAULT_IGNORE_PATTERNS


@dataclass(frozen=True)
class FileEntry:
    """Observed metadata and optional text lines for one workspace file."""

    path: str
    size: int
    mtime_ns: int
    sha256: str
    text_lines: tuple[str, ...] | None = None


@dataclass(frozen=True)
class Snapshot:
    """Point-in-time inventory of non-ignored regular files under one workspace root."""

    files: dict[str, FileEntry] | None
    reason: str | None = None


@dataclass(frozen=True)
class FileChange:
    """One changed file between two workspace snapshots."""

    path: str
    status: Literal["added", "modified", "deleted"]
    added: int | None
    removed: int | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "status": self.status,
            "added": self.added,
            "removed": self.removed,
        }


@dataclass(frozen=True)
class ChangeSet:
    """Measured file and line changes between two workspace snapshots."""

    files: tuple[FileChange, ...] | None
    total_files: int | None
    truncated: bool = False
    basis: Literal["measured"] = "measured"
    reason: str | None = None

    @property
    def lines_added(self) -> int | None:
        if self.files is None or any(item.added is None for item in self.files):
            return None
        return sum(item.added for item in self.files if item.added is not None)

    @property
    def lines_removed(self) -> int | None:
        if self.files is None or any(item.removed is None for item in self.files):
            return None
        return sum(item.removed for item in self.files if item.removed is not None)

    def to_dict(self, *, max_entries: int = MAX_REPORTED_FILES) -> dict[str, Any]:
        if self.files is None:
            return {
                "files": None,
                "total_files": None,
                "truncated": False,
                "basis": self.basis,
                "reason": self.reason,
            }
        entries = self.files[:max_entries]
        truncated = self.truncated or len(self.files) > max_entries
        return {
            "files": [item.to_dict() for item in entries],
            "total_files": len(self.files),
            "truncated": truncated,
            "basis": self.basis,
            "lines_added": self.lines_added,
            "lines_removed": self.lines_removed,
        }


def _is_ignored(name: str, patterns: tuple[str, ...]) -> bool:
    return any(fnmatch.fnmatchcase(name, pattern) for pattern in patterns)


def _read_file_entry(
    full_path: Path,
    rel_path: str,
    size: int,
    mtime_ns: int,
    *,
    read_text: bool,
    max_text_bytes: int,
) -> tuple[FileEntry, int]:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(full_path, flags)
    try:
        handle = os.fdopen(fd, "rb")
    except Exception:
        os.close(fd)
        raise
    with handle:
        digest = hashlib.sha256()
        text_lines: tuple[str, ...] | None = None
        added_text_bytes = 0
        if read_text and size <= max_text_bytes:
            raw = handle.read(max_text_bytes + 1)
            digest.update(raw)
            if len(raw) <= max_text_bytes:
                if b"\x00" not in raw:
                    try:
                        text_lines = tuple(raw.decode("utf-8").splitlines())
                        added_text_bytes = len(raw)
                    except UnicodeDecodeError:
                        text_lines = None
            else:
                while chunk := handle.read(_CHUNK_SIZE):
                    digest.update(chunk)
        else:
            while chunk := handle.read(_CHUNK_SIZE):
                digest.update(chunk)
    return (
        FileEntry(
            path=rel_path,
            size=size,
            mtime_ns=mtime_ns,
            sha256=digest.hexdigest(),
            text_lines=text_lines,
        ),
        added_text_bytes,
    )


def snapshot(root: Path, *, limits: SnapshotLimits | None = None) -> Snapshot:
    """Take a bounded, symlink-safe snapshot of regular files under ``root``."""
    active_limits = limits if limits is not None else SnapshotLimits()
    resolved_root = root.resolve(strict=True)
    files: dict[str, FileEntry] = {}
    total_text_bytes = 0
    stack: list[tuple[Path, str]] = [(resolved_root, "")]
    while stack:
        current_dir, rel_prefix = stack.pop()
        with os.scandir(current_dir) as entries:
            for entry in entries:
                name = entry.name
                if _is_ignored(name, active_limits.ignore_patterns) or entry.is_symlink():
                    continue
                rel_path = f"{rel_prefix}/{name}" if rel_prefix else name
                if entry.is_dir(follow_symlinks=False):
                    stack.append((Path(entry.path), rel_path))
                elif entry.is_file(follow_symlinks=False):
                    if len(files) >= active_limits.max_files:
                        return Snapshot(files=None, reason="workspace_too_large")
                    try:
                        stat_result = entry.stat(follow_symlinks=False)
                        size = stat_result.st_size
                        mtime_ns = stat_result.st_mtime_ns
                        can_read_text = (
                            size <= active_limits.max_text_file_bytes
                            and total_text_bytes + size <= active_limits.max_total_text_bytes
                        )
                        file_entry, text_bytes = _read_file_entry(
                            Path(entry.path),
                            rel_path,
                            size,
                            mtime_ns,
                            read_text=can_read_text,
                            max_text_bytes=active_limits.max_text_file_bytes,
                        )
                    except OSError:
                        continue
                    total_text_bytes += text_bytes
                    files[rel_path] = file_entry
    return Snapshot(files=files)


def _line_diff_counts(before_lines: tuple[str, ...], after_lines: tuple[str, ...]) -> tuple[int, int]:
    matcher = difflib.SequenceMatcher(None, before_lines, after_lines, autojunk=False)
    added = 0
    removed = 0
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag in ("replace", "insert"):
            added += j2 - j1
        if tag in ("replace", "delete"):
            removed += i2 - i1
    return added, removed


def diff(before: Snapshot, after: Snapshot) -> ChangeSet:
    """Compute sorted file and line changes between two workspace snapshots."""
    if before.files is None or after.files is None:
        return ChangeSet(
            files=None,
            total_files=None,
            truncated=False,
            basis="measured",
            reason=before.reason or after.reason,
        )
    changes: list[FileChange] = []
    for path in sorted(set(before.files) | set(after.files)):
        before_entry = before.files.get(path)
        after_entry = after.files.get(path)
        if before_entry is None:
            assert after_entry is not None
            added = len(after_entry.text_lines) if after_entry.text_lines is not None else None
            removed = 0 if after_entry.text_lines is not None else None
            changes.append(FileChange(path=path, status="added", added=added, removed=removed))
        elif after_entry is None:
            added = 0 if before_entry.text_lines is not None else None
            removed = len(before_entry.text_lines) if before_entry.text_lines is not None else None
            changes.append(FileChange(path=path, status="deleted", added=added, removed=removed))
        elif before_entry.sha256 != after_entry.sha256:
            if before_entry.text_lines is not None and after_entry.text_lines is not None:
                added_count, removed_count = _line_diff_counts(before_entry.text_lines, after_entry.text_lines)
                changes.append(FileChange(path=path, status="modified", added=added_count, removed=removed_count))
            else:
                changes.append(FileChange(path=path, status="modified", added=None, removed=None))
    return ChangeSet(
        files=tuple(changes),
        total_files=len(changes),
        truncated=len(changes) > MAX_REPORTED_FILES,
        basis="measured",
    )
