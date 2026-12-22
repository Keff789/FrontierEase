"""Read what pytest reports at the end of a run: how many tests failed, and which ones."""

from __future__ import annotations

import re

_MAX = 2**63 - 1
_COUNT_LINE = re.compile(r"\b(?:no tests ran|\d+ (?:failed|errors?|passed))\b")
_COUNTS = {
    "failed": re.compile(r"\b(\d+) failed\b"),
    "errors": re.compile(r"\b(\d+) errors?\b"),
    "passed": re.compile(r"\b(\d+) passed\b"),
}
# "FAILED tests/test_a.py::test_b[x] - AssertionError: ..."; the reason is missing when it does not fit the line.
_NAMED_FAILURE = re.compile(r"(?:FAILED|ERROR) ([^\s\[][^\[]*?(?:\[.*?\])?)(?: - .*)?")
# ".F.E    [100%]": one letter per test, printed while the tests run; plugins add letters of their own.
_LETTERS = re.compile(r"\S+ *\[ *\d+%\]|[.FEsxX]+")
_SECTION = "short test summary info"


def _last_run(text: str) -> tuple[str | None, list[str] | None]:
    """The last line with test counts, if any, and the failures named for that run."""
    counts: str | None = None
    names: list[str] | None = None
    pending: list[str] = []
    in_section = False
    for line in text.splitlines():
        named = _NAMED_FAILURE.fullmatch(line.rstrip())
        if named:
            pending.append(named.group(1))
        elif _SECTION in line:
            pending, in_section = [], True
        elif _COUNT_LINE.search(line):
            counts, names, pending, in_section = line, pending, [], False
    # With `-q` given twice pytest ends with the named failures and prints no counts.
    return (None, pending) if in_section else (counts, names)


def _failures_shown(text: str) -> int:
    """How many failures pytest shows as letters before its first section."""
    shown = 0
    for line in text.splitlines():
        if line.startswith("=="):
            break
        if _LETTERS.fullmatch(line.rstrip()):
            shown += line.count("F") + line.count("E")
    return shown


def summary(text: str) -> dict[str, int] | None:
    """Failed (errors included) and passed tests of the last run in `text`; None when it shows no counts."""
    line = _last_run(text)[0]
    if line is None:
        return None
    counts = {}
    for name, pattern in _COUNTS.items():
        match = pattern.search(line)
        counts[name] = min(int(match.group(1)), _MAX) if match else 0
    return {"failed": min(counts["failed"] + counts["errors"], _MAX), "passed": counts["passed"]}


def failed_tests(text: str) -> frozenset[str] | None:
    """Names of the tests that failed in the last run; None unless every failure is named (`-r` can hide some)."""
    names = _last_run(text)[1]
    counts = summary(text)
    failed = _failures_shown(text) if counts is None else counts["failed"]
    return frozenset(names) if names is not None and len(names) == failed else None
