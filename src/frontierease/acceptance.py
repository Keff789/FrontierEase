"""The acceptance check of one package: before the worker starts, after it, and what a passing check is worth.

A check is only as good as its tests, so FrontierEase compares them with the state before the work. A test that failed
there already is not the worker's fault; a test that passes there as well says nothing about the work.
"""

from __future__ import annotations

import asyncio
import re
import time
import uuid
from collections.abc import AsyncIterator, Iterable, Iterator, Mapping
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
    stays_behind,
    take_back,
)
from .templates import split_values
from .verification import (
    BASELINE_SECONDS,
    NO_TESTS,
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
from .workspace_changes import FileChange, Snapshot, diff, snapshot

MAX_NOTED_FAILURES = 20
MAX_NAMED_CHANGES = 10
# Told to the worker before it starts, so it does not look for the cause of failures that were there all along.
_KNOWN_FAILURES_NOTE = (
    "These tests already failed before you started{role}: {names}. Do not work on them unless the task is about them."
)
_NOT_COUNTED = ", and the acceptance check does not count them"
_NOT_RESTORED = "The caller's tests could not be put back in place: something else blocks their path."
_NOT_REPEATED = "The check passes, but could not be repeated without the changes outside the package: "
# The check ends well, although all tests may have been skipped.
_NOT_FAILING = frozenset({"passed", "inconclusive"})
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


def _some_left_out(report: Mapping[str, Any]) -> bool:
    """Whether tests of this run were skipped or expected to fail: they are green without showing anything."""
    return not {"skipped", "xfailed"}.isdisjoint(report.get("tests", ()))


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
        self.paths = paths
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
        # What the checks of this package have seen so far: tests of the caller that were bent, and the most tests.
        self._bent: set[str] = set()
        self._ran = 0
        self._seconds = 0.0  # what the last check took

    def _is_test(self, path: str) -> bool:
        return bool(_TEST_PATH.search(path)) or any(covers(_file(name), path) for name in self.own)

    def _is_target(self, test: str) -> bool:
        return any(covers(target, test) for target in self.targets)

    def _is_checked(self, test: str) -> bool:
        """Whether the check runs this test: its arguments may name others."""
        named = [item for item in self.request.args if not item.startswith("-")]
        return not named or any(covers(item, test) for item in named)

    async def prepare(self, *, continued: bool = False, failed_before: frozenset[str] = frozenset()) -> None:
        """Run the check once before the worker starts and note what fails already.

        A failure is excused only if the package says which tests it has to make pass and this is none of them.
        Without that, the failing test may be the very thing to fix. In a shared workspace it may also be left over from
        an earlier attempt, so there it is not excused either. For the same reason a continued session gets no new
        excuses: `failed_before` holds what failed before its first turn.
        """
        first = _first_state.get()
        limited = None if continued else baseline_request(self.request, self.work_dir, self.targets)
        failed = failed_before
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
        """Run the check. `inconclusive` means that it passes, but says nothing about the work."""
        self._own_show_work = None
        report = await self._check(self.work_dir)
        self._note_lost_tests(report)
        self._seconds = report["duration_ms"] / 1000
        if report["status"] in _NOT_FAILING:
            report = await self._as_delivered(report)
        if report["status"] in _NOT_FAILING:
            await self._weigh(report)
        return report

    async def _check(self, folder: Path) -> dict[str, Any]:
        """Run the check in this folder, with the caller's tests as the caller wrote them."""
        restored = self.given.restore(folder) if self.given is not None else []
        report = await run_verification(self.request, folder, self.baseline)
        if self.given is not None:
            # The check has just run code of the worker, which may have changed them again.
            again = self.given.restore(folder)
            if restored is None or again is None:
                report.update(status="failed", accept="failed", exit_code=None, output_tail=_NOT_RESTORED)
            else:
                await self._run_given(self.given.request, report, folder)
                self._bent.update(restored, again)
                if self._bent:
                    report["accept_restored"] = sorted(self._bent)
        return report

    async def _as_delivered(self, report: dict[str, Any]) -> dict[str, Any]:
        """The result without the changes that stay in the private copy, if the worker made any.

        The workspace gets the work without them, so a check that needs them says nothing about it.
        """
        left_out = await self._left_out()
        if not left_out:
            return report
        names = [f"{item.path} (deleted)" if item.status == "deleted" else item.path for item in left_out]
        if len(names) > MAX_NAMED_CHANGES:
            names[MAX_NAMED_CHANGES:] = [f"and {len(names) - MAX_NAMED_CHANGES} more"]
        async with self._without(left_out) as folder:
            if folder is None:
                return {**report, "status": "error", "output_tail": _NOT_REPEATED + ", ".join(names)}
            again = await self._check(folder)
        again["duration_ms"] = round(report["duration_ms"] + again["duration_ms"], 3)
        if "tests_lost_in_repair" in report:
            again["tests_lost_in_repair"] = report["tests_lost_in_repair"]
        if again["status"] not in _NOT_FAILING:
            again["passes_only_with"] = names
        return again

    async def _left_out(self) -> list[FileChange]:
        """What the worker changed in its private copy beyond the package."""
        if not self.isolated or self.before is None:
            return []
        try:
            changes = diff(self.before, await asyncio.to_thread(snapshot, self.work_dir)).files
        except OSError:
            return []
        return [item for item in changes or () if stays_behind(self.workspace, item, self.paths)]

    @asynccontextmanager
    async def _without(self, changes: list[FileChange]) -> AsyncIterator[Path | None]:
        """The work without these changes; None if they cannot be separated."""
        try:
            copy = await asyncio.to_thread(create_copy, self.workspace, uuid.uuid4().hex, source=self.work_dir)
        except (OSError, IsolationError):
            yield None
            return
        try:
            yield copy.path if await asyncio.to_thread(take_back, copy.path, self.workspace, changes) else None
        finally:
            await asyncio.to_thread(remove_copy, copy)

    def _failed(self, status: str | None) -> bool:
        """Whether tests failed on the files from before the work.

        A run that was cut off counts as well, for a test may hang without the work. Not if the check takes that long
        with the work, too: then it says nothing.
        """
        limit = quick(self.request).command.timeout_seconds
        return status == "failed" or status == "timed_out" and self._seconds < limit / 2

    def _note_lost_tests(self, report: dict[str, Any]) -> None:
        """A check can also be repaired by dropping the tests that fail."""
        if "tests" in report:
            ran = sum(report["tests"].get(kind, 0) for kind in ("passed", "failed", "subtests_passed"))
            if ran < self._ran:
                report["tests_lost_in_repair"] = self._ran - ran
            self._ran = max(self._ran, ran)

    async def _run_given(self, request: VerifyRequest, report: dict[str, Any], folder: Path) -> None:
        """Run the caller's tests by themselves, so nothing in the arguments of the check can leave them out."""
        result = await run_verification(request, folder, self.baseline)
        report["accept"] = result["status"]
        report["duration_ms"] = round(report["duration_ms"] + result["duration_ms"], 3)
        if report["status"] in _NOT_FAILING and result["status"] != "passed":
            report.update({key: result[key] for key in ("status", "exit_code", "output_tail")})
        if _some_left_out(result):
            report["accept_tests"] = result["tests"]
            if "skip_reasons" in result:
                report["accept_skip_reasons"] = result["skip_reasons"]

    async def _weigh(self, report: dict[str, Any]) -> None:
        """Decide whether a check that passes says anything about the work, and name the tests that do not."""
        given = self.given.request.args if self.given is not None and self._given_before == "passed" else ()
        skipped = await self._skipped_altogether() if _some_left_out(report) else []
        before, changed = await self._own_on_old_code([name for name in self.own if name not in skipped])
        weak = [name for name, status in before.items() if status in _NOT_FAILING]
        proven = self._failed(self._given_before) and report["accept"] == "passed"  # by the caller's tests
        silent = bool(self.own) and len(weak) + len(skipped) == len(self.own)
        if proven or silent:
            report["status"] = "passed" if proven else "inconclusive"
        # One the worker left alone is only there to keep passing.
        touched = [name for name in (*weak, *skipped) if any(covers(_file(name), path) for path in changed)]
        if any(self._is_checked(name) for name in before):
            failing = [name for name, status in before.items() if self._failed(status)]
            self._own_show_work = not touched and any(self._is_checked(name) for name in failing)
        if proven or not silent:
            weak = [name for name in weak if name in touched]
        if weak or given:
            report["pass_without_changes"] = [*weak, *given]
        if skipped:
            report["all_skipped"] = skipped

    async def _skipped_altogether(self) -> list[str]:
        """The package's tests of which not a single one runs."""
        skipped = []
        async for name, result in self._each_alone(self.own, self.work_dir):
            if result["status"] == "inconclusive" or result["exit_code"] == NO_TESTS:
                skipped.append(name)
        return skipped

    async def _each_alone(self, names: Iterable[str], folder: Path) -> AsyncIterator[tuple[str, dict[str, Any]]]:
        """Run these tests one name at a time, as far as the command allows it and the time suffices."""
        end = time.monotonic() + BASELINE_SECONDS
        for name in names:
            request = alone(self.request, (name,))
            if request is not None and time.monotonic() < end:
                yield name, await run_verification(quick(request), folder, self.baseline)

    async def _own_on_old_code(self, names: list[str]) -> tuple[dict[str, str], tuple[str, ...]]:
        """Status of each of these tests on the old code, and the test files the worker changed."""
        before: dict[str, str] = {}
        if names and self._changes_code and uses_pytest(self.request):
            async with self._old_code() as old:
                if old is not None:
                    async for name, result in self._each_alone(names, old[0]):
                        # A file without a single test does not fail, although pytest says so.
                        before[name] = "inconclusive" if result["exit_code"] == NO_TESTS else result["status"]
                    return before, old[1]
        return before, ()

    async def shows_work(self) -> bool:
        """Whether the check, which passes now, would fail without the work.

        A stopped worker never said that it was finished. If the check passes anyway, half a change looks like a
        whole one.
        """
        if self._failed(self._given_before):
            return True
        if self._own_show_work is not None:
            return self._own_show_work
        async with self._old_code() as old:
            if old is not None:
                return self._failed(await self._status(quick(self.request), old[0]))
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
                deletion_allowed=self._is_test,
            )
            # Someone else changed one of these tests in the meantime: there is no version from before.
            yield None if changes is None or moved.conflicts else (old.path, moved.applied)
        finally:
            await asyncio.to_thread(remove_copy, old)
