"""Finished work is delivered: failures from before the start do not count, a stopped worker's files are checked."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from fakepi import needs_sandbox, pi_service, run

from frontierease import acceptance, mcp_server
from frontierease import service as service_module
from frontierease.config import VerificationCommand
from frontierease.isolation import IsolationError, create_copy
from frontierease.pi_backend import PiStreamFilter
from frontierease.pytest_output import failed_tests, summary
from frontierease.verification import VerifyRequest, baseline_request, covers
from frontierease.workspace_changes import snapshot

pytestmark = needs_sandbox

OLD = "tests/test_old.py::test_network"
WRITE_FEATURE = """
Path("new.py").write_text("def answer():\\n    return 42\\n")
Path("tests/test_new.py").write_text("from new import answer\\ndef test_answer():\\n    assert answer() == 42\\n")
"""
# Stops a worker with a shell at once (`pi_stall_test_runs` 3) instead of after its time limit.
STALL = 'for n in range(9): tool("bash", "FAILED t.py::a - x\\n1 failed in 1s")\ntime.sleep(60)'
FEATURE: dict[str, Any] = {
    "template": "feature",
    "vars": {"spec": "spec.md", "tests": "tests/test_new.py", "files": "new.py,tests/test_new.py"},
    "verify": {"command": "check", "args": ["tests/test_new.py", "tests/test_old.py"]},
}


def _old_failure(workspace: Path) -> None:
    (workspace / "tests/test_old.py").write_text(
        "def test_fine():\n    pass\ndef test_network():\n    raise OSError('no network')\n"
    )


# --- failures from before the start -------------------------------------------------------------------------------------


@pytest.mark.parametrize("quiet", [[], ["-q"]])  # the profile and the caller may both ask for less output
async def test_a_failure_from_before_does_not_fail_the_package(tmp_path: Path, quiet: list[str]) -> None:
    service, workspace = pi_service(tmp_path, WRITE_FEATURE + 'reply("CHANGED: new.py " + prompt[-260:])')
    _old_failure(workspace)
    verify = {**FEATURE["verify"], "args": [*quiet, *FEATURE["verify"]["args"]]}
    result = await run(service, workspace, **{**FEATURE, "verify": verify})
    assert result["ok"] and result["isolation"] == {"applied": 2}
    check = result["verification"]
    assert check["status"] == "passed" and check["known_failures"] == [OLD] and "new_failures" not in check
    assert check["exit_code"] == 1
    assert check["output_tail"] == (f"FAILED {OLD} - OSError: no network" if quiet else "1 failed, 2 passed in 0.01s")
    assert (workspace / "new.py").exists()
    # The worker knows about it from the start.
    assert (
        f"already failed before you started, and the acceptance check does not count them: {OLD}" in result["summary"]
    )


async def test_a_new_failure_still_fails_and_is_named(tmp_path: Path) -> None:
    broken = WRITE_FEATURE + 'Path("tests/test_old.py").write_text("def test_fine():\\n    assert 0\\n" + '
    broken += '"def test_network():\\n    raise OSError()\\n")\nreply()'
    service, workspace = pi_service(tmp_path, broken)
    _old_failure(workspace)
    result = await run(service, workspace, **FEATURE)
    assert result["verification"]["status"] == "failed" and result["verification"]["known_failures"] == [OLD]
    assert result["verification"]["new_failures"] == ["tests/test_old.py::test_fine"]
    assert not (workspace / "new.py").exists()


async def test_a_test_the_package_has_to_make_pass_is_never_excused(tmp_path: Path) -> None:
    service, workspace = pi_service(tmp_path, 'Path("new.py").write_text("")\nreply()')
    _old_failure(workspace)
    package = {**FEATURE, "vars": {**FEATURE["vars"], "tests": "tests/test_old.py"}, "verify": {
        "command": "check", "args": ["tests/test_old.py"]}}  # fmt: skip
    result = await run(service, workspace, **package)
    assert result["verification"]["status"] == "failed"
    assert "known_failures" not in result["verification"]  # its own tests only: no run before the start


@pytest.mark.parametrize("named", [True, False])
async def test_a_test_written_before_the_work_counts_if_the_package_names_it(tmp_path: Path, named: bool) -> None:
    """Such a test fails before the start like an old failure. Only the caller knows better, so it must see the name."""
    service, workspace = pi_service(tmp_path, WRITE_FEATURE.replace("42", "7") + "reply()")
    given = "from pathlib import Path\ndef test_given():\n    assert '42' in Path('new.py').read_text()\n"
    (workspace / "tests/test_given.py").write_text(given)
    tests = "tests/test_new.py" + (",tests/test_given.py" if named else "")
    package = {**FEATURE, "vars": {**FEATURE["vars"], "tests": tests}, "verify": {
        "command": "check", "args": ["tests/test_new.py", "tests/test_given.py"]}}  # fmt: skip
    check = (await run(service, workspace, **package))["verification"]
    if named:
        assert check["status"] == "failed" and "known_failures" not in check
    else:
        assert check["status"] == "passed" and check["known_failures"] == ["tests/test_given.py::test_given"]
    assert "vars.tests" in mcp_server.VERIFY_SCHEMA["description"]


async def test_only_some_of_many_old_failures_are_named(tmp_path: Path) -> None:
    service, workspace = pi_service(tmp_path, WRITE_FEATURE + "reply()")
    (workspace / "tests/test_old.py").write_text("".join(f"def test_{n:02}():\n    assert 0\n" for n in range(12)))
    check = (await run(service, workspace, **FEATURE))["verification"]
    assert check["status"] == "passed" and check["known_failures_total"] == 12
    assert check["known_failures"] == [f"tests/test_old.py::test_{n:02}" for n in range(10)]


async def test_own_tests_are_not_excused_when_the_check_runs_a_whole_folder(tmp_path: Path) -> None:
    service, workspace = pi_service(tmp_path, 'Path("new.py").write_text("")\nreply()')
    _old_failure(workspace)
    (workspace / "tests/test_own.py").write_text("def test_own():\n    assert 0\n")
    package = {**FEATURE, "vars": {**FEATURE["vars"], "tests": "tests/test_own.py"}, "verify": {
        "command": "check", "args": ["tests"]}}  # fmt: skip
    check = (await run(service, workspace, **package))["verification"]
    assert check["status"] == "failed" and "new_failures" not in check
    assert check["known_failures"] == [OLD, "tests/test_own.py::test_own"]


async def test_repeating_old_failures_does_not_stop_the_worker(tmp_path: Path) -> None:
    again = f'for n in range(5): tool("bash", "FAILED {OLD} - x\\n1 failed, 3 passed in 1s")\nreply()'
    service, workspace = pi_service(tmp_path, WRITE_FEATURE + again, pi_stall_test_runs=2)
    _old_failure(workspace)
    result = await run(service, workspace, **FEATURE)
    assert result["ok"] and "worker_stopped" not in result["verification"]


@pytest.mark.parametrize(
    "package",
    [
        {"prompt": "make the tests pass"},
        {"template": "fix", "vars": {"files": "new.py", "failure": OLD}},
        {"template": "feature", "vars": {"spec": "spec.md", "tests": "all of them"}},
    ],
)
async def test_unclear_packages_report_old_failures_but_do_not_excuse_them(tmp_path: Path, package: Any) -> None:
    service, workspace = pi_service(tmp_path, 'Path("new.py").write_text("")\nreply(prompt[-200:])')
    _old_failure(workspace)
    result = await run(service, workspace, **package, verify={"command": "check", "args": ["tests/test_old.py"]})
    assert result["verification"]["status"] == "failed" and result["verification"]["known_failures"] == [OLD]
    assert "new_failures" not in result["verification"]
    assert not (workspace / "new.py").exists()
    assert f"before you started: {OLD}. Do not work on them unless the task is about them." in result["summary"]


async def test_a_shared_workspace_gives_no_excuse(tmp_path: Path) -> None:
    """There the failure may be left over from an earlier attempt at the same package."""
    service, workspace = pi_service(tmp_path, WRITE_FEATURE + "reply()", pi_shell=False)
    _old_failure(workspace)
    check = (await run(service, workspace, **FEATURE))["verification"]
    assert check["status"] == "failed" and check["known_failures"] == [OLD] and "new_failures" not in check


async def test_the_repair_turn_is_told_what_failed_before(tmp_path: Path) -> None:
    body = """
    if "--session" in sys.argv:
        Path("tests/test_new.py").write_text("def test_answer():\\n    assert open('new.py').read()\\n")
        Path("new.py").write_text(repr(prompt)); reply()
    else:
        Path("new.py").write_text("")
        Path("tests/test_new.py").write_text("def test_answer():\\n    assert 0\\n"); reply()
    """
    service, workspace = pi_service(tmp_path, body, pi_session_continuation=True)
    _old_failure(workspace)
    package = {**FEATURE, "verify": {**FEATURE["verify"], "repair_attempts": 1}}
    result = await run(service, workspace, **package)
    assert result["verification"]["status"] == "passed" and result["metrics"]["repair_attempts"] == 1
    assert f"and the acceptance check does not count them: {OLD}." in (workspace / "new.py").read_text()


def test_a_long_list_of_old_failures_is_shortened() -> None:
    note = acceptance.known_failures_note([f"t.py::a{number:02}" for number in range(25)], excused=False)
    assert "t.py::a19 and 5 more." in note and "t.py::a20" not in note


async def test_an_earlier_worker_is_no_excuse_for_the_fallback(tmp_path: Path, monkeypatch: Any) -> None:
    """The first worker breaks an old test in the shared workspace; the second may not call that failure old."""
    service, workspace = pi_service(tmp_path, WRITE_FEATURE + "reply()")
    (workspace / "tests/test_old.py").write_text("def test_fine():\n    pass\n")
    first = service.config.agents["coder"].model_copy(update={"pi_shell": False})
    service.config.agents["first"] = first
    real = service_module.cli.run_agent

    async def runner(agent: Any, prompt: str, work_dir: Path, *args: Any, **options: Any) -> Any:
        if agent is not first:
            return await real(agent, prompt, work_dir, *args, **options)
        assert work_dir == workspace
        (work_dir / "tests/test_old.py").write_text("def test_fine():\n    assert 0\n")
        raise service_module.BackendError("cli_failed")

    monkeypatch.setattr("frontierease.cli.run_agent", runner)
    result = await run(service, workspace, **{**FEATURE, "agent": "first", "fallback_agent": "coder"})
    assert result["routed_agent"] == "coder" and result["verification"]["status"] == "failed"


async def test_a_continued_session_gets_no_excuse(tmp_path: Path, monkeypatch: Any) -> None:
    runs: list[Any] = []

    async def before(*args: Any) -> frozenset[str]:
        runs.append(args)
        return frozenset()

    monkeypatch.setattr(acceptance, "failing_before", before)
    service, workspace = pi_service(tmp_path, WRITE_FEATURE + "reply()", pi_session_continuation=True)
    _old_failure(workspace)
    first = await run(service, workspace, **FEATURE)
    assert len(runs) == 1 and first["session_handle"]
    await run(service, workspace, **FEATURE, session_handle=first["session_handle"])
    assert len(runs) == 1


def _request(*args: str, argv: tuple[str, ...] = ("/usr/bin/python3", "-m", "pytest")) -> VerifyRequest:
    return VerifyRequest("check", VerificationCommand(argv=list(argv), timeout_seconds=600), args, 0)


def test_the_check_before_the_start_covers_only_what_can_tell_something(tmp_path: Path) -> None:
    (tmp_path / "tests/unit").mkdir(parents=True)
    for name in ("test_a.py", "test_b.py"):
        (tmp_path / "tests" / name).write_text("")

    def args(*given: str, targets: tuple[str, ...] = ()) -> tuple[str, ...] | None:
        limited = baseline_request(_request(*given), tmp_path, targets)
        return None if limited is None else limited.args

    assert args("-q", "tests/test_a.py", "tests/test_new.py") == ("-q", "tests/test_a.py")
    assert args("tests/test_a.py", "tests/test_b.py", targets=("tests/test_a.py",)) == ("tests/test_b.py",)
    assert args("tests/test_a.py::test_x", targets=("./tests/",)) is None
    assert args("tests/test_new.py") is None
    assert args() == () and args("tests") == ("tests",) and args("-m", "unit") == ("-m", "unit")
    assert baseline_request(_request(argv=("/usr/bin/npm", "test")), tmp_path, ()) is None
    limited = baseline_request(_request(), tmp_path, ())
    assert limited is not None and limited.command.timeout_seconds == 120


def test_covers_files_directories_and_test_ids() -> None:
    test = "tests/unit/test_a.py::TestA::test_x[1]"
    for target in ("tests", "tests/unit/", "./tests/unit/test_a.py", "tests/unit/test_a.py::TestA", test[:-3]):
        assert covers(target, test), target
    for target in ("tests/unit/test_a", "tests/uni", "tests/unit/test_a.py::Test", "test_a.py"):
        assert not covers(target, test), target


@pytest.mark.parametrize(
    ("output", "counts", "names"),
    [
        ("FAILED t.py::a[x y] - E: 3 failed\nERROR t.py::b\n1 failed, 2 passed, 1 error in 1s", (2, 2), {"t.py::a[x y]", "t.py::b"}),
        ("FAILED t.py::b - x\n2 failed in 1s", (2, 0), None),  # cut off by `tail`
        ("FAILED t.py::a - x\n1 failed in 1s\nFAILED t.py::b - x\n1 failed in 1s", (1, 0), {"t.py::b"}),
        ("3 passed in 1s", (0, 3), set()),
        # `-q` twice: no counts at the end; what a failing test printed is not the result
        (".FE [100%]\n=== FAILURES ===\nE  5 failed in 1s\nE    \nF\n== short test summary info ==\nFAILED t.py::a\nERROR t.py::b - x", None, {"t.py::a", "t.py::b"}),
        # the same with `-rE`: only errors are listed
        (".F [ 50%]\nE. [100%]\n== short test summary info ==\nERROR t.py::b - x", None, None),
        ("R,F [ 50%]\nF\n== short test summary info ==\nFAILED t.py::a - x", None, None),  # letters of a plugin
        # the reason of a skipped test may say anything
        ("sF [100%]\n== short test summary info ==\nSKIPPED [1] t.py:1: 3 failed before\nFAILED t.py::a", None, {"t.py::a"}),
        # a parameter may contain what usually separates the reason
        ("FAILED t.py::a[x - y] - E: [1]\nFAILED t.py::a[x - z]\nFAILED t.py::b - E: [1]\n3 failed in 1s", (3, 0), {"t.py::a[x - y]", "t.py::a[x - z]", "t.py::b"}),
        ("5 failed\n=== short test summary info ==\nFAILED t.py::a - x\n1 failed, 2 passed in 1s", (1, 2), {"t.py::a"}),
        ("no summary here", None, None),
    ],
)  # fmt: skip
def test_pytest_output(output: str, counts: Any, names: Any) -> None:
    assert summary(output) == (counts and {"failed": counts[0], "passed": counts[1]})
    assert failed_tests(output) == names


@pytest.mark.parametrize(
    ("options", "understood"), [(["-q"], True), (["-qq"], True), (["-qq", "-rE"], False), (["-q", "-rE"], False)]
)
def test_the_real_pytest_is_understood(tmp_path: Path, options: list[str], understood: bool) -> None:
    (tmp_path / "test_x.py").write_text(
        "import pytest\n@pytest.fixture\ndef broken():\n    raise OSError('5 failed')\n"
        "def test_error(broken): pass\ndef test_fine(): pass\n"
        # the comparison of two texts is explained with a line that consists of "E" only
        "@pytest.mark.parametrize('v', ['x - y'])\ndef test_fails(v): assert v == 'z'\n"
    )
    command = [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-c", "/dev/null", *options, "test_x.py"]
    output = subprocess.run(command, cwd=tmp_path, capture_output=True, text=True, timeout=60).stdout
    names = {"test_x.py::test_error", "test_x.py::test_fails[x - y]"}
    assert failed_tests(output) == (names if understood else None), output


@pytest.mark.parametrize(
    ("line", "instead"),
    [
        ('print("=== short', 'print("FAIL Required test coverage of 90% not reached")\nprint("=== short'),
        ("raise SystemExit(1 if failed else 0)", "raise SystemExit(2 if failed else 0)"),  # stopped during collection
    ],
)
async def test_a_check_that_fails_for_more_than_old_failures_is_not_excused(
    tmp_path: Path, line: str, instead: str
) -> None:
    service, workspace = pi_service(tmp_path, WRITE_FEATURE + "reply()")
    checker = tmp_path / "checker/pytest.py"
    assert line in checker.read_text()
    checker.write_text(checker.read_text().replace(line, instead))
    _old_failure(workspace)
    assert (await run(service, workspace, **FEATURE))["verification"]["status"] == "failed"


# --- a stopped worker ---------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("ending", "settings", "code"),
    [
        ("time.sleep(60)", {"timeout": 3}, "task_timeout"),
        (STALL, {"pi_stall_test_runs": 3}, "worker_stalled"),
        ('reply("my report would be", stop="length")', {}, "output_limit"),
    ],
)
async def test_finished_work_of_a_stopped_worker_is_delivered(
    tmp_path: Path, ending: str, settings: dict[str, Any], code: str
) -> None:
    service, workspace = pi_service(tmp_path, WRITE_FEATURE + ending, **settings)
    _old_failure(workspace)
    result = await run(service, workspace, **FEATURE)
    assert result["ok"] and "error" not in result and result["isolation"] == {"applied": 2}
    assert result["verification"]["status"] == "passed" and result["verification"]["worker_stopped"] == code
    assert code in result["summary"] and "unfinished" in result["summary"]
    assert (workspace / "new.py").exists()
    # The statistics still show that the deadline was reached.
    report = service.telemetry.timeout_report(task_id=result["task_id"])
    assert report["tasks_with_timeout_events"] == (1 if code == "task_timeout" else 0)


@pytest.mark.parametrize(
    ("body", "verification"),
    [
        ('Path("new.py").write_text("")\nPath("tests/test_new.py").write_text("def test_answer():\\n    assert 0\\n")\n', "failed"),
        ("", None),
    ],
)  # fmt: skip
async def test_unfinished_work_of_a_stopped_worker_stays_a_failure(
    tmp_path: Path, body: str, verification: Any
) -> None:
    service, workspace = pi_service(tmp_path, body + "time.sleep(60)", timeout=2)
    result = await run(service, workspace, **FEATURE)
    assert not result["ok"] and result["error"]["code"] == "task_timeout"
    check = result["verification"]
    assert check == "not_performed" if verification is None else check["status"] == verification
    assert not (workspace / "new.py").exists() and result["isolation"]["kept"]


async def test_a_declared_file_that_was_never_written_keeps_the_failure(tmp_path: Path) -> None:
    service, workspace = pi_service(tmp_path, WRITE_FEATURE + "time.sleep(60)", timeout=3)
    package = {**FEATURE, "vars": {**FEATURE["vars"], "files": "new.py,tests/test_new.py,docs.md"}, "verify": {
        "command": "check", "args": ["tests/test_new.py"]}}  # fmt: skip
    result = await run(service, workspace, **package)
    assert result["error"]["code"] == "task_timeout" and result["isolation"]["applied"] == 0
    assert result["verification"]["status"] == "passed" and result["verification"]["missing_files"] == ["docs.md"]


PASSES = "def test_fine():\n    pass\n"
NEEDS_NEW = "from new import answer\ndef test_answer():\n    assert answer() == 42\n"


@pytest.mark.parametrize(
    ("tests", "package", "isolated", "delivered"),
    [
        # The check passes without the work as well: no sign that a stopped worker was finished.
        ({"test_a.py": PASSES}, {"template": "change", "vars": {"files": "new.py", "task": "add answer()"}}, True, False),
        ({"test_a.py": PASSES}, {"prompt": "add answer()", "paths": ["new.py"]}, True, False),
        ({"test_a.py": PASSES}, {"prompt": "add answer()", "paths": ["new.py"]}, False, False),
        # The same with a failure that is excused.
        ({"test_a.py": PASSES, "test_old.py": "def test_network():\n    assert 0\n"},
         {"template": "feature", "vars": {"spec": "s.md", "tests": "tests/test_a.py", "files": "new.py"}}, True, False),
        # It failed before.
        ({"test_a.py": NEEDS_NEW}, {"prompt": "make it pass", "paths": ["new.py"]}, True, True),
        ({"test_a.py": NEEDS_NEW}, {"prompt": "make it pass", "paths": ["new.py"]}, False, True),
        ({"test_a.py": NEEDS_NEW},
         {"template": "feature", "vars": {"spec": "s.md", "tests": "tests/test_a.py", "files": "new.py"}}, True, True),
    ],
)  # fmt: skip
async def test_a_stopped_worker_is_finished_only_if_the_check_needs_its_work(
    tmp_path: Path, tests: dict[str, str], package: dict[str, Any], isolated: bool, delivered: bool
) -> None:
    write = 'Path("new.py").write_text("def answer():\\n    return 42\\n")\n'
    ending, settings, code = "time.sleep(60)", {"timeout": 3, "pi_shell": False}, "task_timeout"
    if isolated:
        ending, settings, code = STALL, {"pi_stall_test_runs": 3}, "worker_stalled"
    service, workspace = pi_service(tmp_path, write + ending, **settings)
    for name, text in tests.items():
        (workspace / "tests" / name).write_text(text)
    names = [f"tests/{name}" for name in tests]
    result = await run(service, workspace, **package, verify={"command": "check", "args": names})
    check = result["verification"]
    assert result["ok"] == delivered and check["status"] == ("passed" if delivered else "inconclusive")
    assert check.get("worker_stopped") == (code if delivered else None)
    assert (workspace / "new.py").exists() == (delivered or not isolated)
    left = list(workspace.glob(".frontierease-jobs/*/")) if not delivered and isolated else []
    assert [path.name for path in left] == ([Path(result["isolation"]["kept"]).name] if left else [])


@pytest.mark.parametrize(
    ("status", "shows"), [("passed", False), ("failed", True), ("timed_out", True), ("error", False), (None, False)]
)
async def test_only_a_clear_failure_without_the_work_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: str | None, shows: bool
) -> None:
    service, workspace = pi_service(tmp_path, "")
    before, copy = snapshot(workspace), create_copy(workspace, "job")

    async def check(*_: Any) -> dict[str, Any]:
        return {"status": status}

    def no_copy(*_: Any) -> None:
        raise IsolationError("isolation_too_large")

    monkeypatch.setattr(acceptance, "run_verification", check)
    if status is None:
        monkeypatch.setattr(acceptance, "create_copy", no_copy)
    request = VerifyRequest("check", service.config.verification_commands["check"], (), 0)
    assert await acceptance.Acceptance(request, workspace, copy.path, before).shows_work() is shows
    assert list(workspace.glob(".frontierease-jobs/*/")) == [copy.path]


async def test_a_new_test_file_shows_the_work_in_a_shared_workspace(tmp_path: Path) -> None:
    service, workspace = pi_service(tmp_path, WRITE_FEATURE + "time.sleep(60)", timeout=3, pi_shell=False)
    package = {**FEATURE, "verify": {"command": "check", "args": ["./tests/test_new.py"]}}
    result = await run(service, workspace, **package)
    assert result["ok"] and result["verification"]["worker_stopped"] == "task_timeout"


async def test_a_stopped_worker_is_not_reviewed_and_its_time_excludes_the_checks(tmp_path: Path) -> None:
    service, workspace = pi_service(tmp_path, WRITE_FEATURE + "time.sleep(60)", timeout=2)
    checker = tmp_path / "checker/pytest.py"
    checker.write_text("import time; time.sleep(1.5)\n" + checker.read_text())
    _old_failure(workspace)
    result = await run(service, workspace, **FEATURE, peer_review=True)
    assert result["ok"] and result["peer_review"] == {"status": "skipped"}
    assert 1900 < result["metrics"]["backend_roundtrip_ms"] < 3000


async def test_a_stopped_worker_without_a_check_stays_a_failure(tmp_path: Path) -> None:
    service, workspace = pi_service(tmp_path, WRITE_FEATURE + "time.sleep(60)", timeout=2)
    result = await run(service, workspace)
    assert result["error"]["code"] == "task_timeout" and not (workspace / "new.py").exists()


# --- what the caller learns ---------------------------------------------------------------------------------------------


async def test_the_reason_of_a_failure_reaches_the_caller(tmp_path: Path) -> None:
    service, workspace = pi_service(tmp_path, 'tool("write", "denied", error=True, path="a.py")\nreply()\nsys.exit(3)')
    result = await run(service, workspace)
    assert result["error"]["code"] == "cli_failed"
    assert result["error"]["detail"] == {"failed_tools": ["write"], "exit_code": 3}


async def test_a_cut_off_reply_is_continued_once(tmp_path: Path) -> None:
    body = """
    first = "--session" not in sys.argv
    with open("calls.txt", "a") as log: log.write("x")
    reply("half" if first else "whole", "length" if first else "stop")
    """
    service, workspace = pi_service(tmp_path, body, pi_session_continuation=True)
    result = await run(service, workspace)
    assert result["ok"] and result["summary"] == "whole" and (workspace / "calls.txt").read_text() == "xx"


async def test_an_unapplied_deletion_reaches_the_caller(tmp_path: Path) -> None:
    service, workspace = pi_service(tmp_path, 'for path in Path("pkg").iterdir(): path.unlink()\nreply()')
    (workspace / "pkg").mkdir()
    for number in range(12):
        (workspace / f"pkg/m{number:02}.py").write_text("x = 1\n")
    result = await run(service, workspace, paths=["pkg"])
    assert result["isolation"]["applied"] == 0 and result["isolation"]["deletions_not_applied_total"] == 12
    assert result["isolation"]["deletions_not_applied"] == [f"pkg/m{number:02}.py" for number in range(10)]
    assert (workspace / "pkg/m00.py").exists()


# --- stall detection ----------------------------------------------------------------------------------------------------


def _shell_runs(reduce: PiStreamFilter, *outputs: str) -> dict[str, Any] | None:
    for output in outputs:
        event = {"type": "tool_execution_end", "toolCallId": "c", "toolName": "bash", "isError": False,
                 "result": {"content": [{"type": "text", "text": output}]}}  # fmt: skip
        reduce(json.dumps(event).encode() + b"\n")
    return reduce.stalled


def _failing(*names: str, passed: int = 0) -> str:
    return "\n".join([*(f"FAILED {name} - x" for name in names), f"{len(names)} failed, {passed} passed in 1s"])


def test_other_failures_after_a_clean_run_are_no_standstill() -> None:
    """Order of the runs of a worker that was stopped by mistake: own tests clean, then the whole suite."""
    everything = _failing(*(f"t.py::old{number}" for number in range(28)), passed=1272)
    runs = [_failing(*"abcdefgh"), "39 passed in 1s", _failing(*"ijklmnop"), _failing("i"), _failing("i", passed=18)]
    assert _shell_runs(PiStreamFilter(4), *runs, everything) is None


def test_the_same_failures_again_and_again_are_a_standstill() -> None:
    one, both = _failing("a", passed=9), _failing("a", "b", passed=8)
    assert _shell_runs(PiStreamFilter(4), one, one, one, one) is None
    assert _shell_runs(PiStreamFilter(4), one, one, one, one, one) == {"reason": "no_test_progress", "best_failed": 1}
    assert _shell_runs(PiStreamFilter(4), one, both, one, both, one, both) is not None


def test_more_passing_tests_are_progress() -> None:
    assert _shell_runs(PiStreamFilter(2), *(_failing("a", passed=number) for number in range(6))) is None


def test_failures_from_before_the_start_are_no_standstill() -> None:
    known = frozenset({"a", "b"})
    assert _shell_runs(PiStreamFilter(2, known), *[_failing("a", passed=9)] * 5) is None
    assert _shell_runs(PiStreamFilter(2, known), *["1 failed, 9 passed in 1s"] * 5) is None  # names cut off
    assert _shell_runs(PiStreamFilter(2, known), *[_failing("a", "c", passed=9)] * 3) is not None
