"""A skipped test is green without showing anything: it is counted and explained, and never proves the work by itself."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

from fakepi import needs_sandbox, run
from test_given_tests import ACCEPT, GIVEN, OWN, RIGHT, STALL, _code, _package, _service, _test

from frontierease import acceptance, verification
from frontierease.acceptance import Acceptance
from frontierease.config import VerificationCommand
from frontierease.pytest_output import skip_reasons, tally, without_skips
from frontierease.verification import Baseline, VerifyRequest, run_verification

SKIP = "import unittest\ndef test_{name}():\n    raise unittest.SkipTest('needs Node 22')\n"
SKIPPED = _test(SKIP.format(name="own"))
WHOLE_FILE = "import unittest\nraise unittest.SkipTest('needs Node 22')\n"
OWN_FILE = "tests/test_own.py"
MORE_FILE = "tests/test_more.py"


# --- what pytest says ---------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("output", "counts"),
    [
        ("..s [100%]\n2 passed, 1 skipped in 0.80s", {"passed": 2, "skipped": 1}),
        ("==== 1 failed, 2 errors, 1 xpassed, 3 warnings in 63.10s (0:01:03) ====", {"failed": 3, "passed": 1}),
        ("2 failed, 1 passed, 3 subtests passed in 1s", {"failed": 2, "passed": 1, "subtests_passed": 3}),
        ("2 skipped, 1 xfailed in 1s", {"skipped": 2, "xfailed": 1}),
        # a check may start pytest more than once
        ("1 passed in 1s\n2 skipped in 1s", {"passed": 1, "skipped": 2}),
        # `-q` twice: letters only, and none for a file that is skipped as a whole
        (".s-xXuE [ 50%]\nF [100%]\n=== FAILURES ===\nF", {"passed": 2, "skipped": 2, "xfailed": 1, "subtests_passed": 1, "failed": 2}),
        (".s [100%]\n=== short test summary info ===\nSKIPPED [1] a.py:1: x\nSKIPPED [2] b.py:1: y", {"passed": 1, "skipped": 3}),
        ("=== short test summary info ===\nSKIPPED [1] a.py:1: x", {"skipped": 1}),
        ("no tests ran in 0.01s", {}),
        ("3 deselected in 0.01s", {}),
        ("all 3 passed, 2 skipped", {}),  # not a line of pytest
        ("", {}),
    ],
)  # fmt: skip
def test_the_numbers_are_read(output: str, counts: dict[str, int]) -> None:
    assert tally(output) == counts


def test_reasons_are_read_and_left_out_of_the_output() -> None:
    output = (
        "s\nSKIPPED [1] tests/a.py:3: no server\nFAILED tests/a.py::b\nSKIPPED [2] tests/b.py: needs [x]: y  \n"
        "SKIPPED [2] tests/a.py:9: no server\nSKIPPED [1] tests/c.py:9: no server\n1 failed"
    )
    assert skip_reasons(output) == ["[3] tests/a.py: no server", "[2] tests/b.py: needs [x]: y", "[1] tests/c.py: no server"]
    assert without_skips(output) == "s\nFAILED tests/a.py::b\n1 failed"


MIXED = """
import pytest
def test_fine(): pass
@pytest.mark.skip(reason="needs a server")
@pytest.mark.parametrize("n", [1, 2])
def test_server(n): pass
@pytest.mark.xfail(reason="later")
def test_later(): assert 0
@pytest.mark.xfail(reason="later")
def test_already(): pass
"""


def _pytest(*options: str, **more: Any) -> VerifyRequest:
    argv = [sys.executable, "-B", "-m", "pytest", "-p", "no:cacheprovider", *options]
    return VerifyRequest("unit", VerificationCommand(argv=argv, allow_args=True, **more), (), 0)


@pytest.fixture
def unsandboxed(monkeypatch: pytest.MonkeyPatch) -> None:
    """The sandbox does not contain the pytest that runs these tests."""
    monkeypatch.setattr(verification.shutil, "which", lambda *_, **__: None)


@pytest.mark.parametrize("options", [[], ["-q"], ["-qq"], ["-v"]])
async def test_the_real_pytest_is_counted(tmp_path: Path, unsandboxed: None, options: list[str]) -> None:
    (tmp_path / "pytest.ini").write_text("[pytest]\naddopts = --color=yes -ra\n")
    (tmp_path / "test_mixed.py").write_text(MIXED)
    (tmp_path / "test_whole.py").write_text("import pytest\npytest.skip('no such system', allow_module_level=True)\n")
    report = await run_verification(_pytest(*options), tmp_path)
    assert report["status"] == "passed" and report["tests"] == {"passed": 2, "skipped": 3, "xfailed": 1}
    first, second = report["skip_reasons"]
    assert first.startswith("[2] test_mixed.py") and first.endswith("needs a server")
    assert second.startswith("[1] test_whole.py") and second.endswith("no such system")
    assert "SKIPPED [" not in report["output_tail"] and "\x1b" not in report["output_tail"]


async def test_an_excused_failure_does_not_make_up_for_skipped_tests(tmp_path: Path, unsandboxed: None) -> None:
    (tmp_path / "test_own.py").write_text(SKIP.format(name="own"))
    (tmp_path / "test_old.py").write_text("def test_old(): raise OSError\n")
    old = frozenset({"test_old.py::test_old"})
    report = await run_verification(_pytest("-q"), tmp_path, Baseline(old, excused=old))
    assert report["known_failures"] == [*old] and report["tests"] == {"failed": 1, "skipped": 1}
    assert report["status"] == "inconclusive"


async def test_failures_are_named_whatever_the_project_prefers(tmp_path: Path, unsandboxed: None) -> None:
    (tmp_path / "pytest.ini").write_text("[pytest]\naddopts = -rN\n")
    (tmp_path / "test_a.py").write_text("def test_bad(): assert 0\ndef test_worse(oops): pass\ndef test_fine(): pass\n")
    report = await run_verification(_pytest("-q"), tmp_path, Baseline(frozenset({"test_a.py::test_bad"})))
    assert report["status"] == "failed" and report["tests"] == {"failed": 2, "passed": 1}
    assert report["known_failures"] == ["test_a.py::test_bad"] and report["new_failures"] == ["test_a.py::test_worse"]


@pytest.mark.parametrize("on_the_command_line", [True, False])
async def test_what_the_operator_asks_pytest_for_wins(
    tmp_path: Path, unsandboxed: None, monkeypatch: pytest.MonkeyPatch, on_the_command_line: bool
) -> None:
    (tmp_path / "test_mixed.py").write_text(MIXED)
    monkeypatch.setenv("PYTEST_ADDOPTS", "-k nothing" if on_the_command_line else "-rx")
    request = _pytest("-q", "-rx") if on_the_command_line else _pytest("-q", allow_env=["PYTEST_ADDOPTS"])
    report = await run_verification(request, tmp_path)
    assert report["tests"]["skipped"] == 2 and "skip_reasons" not in report and "XFAIL" in report["output_tail"]


async def test_only_pytest_is_read_like_this(tmp_path: Path, unsandboxed: None) -> None:
    linter = VerificationCommand(argv=[sys.executable, "-c", "print('ss\\n2 skipped in 0.1s')"])
    report = await run_verification(VerifyRequest("lint", linter, (), 0), tmp_path)
    assert report["status"] == "passed" and "tests" not in report


@pytest.mark.parametrize("mark", ["skip", "xfail(run=False)"])
async def test_a_check_without_a_test_that_passed_says_nothing(tmp_path: Path, unsandboxed: None, mark: str) -> None:
    (tmp_path / "test_a.py").write_text(f"import pytest\n@pytest.mark.{mark}\ndef test_a(): pass\n")
    report = await run_verification(_pytest("-q"), tmp_path)
    assert report["status"] == "inconclusive" and report["exit_code"] == 0 and "passed" not in report["tests"]


@pytest.mark.parametrize("option", ["-q", "-qq"])
async def test_a_check_that_finds_no_test_at_all_fails(tmp_path: Path, unsandboxed: None, option: str) -> None:
    (tmp_path / "test_own.py").write_text("import pytest\npytest.importorskip('no_such_module')\n")
    report = await run_verification(_pytest(option), tmp_path)
    assert (report["status"], report["exit_code"], report["tests"]) == ("inconclusive", 5, {"skipped": 1})
    (tmp_path / "test_own.py").write_text("")
    report = await run_verification(_pytest(option), tmp_path)
    assert (report["status"], report["exit_code"]) == ("failed", 5) and "tests" not in report


async def test_only_a_few_reasons_are_named(tmp_path: Path, unsandboxed: None) -> None:
    tests = [f"@pytest.mark.skip(reason='{n} {'x' * 300}')\ndef test_{n}(): pass\n" for n in range(8)]
    (tmp_path / "test_a.py").write_text("import pytest\ndef test_fine(): pass\n" + "".join(tests))
    report = await run_verification(_pytest("-q"), tmp_path)
    assert report["tests"] == {"passed": 1, "skipped": 8} and report["skip_reasons"][5:] == ["and 3 more"]
    assert max(map(len, report["skip_reasons"])) == 200


async def test_expected_failures_prove_nothing_either(tmp_path: Path, unsandboxed: None) -> None:
    (tmp_path / "test_other.py").write_text("def test_other(): pass\n")
    (tmp_path / "test_own.py").write_text("import pytest\n@pytest.mark.xfail\ndef test_own(): assert 0\n")
    report = await Acceptance(_pytest("-q"), tmp_path, tmp_path, own=("test_own.py",)).run()
    assert report["tests"] == {"passed": 1, "xfailed": 1}
    assert report["status"] == "inconclusive" and report["all_skipped"] == ["test_own.py"]


# --- what the caller sees -----------------------------------------------------------------------------------------------


@needs_sandbox
async def test_the_caller_learns_how_many_were_skipped_and_why(tmp_path: Path) -> None:
    body = _code(42) + _test("def test_own():\n    assert calc.answer() == 42\n" + SKIP.format(name="node"))
    service, workspace = _service(tmp_path, body + "reply()")
    check = (await run(service, workspace, **_package()))["verification"]
    assert check["status"] == "passed" and check["tests"] == {"passed": 1, "skipped": 1}
    assert check["skip_reasons"] == [f"[1] {OWN_FILE}: needs Node 22"]
    assert "all_skipped" not in check and "pass_without_changes" not in check and "SKIPPED" not in check["output_tail"]


@needs_sandbox
@pytest.mark.parametrize("isolated", [True, False])
@pytest.mark.parametrize("template", ["feature", "module", "tests"])
async def test_own_tests_that_never_ran_prove_nothing(tmp_path: Path, template: str, isolated: bool) -> None:
    """Whatever they would do on the old code, and although the rest of the check passes."""
    for name, args in {"alone": [OWN_FILE], "among others": ["tests"]}.items():
        code = "" if template == "tests" else _code(42)
        service, workspace = _service(tmp_path / name, code + SKIPPED + "reply()", pi_shell=isolated)
        (workspace / "tests/test_given.py").write_text("def test_other():\n    pass\n")
        package = {**_package(template), "verify": {"command": "check", "args": args}}
        result = await run(service, workspace, **package)
        check = result["verification"]
        assert check["status"] == "inconclusive" and check["all_skipped"] == [OWN_FILE], name
        assert "pass_without_changes" not in check and check["skip_reasons"] == [f"[1] {OWN_FILE}: needs Node 22"]
        # The worker says it is finished, so its work is delivered like work without a check.
        assert result["ok"] and (workspace / OWN_FILE).exists()
        assert result["metrics"]["verification_status"] == "inconclusive"


@needs_sandbox
@pytest.mark.parametrize("flags", [[], ["-q"]])  # with two of them pytest prints no counts
@pytest.mark.parametrize("tests", [WHOLE_FILE, SKIP.format(name="more")])
async def test_one_file_that_never_ran_is_named(tmp_path: Path, tests: str, flags: list[str]) -> None:
    names = [OWN_FILE, MORE_FILE]
    service, workspace = _service(tmp_path, RIGHT + _test(tests, "test_more.py") + "reply()")
    package = _package(tests=",".join(names), files=",".join(["calc.py", *names]))
    package["verify"]["args"] = [*flags, *names]
    check = (await run(service, workspace, **package))["verification"]
    assert check["status"] == "passed" and check["tests"] == {"passed": 1, "skipped": 1}
    assert check["all_skipped"] == [MORE_FILE] and "pass_without_changes" not in check


@needs_sandbox
async def test_a_file_that_skips_itself_counts_like_skipped_tests(tmp_path: Path) -> None:
    """pytest calls it a failure if nothing else is left, but a repair or another worker would not help."""
    service, workspace = _service(tmp_path, _code(42) + _test(WHOLE_FILE) + "reply()")
    result = await run(service, workspace, **_package())
    check = result["verification"]
    assert (check["status"], check["exit_code"], check["all_skipped"]) == ("inconclusive", 5, [OWN_FILE])
    assert check["skip_reasons"] == [f"[1] {OWN_FILE}: needs Node 22"] and result["metrics"]["repair_attempts"] == 0
    assert "return 42" in (workspace / "calc.py").read_text()


@needs_sandbox
async def test_the_callers_tests_must_run_as_well(tmp_path: Path) -> None:
    service, workspace = _service(tmp_path, RIGHT + "reply()")
    (workspace / "tests/test_given.py").write_text(SKIP.format(name="given"))
    result = await run(service, workspace, **_package(**ACCEPT))
    check = result["verification"]
    assert (check["status"], check["accept"]) == ("inconclusive", "inconclusive")
    assert check["accept_tests"] == {"skipped": 1} and check["tests"] == {"passed": 1}
    assert check["accept_skip_reasons"] == ["[1] tests/test_given.py: needs Node 22"] and "skip_reasons" not in check
    # Nothing speaks against the work, so the caller finds it in the workspace.
    assert result["ok"] and (workspace / OWN_FILE).exists() and "kept" not in result["isolation"]


@needs_sandbox
async def test_the_callers_tests_do_not_settle_it_if_they_only_failed_before(tmp_path: Path) -> None:
    """On the old code they could not even be loaded; with the work they load and are skipped."""
    service, workspace = _service(tmp_path, RIGHT + 'Path("extra.py").write_text("")\nreply()')
    (workspace / "tests/test_given.py").write_text("import extra\n" + SKIP.format(name="given"))
    package = _package(**ACCEPT, files=f"calc.py,extra.py,{OWN_FILE}")
    check = (await run(service, workspace, **package))["verification"]
    assert (check["status"], check["accept"]) == ("inconclusive", "inconclusive")


@needs_sandbox
async def test_nothing_runs_again_if_nothing_was_skipped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []

    async def counted(request: VerifyRequest, folder: Path, *more: Any) -> dict[str, Any]:
        calls.append(folder.name)
        return await run_verification(request, folder, *more)

    monkeypatch.setattr(acceptance, "run_verification", counted)
    service, workspace = _service(tmp_path, RIGHT + "reply()")
    assert (await run(service, workspace, **_package()))["verification"]["status"] == "passed"
    assert len(calls) == 2 and calls[0] != calls[1]  # the check, and the package's tests on the old code


@needs_sandbox
async def test_some_of_the_callers_tests_may_be_skipped(tmp_path: Path) -> None:
    service, workspace = _service(tmp_path, RIGHT + "reply()")
    (workspace / "tests/test_given.py").write_text(GIVEN + SKIP.format(name="given"))
    package = {**_package(**ACCEPT), "verify": {"command": "check", "args": ["tests"]}}  # the check runs them as well
    check = (await run(service, workspace, **package))["verification"]
    assert (check["status"], check["accept"]) == ("passed", "passed") and "all_skipped" not in check
    assert check["tests"] == {"passed": 2, "skipped": 1} and check["accept_tests"] == {"passed": 1, "skipped": 1}
    assert check["skip_reasons"] == check["accept_skip_reasons"] == ["[1] tests/test_given.py: needs Node 22"]


@needs_sandbox
async def test_the_callers_tests_make_up_for_skipped_ones(tmp_path: Path) -> None:
    service, workspace = _service(tmp_path, _code(42) + SKIPPED + "reply()")
    check = (await run(service, workspace, **_package(**ACCEPT)))["verification"]
    assert (check["status"], check["accept"]) == ("passed", "passed") and "accept_tests" not in check
    assert check["all_skipped"] == [OWN_FILE]

    # But not if they are right already without the work, and not for a check that fails.
    service, workspace = _service(tmp_path / "no work", _code(42) + SKIPPED + "reply()")
    (workspace / "tests/test_given.py").write_text("def test_given():\n    pass\n")
    check = (await run(service, workspace, **_package(**ACCEPT)))["verification"]
    assert (check["status"], check["accept"]) == ("inconclusive", "passed")

    service, workspace = _service(tmp_path / "wrong", _code(7) + SKIPPED + "reply()")
    result = await run(service, workspace, **_package(**ACCEPT))
    assert (result["verification"]["status"], result["verification"]["accept"]) == ("failed", "failed")
    assert not (workspace / OWN_FILE).exists()


@needs_sandbox
@pytest.mark.parametrize(
    ("body", "delivered"),
    [
        (_code(42) + SKIPPED, False),
        (_code(42) + OWN + _test(SKIP.format(name="more"), "test_more.py"), False),  # written, but never ran
        (_code(42) + OWN, True),  # the skipped file was there before
    ],
)
async def test_skipped_tests_do_not_deliver_a_stopped_worker(tmp_path: Path, body: str, delivered: bool) -> None:
    service, workspace = _service(tmp_path, body + STALL, pi_stall_test_runs=3)
    (workspace / MORE_FILE).write_text(SKIP.format(name="before"))
    names = f"{OWN_FILE},{MORE_FILE}"
    result = await run(service, workspace, **_package(tests=names, files=f"calc.py,{names}"))
    assert result["ok"] == delivered
    assert result["verification"]["status"] == ("passed" if delivered else "inconclusive")


# --- a repair that drops tests ------------------------------------------------------------------------------------------

TWO = "def test_own():\n    assert calc.answer() == 42\ndef test_sum():\n    assert 1 + 1 == {}\n"
SKIPS_ONE = "import unittest\n" + TWO.format("3").replace("assert 1 + 1 == 3", "raise unittest.SkipTest('flaky')")


@needs_sandbox
@pytest.mark.parametrize(
    ("second", "tests", "lost"),
    [
        (TWO.format("2"), {"passed": 2}, None),
        (TWO.format("2") + "def test_new():\n    pass\n", {"passed": 3}, None),
        ("def test_own():\n    assert calc.answer() == 42\n", {"passed": 1}, 1),
        (SKIPS_ONE, {"passed": 1, "skipped": 1}, 1),
    ],
)
async def test_the_caller_learns_when_a_repair_drops_tests(
    tmp_path: Path, second: str, tests: dict[str, int], lost: int | None
) -> None:
    body = f"if '--session' in sys.argv:\n    {_test(second)}    reply(); raise SystemExit\n"
    service, workspace = _service(
        tmp_path, body + _code(42) + _test(TWO.format("3")) + "reply()", pi_session_continuation=True
    )
    result = await run(service, workspace, **_package())
    check = result["verification"]
    assert result["metrics"]["repair_attempts"] == 1 and check["status"] == "passed"
    assert check["tests"] == tests and check.get("tests_lost_in_repair") == lost


async def test_dropped_tests_stay_known_in_later_checks(tmp_path: Path, unsandboxed: None) -> None:
    """A review may be followed by one more check."""
    check = Acceptance(_pytest("-q"), tmp_path, tmp_path)
    lost = []
    for names in (("a", "b", "c"), ("a",), ("a",), ("a", "b", "c")):
        (tmp_path / "test_own.py").write_text("".join(f"def test_{name}(): pass\n" for name in names))
        lost.append((await check.run()).get("tests_lost_in_repair"))
    assert lost == [None, 2, 2, None]
