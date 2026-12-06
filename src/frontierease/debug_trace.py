"""Opt-in local tool traces that can contain sensitive workspace data."""

import json
import os
import re
import stat
from collections.abc import Iterator, Mapping
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from pathlib import Path
from typing import TextIO

_trace: ContextVar[TextIO | None] = ContextVar("private_tool_trace", default=None)


def _open_trace(directory: Path, task_id: str) -> TextIO:
    with suppress(FileExistsError):
        os.mkdir(directory, 0o700)
    dir_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(dir_fd)
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise PermissionError("Debug trace directory must be owner-only")
        fd = os.open(f"{task_id}.jsonl", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=dir_fd)
        try:
            os.fchmod(fd, 0o600)
            return os.fdopen(fd, "w", encoding="utf-8")
        except BaseException:
            os.close(fd)
            raise
    finally:
        os.close(dir_fd)


@contextmanager
def capture_tool_trace(task_id: str) -> Iterator[None]:
    directory = os.environ.get("FRONTIEREASE_DEBUG_TRACE_DIR")
    trace = None
    if directory and re.fullmatch(r"[a-f0-9]{32}", task_id):
        with suppress(OSError, ValueError):
            trace = _open_trace(Path(directory), task_id)
    token = _trace.set(trace)
    try:
        yield
    finally:
        _trace.reset(token)
        if trace is not None:
            with suppress(OSError):
                trace.close()


def write_tool_trace(
    tool: str | None,
    status: str,
    error: str | None,
    inputs: Mapping[str, object] | None,
    file_path: str | None,
) -> None:
    trace = _trace.get()
    if trace is None:
        return
    event = {
        "tool": tool,
        "status": status,
        "error": error[:600] if error is not None else None,
        "input_keys": list(inputs) if inputs is not None else None,
        "file_path": file_path,
    }
    with suppress(OSError):
        trace.write(json.dumps(event) + "\n")
        trace.flush()
