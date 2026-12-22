"""Read what pytest reports at the end of a run: what became of the tests, which failed, and why some were skipped."""

from __future__ import annotations

import re
from collections import Counter

_MAX = 2**63 - 1
_COUNT_LINE = re.compile(r"\b(?:no tests ran|\d+ (?:failed|errors?|passed))\b")
_COUNTS = {
    "failed": re.compile(r"\b(\d+) failed\b"),
    "errors": re.compile(r"\b(\d+) errors?\b"),
    "passed": re.compile(r"\b(\d+) passed\b"),
}
# The last line of a run, the only one with all the numbers: "1 failed, 2 passed, 3 skipped, 4 subtests passed in 0.80s".
_FINAL = re.compile(r"=* ?(\d{1,9} [a-z]+(?: [a-z]+)?(?:, \d{1,9} [a-z]+(?: [a-z]+)?)*) in [\d.]+s(?: \([\d:]+\))?(?: =*)?")
_NUMBER = re.compile(r"(\d+) ([a-z]+(?: [a-z]+)?)")
# What pytest calls a result, in words or as a letter, and what it counts as here.
_KINDS = {
    **dict.fromkeys(("passed", "xpassed", ".", "X"), "passed"),
    **dict.fromkeys(("failed", "error", "errors", "F", "E"), "failed"),
    **dict.fromkeys(("skipped", "s", "-"), "skipped"),
    **dict.fromkeys(("xfailed", "x"), "xfailed"),
    # The letter also stands for a failed one; then its test fails as well.
    **dict.fromkeys(("subtests passed", "u"), "subtests_passed"),
}
# "SKIPPED [2] tests/test_a.py:3: needs a server", one line per place and reason, if `-r` asks for them with an "s".
_SKIPPED = re.compile(r"SKIPPED \[(\d{1,9})\] ([^:]+)(?::\d+)?: ?(.*)")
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
        elif _SKIPPED.fullmatch(line.rstrip()):
            continue  # its reason may contain anything
        elif _SECTION in line:
            pending, in_section = [], True
        elif _COUNT_LINE.search(line):
            counts, names, pending, in_section = line, pending, [], False
    # With `-q` given twice pytest ends with the named failures and prints no counts.
    return (None, pending) if in_section else (counts, names)


def _letters(text: str) -> str:
    """The letters pytest prints while the tests run, up to its first section."""
    shown = []
    for line in text.splitlines():
        if line.startswith("=="):
            break
        if _LETTERS.fullmatch(line.rstrip()):
            shown.append(line.split("[")[0])
    return "".join(shown)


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
    letters = _letters(text) if counts is None else ""
    failed = letters.count("F") + letters.count("E") if counts is None else counts["failed"]
    return frozenset(names) if names is not None and len(names) == failed else None


def _lines(pattern: re.Pattern[str], text: str) -> list[re.Match[str]]:
    return [match for line in text.splitlines() if (match := pattern.fullmatch(line.strip())) is not None]


def tally(text: str) -> dict[str, int]:
    """What became of the tests of a check, without zeros; empty when the output does not say."""
    found = [(word, int(number)) for line in _lines(_FINAL, text) for number, word in _NUMBER.findall(line.group(1))]
    from_letters = not found
    if from_letters:
        found = [(letter, 1) for letter in _letters(text)]
    counts: dict[str, int] = {}
    for name, number in found:
        if name in _KINDS and number:
            counts[_KINDS[name]] = counts.get(_KINDS[name], 0) + number
    if counts and from_letters:
        # A file that is skipped as a whole has no letter.
        named = sum(int(skip.group(1)) for skip in _lines(_SKIPPED, text))
        if named > counts.get("skipped", 0):
            counts["skipped"] = named
    return counts


def skip_reasons(text: str) -> list[str]:
    """Why tests were skipped, once per file and reason, most tests first: "[2] tests/test_a.py: needs a server"."""
    numbers: Counter[str] = Counter()
    for skip in _lines(_SKIPPED, text):
        numbers[f"{skip.group(2)}: {skip.group(3)}"] += int(skip.group(1))
    return [f"[{number}] {reason}" for reason, number in numbers.most_common()]


def without_skips(text: str) -> str:
    """The output without the lines that `skip_reasons` returns: they may be many and explain no failure."""
    return "\n".join(line for line in text.splitlines() if not _SKIPPED.fullmatch(line.rstrip()))
