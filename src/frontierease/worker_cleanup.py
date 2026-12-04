"""Track whether process boundaries in one admitted operation finished cleanup."""

from contextlib import contextmanager
from contextvars import ContextVar
from collections.abc import Iterator
from dataclasses import dataclass


@dataclass
class Cleanup:
    pending: int = 0

    def started(self) -> None:
        self.pending += 1

    def finished(self) -> None:
        self.pending -= 1


_current: ContextVar[Cleanup | None] = ContextVar("worker_cleanup", default=None)


@contextmanager
def watch_workers() -> Iterator[Cleanup]:
    cleanup = Cleanup()
    token = _current.set(cleanup)
    try:
        yield cleanup
    finally:
        _current.reset(token)


def current_cleanup() -> Cleanup | None:
    return _current.get()
