"""The acceptance check of one package: before the worker starts, after it, and what a passing check is worth.

A check is only as good as its tests, so FrontierEase compares them with the state before the work. A test that failed
there already is not the worker's fault; a test that passes there as well says nothing about the work.
"""

from __future__ import annotations

import asyncio
import re
import time
import uuid
from collections.abc import AsyncIterator, Iterator, Mapping
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .errors import BackendError
from .isolation import (
    IsolatedCopy,
    IsolationError,
    apply_changes,
    create_copy,
    read_original,
    remove_copy,
    restore_original,
)
from .templates import split_values
from .verification import (
    BASELINE_SECONDS,
    Baseline,
    VerifyRequest,
    absent_files,
    alone,
    baseline_request,
    covers,
    failing_before,
    names_tests,
    quick,
    run_verification,
    uses_pytest,
)
from .workspace_changes import Snapshot, diff, snapshot

MAX_NOTED_FAILURES = 20
# Told to the worker before it starts, so it does not look for the cause of failures that were there all along.
_KNOWN_FAILURES_NOTE = (
    "These tests already failed before you started{role}: {names}. Do not work on them unless the task is about them."
)
_NOT_COUNTED = ", and the acceptance check does not count them"
_NOT_RESTORED = "The caller's tests could not be put back in place: something else blocks their path."
_FAILING = frozenset({"failed", "timed_out"})
# Test files, and whatever else lies in a folder `tests`.
_TEST_PATH = re.compile(r"(?:^|/)(?:tests(?:/|$)|(?:test_[^/]*|[^/]*_test|conftest)\.py$)")

# What the tests said before the first worker of a routed package: failures and the status of the caller's tests. A
# fallback worker must not be excused for the mess the first one left behind, nor get credit for its work.
_first_state: ContextVar[list[tuple[frozenset[str], str | None]] | None] = ContextVar("first_state", default=None)


@contextmanager
def one_package() -> Iterator[None]:
    """All workers that try the same package share the state before the first of them."""
    token = _first_state.set([])
    try:
        yield
    finally:
        _first_state.reset(token)


@dataclass(frozen=True)
class GivenTests:
    """Tests the caller wrote for a package; the check always uses the caller's version of them."""

    request: VerifyRequest
    files: Mapping[str, tuple[bytes, int]]

    def restore(self, folder: Path) -> list[str] | None:
        """Undo changes to these files and name them; None if one cannot be put back."""
        try:
            restored = {name: restore_original(folder, name, original) for name, original in self.files.items()}
        except OSError:
            return None
        return None if None in restored.values() else [name for name, changed in restored.items() if changed]


def given_tests(value: str, request: VerifyRequest | None, workspace: Path) -> GivenTests:
    """Read the tests a caller names in the template variable `accept`, before a worker can touch them."""
    names = tuple(split_values(value))
    if request is None or not request.command.allow_args:
        raise BackendError("invalid_verification", detail={"accept": "needs a verify command that takes arguments"})
    only_these = alone(request, names)
    files = {file: read_original(workspace, file) for file in map(_file, names)}
    found = {file: original for file, original in files.items() if original is not None}
    if only_these is None or len(found) != len(files):
        raise BackendError("invalid_template", detail={"accept": "must name existing test files in the workspace"})
    return GivenTests(only_these, found)


def known_failures_note(names: list[str], *, excused: bool) -> str:
    """Tell the worker what already fails."""
    if not names:
        return ""
    listed = ", ".join(name[:200] for name in names[:MAX_NOTED_FAILURES])
    if len(names) > MAX_NOTED_FAILURES:
        listed += f" and {len(names) - MAX_NOTED_FAILURES} more"
    return _KNOWN_FAILURES_NOTE.format(role=_NOT_COUNTED if excused else "", names=listed)


def _file(test: str) -> str:
    return test.split("::", 1)[0]


class Acceptance:
    """Runs the check a caller asked for on the files of one worker."""

    def __init__(
        self,
        request: VerifyRequest,
        workspace: Path,
        work_dir: Path,
        before: Snapshot | None = None,
        *,
        own: tuple[str, ...] = (),
        given: GivenTests | None = None,
        paths: tuple[Path, ...] | None = None,
    ) -> None:
        """`own` are the tests the package has to make pass, `given` those the caller wrote itself.

        Nothing is excused or weighed if `own` describes tests ("all of them") instead of naming them.
        """
        self.request = request
        self.workspace = workspace
        self.work_dir = work_dir
        self.before = before
        self.given = given
        given_names = given.request.args if given is not None else ()
        self.targets = (*own, *given_names)
        self.isolated = work_dir != workspace
        self.baseline = Baseline()
        named = bool(own) and all(names_tests(name) or (workspace / name).exists() for name in own)
        self._excuses = self.isolated and named
        self.own = tuple(name for name in own if named and not any(covers(item, name) for item in given_names))
        self._absent = absent_files(request, workspace)
        # Tests for existing code pass without any other change, and should.
        self._changes_code = paths is None or any(
            not self._is_test(path.relative_to(workspace).as_posix()) for path in paths
        )
        # What is known about these tests on the files from before the work.
        self._given_before: str | None = None
        self._own_show_work: bool | None = None

    def _is_test(self, path: str) -> bool:
        return bool(_TEST_PATH.search(path)) or any(covers(_file(name), path) for name in self.own)

    def _is_target(self, test: str) -> bool:
        return any(covers(target, test) for target in self.targets)

    async def prepare(self, *, continued: bool = False) -> None:
        """Run the check once before the worker starts and note what fails already.

        A failure is excused only if the package says which tests it has to make pass and this is none of them.
        Without that, the failing test may be the very thing to fix. In a shared workspace or a continued session it
        may also be left over from an earlier attempt, so there it is not excused either.
        """
        first = _first_state.get()
        limited = None if continued else baseline_request(self.request, self.work_dir, self.targets)
        failed: frozenset[str] = frozenset()
        if first:
            failed, self._given_before = first[0]
        elif limited is not None:
            failed = await failing_before(limited, self.work_dir)
        excused = frozenset(test for test in failed if self._excuses and not self._is_target(test))
        self.baseline = Baseline(failed, excused)
        if not first and self.given is not None:
            self._given_before = await self._before_work(quick(self.given.request), continued)
        if first == []:
            first.append((failed, self._given_before))

    @property
    def note(self) -> str:
        """What the worker should know about failures from before; not about the tests it has to make pass."""
        names = sorted(test for test in self.baseline.failed if not self._is_target(test))
        return known_failures_note(names, excused=bool(self.baseline.excused))

    async def _status(self, request: VerifyRequest, folder: Path) -> str:
        status: str = (await run_verification(request, folder, self.baseline))["status"]
        return status

    async def _before_work(self, request: VerifyRequest, continued: bool) -> str:
        """Status on the files from before the package; a continued session already has its earlier work in the copy."""
        if continued:
            async with self._old_code() as old:
                if old is not None:
                    return await self._status(request, old[0])
        return await self._status(request, self.work_dir)

    async def run(self) -> dict[str, Any]:
        """Run the check. `inconclusive` means that it passes, but would do so without the work as well."""
        self._own_show_work = None
        restored = self.given.restore(self.work_dir) if self.given is not None else []
        report = await run_verification(self.request, self.work_dir, self.baseline)
        if restored is None:
            report.update(status="failed", accept="failed", exit_code=None, output_tail=_NOT_RESTORED)
        elif self.given is not None:
            await self._run_given(self.given.request, report)
            if restored:
                report["accept_restored"] = restored
        if report["status"] == "passed":
            await self._weigh(report)
        return report

    async def _run_given(self, request: VerifyRequest, report: dict[str, Any]) -> None:
        """Run the caller's tests by themselves, so nothing in the arguments of the check can leave them out."""
        result = await run_verification(request, self.work_dir, self.baseline)
        report["accept"] = result["status"]
        report["duration_ms"] = round(report["duration_ms"] + result["duration_ms"], 3)
        if report["status"] == "passed" and result["status"] != "passed":
            report.update({key: result[key] for key in ("status", "exit_code", "output_tail")})

    async def _weigh(self, report: dict[str, Any]) -> None:
        """Name the tests that pass without the work as well."""
        given = self.given.request.args if self.given is not None and self._given_before == "passed" else ()
        before, changed = await self._own_on_old_code()
        weak = [name for name, status in before.items() if status == "passed"]
        if weak and len(weak) == len(self.own) and self._given_before not in _FAILING:
            report["status"] = "inconclusive"
        else:
            # One the worker left alone is only there to keep passing.
            weak = [name for name in weak if any(covers(_file(name), path) for path in changed)]
        if before:
            self._own_show_work = not weak and any(status in _FAILING for status in before.values())
        if weak or given:
            report["pass_without_changes"] = [*weak, *given]

    async def _own_on_old_code(self) -> tuple[dict[str, str], tuple[str, ...]]:
        """Status of each of the package's tests on the old code, and the test files the worker changed."""
        before: dict[str, str] = {}
        if self.own and self._changes_code and uses_pytest(self.request):
            async with self._old_code() as old:
                if old is not None:
                    folder, changed = old
                    end = time.monotonic() + BASELINE_SECONDS
                    for name in self.own:
                        request = alone(self.request, (name,))
                        if request is not None and time.monotonic() < end:
                            before[name] = await self._status(quick(request), folder)
                    return before, changed
        return before, ()

    async def shows_work(self) -> bool:
        """Whether the check, which passes now, would fail without the work.

        A stopped worker never said that it was finished. If the check passes anyway, half a change looks like a
        whole one.
        """
        if self._given_before in _FAILING:
            return True
        if self._own_show_work is not None:
            return self._own_show_work
        async with self._old_code() as old:
            if old is not None:
                return await self._status(quick(self.request), old[0]) in _FAILING
        # In a shared workspace the files from before are gone, but some things are known.
        return not self.isolated and (
            bool(self.baseline.failed - self.baseline.excused)
            or any((self.work_dir / name).exists() for name in self._absent)
        )

    @asynccontextmanager
    async def _old_code(self) -> AsyncIterator[tuple[Path, tuple[str, ...]] | None]:
        """The files from before the work with the worker's version of the tests, and which of those it changed."""
        if not self.isolated or self.before is None or self.before.files is None:
            yield None
            return
        try:
            changes = diff(self.before, await asyncio.to_thread(snapshot, self.work_dir)).files
            old = await asyncio.to_thread(create_copy, self.workspace, uuid.uuid4().hex)
        except (OSError, IsolationError):
            yield None
            return
        try:
            moved = await asyncio.to_thread(
                apply_changes,
                IsolatedCopy(workspace=old.path, path=self.work_dir),
                changes or (),
                {path: entry.sha256 for path, entry in self.before.files.items()},
                allowed=self._is_test,
            )
            # Someone else changed one of these tests in the meantime: there is no version from before.
            yield None if changes is None or moved.conflicts else (old.path, moved.applied)
        finally:
            await asyncio.to_thread(remove_copy, old)
