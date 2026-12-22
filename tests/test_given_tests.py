"""What a passing check is worth: tests the caller wrote cannot be bent, tests that need no work are recognised."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest

from fakepi import needs_sandbox, pi_service, run
from test_batch_delegation import _call

from frontierease import cli, mcp_server, verification
from frontierease.errors import BackendError
from frontierease.jobs import JobManager
from frontierease.pi_backend import PI_CLI
from frontierease.service import Service
from frontierease.templates import BUILTIN_TEMPLATES
from frontierease.verification import VerifyRequest, alone

pytestmark = needs_sandbox

GIVEN = "import calc\ndef test_answer():\n    assert calc.answer() == 42\n"
OLD_CODE = "def answer():\n    return 0\n"


def _code(value: int) -> str:
    return f'Path("calc.py").write_text("def answer():\\n    return {value}\\n")\n'


def _test(body: str, name: str = "test_own.py") -> str:
    return f'Path("tests/{name}").write_text({("import calc" + chr(10) + body)!r})\n'


OWN = _test("def test_own():\n    assert calc.answer() == 42\n")
ALIBI = _test("def test_own():\n    pass\n")
RIGHT = _code(42) + OWN
WRONG = _code(7) + _test("def test_own():\n    assert calc.answer() == 7\n")


def _service(tmp_path: Path, body: str, **agent: Any) -> tuple[Service, Path]:
    service, workspace = pi_service(tmp_path, body, **agent)
    (workspace / "calc.py").write_text(OLD_CODE)
    (workspace / "tests/test_given.py").write_text(GIVEN)
    return service, workspace


def _package(template: str = "feature", **values: str) -> dict[str, Any]:
    names = {
        "feature": {"spec": "s.md", "tests": "tests/test_own.py", "files": "calc.py,tests/test_own.py"},
        "module": {"spec": "s.md", "tests": "tests/test_own.py", "module": "calc.py"},
        "tests": {"target": "calc.py", "tests": "tests/test_own.py"},
        "change": {"task": "answer 42", "files": "calc.py,tests/test_own.py"},
    }[template]
    return {"template": template, "vars": {**names, **values}, "verify": {"command": "check"}}


ACCEPT = {"accept": "tests/test_given.py"}


# --- tests the caller wrote ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize("template", ["feature", "module", "change"])
async def test_the_tests_of_the_caller_decide(tmp_path: Path, template: str) -> None:
    package = _package(template, **ACCEPT)
    if template == "change":
        package["verify"]["args"] = ["tests/test_own.py"]
    service, workspace = _service(tmp_path / "right", RIGHT + "reply(prompt[-300:])")
    result = await run(service, workspace, **package)
    check = result["verification"]
    assert result["ok"] and check["status"] == "passed" and check["accept"] == "passed"
    assert "pass_without_changes" not in check and "accept_restored" not in check
    assert (workspace / "calc.py").read_text() != OLD_CODE and "accept: tests/test_given.py" in result["summary"]

    service, workspace = _service(tmp_path / "wrong", WRONG + "reply()")
    result = await run(service, workspace, **package)
    check = result["verification"]
    assert check["status"] == "failed" and check["accept"] == "failed" and check["exit_code"] == 1
    assert "tests/test_given.py::test_answer" in check["output_tail"]
    assert (workspace / "calc.py").read_text() == OLD_CODE


async def test_they_do_not_make_up_for_a_failing_check(tmp_path: Path) -> None:
    broken = _test("def test_own():\n    assert calc.answer() == 7\n")
    service, workspace = _service(tmp_path, _code(42) + broken + "reply()")
    check = (await run(service, workspace, **_package(**ACCEPT)))["verification"]
    assert check["status"] == "failed" and check["accept"] == "passed" and check["exit_code"] == 1
    assert "tests/test_own.py::test_own" in check["output_tail"]
    assert (workspace / "calc.py").read_text() == OLD_CODE


@pytest.mark.parametrize(
    "tamper",
    [
        _test("def test_answer():\n    pass\n", "test_given.py"),
        'Path("tests/test_given.py").unlink()\n',
        'Path("tests/test_given.py").unlink(); Path("tests/test_given.py").mkdir()\n',
        'Path("tests/test_given.py").unlink(); Path("tests/test_given.py").symlink_to("test_own.py")\n',
    ],
)
@pytest.mark.parametrize("isolated", [True, False])
async def test_the_worker_cannot_bend_them(tmp_path: Path, tamper: str, isolated: bool) -> None:
    # Even a package that may change the whole folder.
    package = _package(files="calc.py tests", **ACCEPT)
    if "symlink" in tamper and not isolated:
        pytest.skip("the file is replaced, which the next case shows for a private copy")
    service, workspace = _service(tmp_path / "wrong", WRONG + tamper + "reply()", pi_shell=isolated)
    check = (await run(service, workspace, **package))["verification"]
    assert check["status"] == "failed" and check["accept"] == "failed"
    assert check["accept_restored"] == ["tests/test_given.py"]
    assert (workspace / "tests/test_given.py").read_text() == GIVEN

    package["verify"]["args"] = ["tests/test_own.py", "tests/test_given.py"]  # the check itself needs them as well
    service, workspace = _service(tmp_path / "right", RIGHT + tamper + "reply()", pi_shell=isolated)
    result = await run(service, workspace, **package)
    assert result["verification"]["status"] == "passed" and result["verification"]["accept_restored"]
    assert (workspace / "tests/test_given.py").read_text() == GIVEN
    assert not (workspace / "tests/test_given.py").is_symlink()


@pytest.mark.parametrize("isolated", [True, False])
async def test_the_worker_cannot_bend_them_during_the_check(tmp_path: Path, isolated: bool) -> None:
    """The check runs the worker's own tests, and with them any code it likes, before it comes to the caller's."""
    bends = "def test_own():\n    open('tests/test_given.py', 'w').write('def test_answer(): pass')\n"
    service, workspace = _service(tmp_path, _code(7) + _test(bends) + "reply()", pi_shell=isolated)
    check = (await run(service, workspace, **_package(**ACCEPT)))["verification"]
    assert check["status"] == "failed" and check["accept"] == "failed"
    assert check["accept_restored"] == ["tests/test_given.py"]
    assert (workspace / "tests/test_given.py").read_text() == GIVEN


async def test_putting_them_back_replaces_a_link_and_a_missing_folder(tmp_path: Path) -> None:
    """FrontierEase writes outside the sandbox, where a link of the worker may lead to any file of the user."""
    outside = tmp_path / "outside.txt"
    outside.write_text("private")
    own = 'Path("checks").mkdir(); Path("checks/test_own.py").write_text("import calc\\ndef test_own():\\n    assert calc.answer() == 42\\n")\n'
    package = _package(tests="checks/test_own.py", files="calc.py checks tests", **ACCEPT)
    for name, tamper in {
        "link": f'Path("tests/test_given.py").unlink(); Path("tests/test_given.py").symlink_to({str(outside)!r})\n',
        "folder": 'import shutil; shutil.rmtree("tests")\n',
    }.items():
        service, workspace = _service(tmp_path / name, _code(42) + own + tamper + "reply()")
        check = (await run(service, workspace, **package))["verification"]
        assert check["status"] == "passed" and check["accept_restored"] == ["tests/test_given.py"], name
        assert outside.read_text() == "private" and (workspace / "calc.py").read_text() != OLD_CODE


@pytest.mark.parametrize(
    "block",
    [
        'import shutil; shutil.rmtree("tests"); Path("tests").symlink_to("@OUTSIDE@")\n',
        'Path("tests/test_given.py").unlink(); Path("tests").chmod(0o555)\n',
    ],
)
@pytest.mark.parametrize("during_the_check", [False, True])
async def test_what_cannot_be_put_back_does_not_pass(tmp_path: Path, block: str, during_the_check: bool) -> None:
    """The original is written by FrontierEase itself, outside the sandbox: a worker must not choose where."""
    outside = tmp_path / "outside"
    outside.mkdir()
    block = block.replace("@OUTSIDE@", str(outside))
    body = RIGHT + block
    if during_the_check:
        own = "from pathlib import Path\ndef test_own():\n    assert calc.answer() == 42\n    " + block
        body = _code(42) + _test(own)
    service, workspace = _service(tmp_path, body + "reply()")
    result = await run(service, workspace, **_package(**ACCEPT))
    check = result["verification"]
    assert check["status"] == "failed" and check["accept"] == "failed" and "put back" in check["output_tail"]
    assert list(outside.iterdir()) == [] and (workspace / "calc.py").read_text() == OLD_CODE
    kept = workspace / result["isolation"]["kept"]
    if not (kept / "tests").is_symlink():
        (kept / "tests").chmod(0o755)  # pytest removes the folder later


@pytest.mark.parametrize(
    ("template", "args"), [("feature", ["tests/test_own.py", "tests/test_given.py"]), ("feature", ["tests"]), ("change", [])]
)
async def test_they_are_no_old_failures(tmp_path: Path, template: str, args: list[str]) -> None:
    """They fail before the start, but that is the point: the worker is not told to leave them alone."""
    service, workspace = _service(tmp_path, WRONG + "reply(str('already failed' in prompt))")
    package = {**_package(template, **ACCEPT), "verify": {"command": "check", "args": args}}
    result = await run(service, workspace, **package)
    assert result["verification"]["status"] == "failed" and result["summary"] == "False"

    (workspace / "tests/test_old.py").write_text("def test_network():\n    raise OSError\n")
    script = tmp_path / "pi" / PI_CLI
    script.write_text(script.read_text().replace("reply(str('already failed' in prompt))", "reply(prompt[-250:])"))
    result = await run(service, workspace, **package)
    if args != ["tests/test_own.py", "tests/test_given.py"]:
        assert "tests/test_old.py::test_network. Do not work on them" in result["summary"]
    assert "test_given.py::" not in result["summary"]


async def test_tests_among_other_words_are_no_old_failures_either(tmp_path: Path) -> None:
    service, workspace = _service(tmp_path, "reply(str('already failed' in prompt))")
    (workspace / "tests/test_own.py").write_text("def test_own():\n    assert 0\n")
    package = {**_package(tests="tests/test_own.py and more"), "verify": {"command": "check", "args": ["tests/test_own.py"]}}
    assert (await run(service, workspace, **package))["summary"] == "False"


async def test_old_failures_stay_excused_when_the_caller_wrote_all_tests(tmp_path: Path) -> None:
    service, workspace = _service(tmp_path, _code(42) + "reply()")
    (workspace / "tests/test_old.py").write_text("def test_network():\n    raise OSError\n")
    package = _package(tests="tests/test_given.py", files="calc.py", **ACCEPT)
    package["verify"]["args"] = ["tests"]
    check = (await run(service, workspace, **package))["verification"]
    assert check["status"] == "passed" and check["known_failures"] == ["tests/test_old.py::test_network"]


async def test_tests_that_never_end_are_not_passed(tmp_path: Path) -> None:
    """The check itself passes; only the caller's tests load the code that hangs."""
    own = 'Path("tests/test_own.py").write_text("def test_own():\\n    pass\\n")\n'
    service, workspace = _service(tmp_path, 'Path("calc.py").write_text("while True: pass")\n' + own + "reply()")
    commands = service.config.verification_commands
    commands["check"] = commands["check"].model_copy(update={"timeout_seconds": 2})
    (workspace / "tests/test_given.py").write_text("def test_answer():\n    " + GIVEN.replace("\n", "\n    ").strip())
    check = (await run(service, workspace, **_package(**ACCEPT)))["verification"]
    assert check["accept"] == "timed_out" and check["status"] == "timed_out"
    assert (workspace / "calc.py").read_text() == OLD_CODE


async def test_the_caller_may_change_them_while_the_package_waits(tmp_path: Path, monkeypatch: Any) -> None:
    service, workspace = _service(tmp_path, RIGHT + "reply()")
    admit = service._admit

    @asynccontextmanager
    async def late(*args: Any, **options: Any) -> Any:
        async with admit(*args, **options):
            (workspace / "tests/test_given.py").write_text(GIVEN.replace("42", "43"))
            yield

    monkeypatch.setattr(service, "_admit", late)
    check = (await run(service, workspace, **_package(**ACCEPT)))["verification"]
    assert check["status"] == "failed" and check["accept"] == "failed" and "accept_restored" not in check
    assert "43" in (workspace / "tests/test_given.py").read_text()


@pytest.mark.parametrize("code", ["cli_failed", "acp_usage_limited"])  # with and without a check afterwards
async def test_a_crashed_worker_leaves_no_bent_test_behind(tmp_path: Path, monkeypatch: Any, code: str) -> None:
    """In a shared workspace the next worker would take it for the original."""
    service, workspace = _service(tmp_path, WRONG + "reply()", pi_shell=False)
    service.config.agents["first"] = service.config.agents["coder"].model_copy()
    real = cli.run_agent

    async def runner(agent: Any, *args: Any, **options: Any) -> Any:
        if agent is not service.config.agents["first"]:
            assert (workspace / "tests/test_given.py").read_text() == GIVEN
            return await real(agent, *args, **options)
        (workspace / "tests/test_given.py").write_text("def test_answer():\n    pass\n")
        raise BackendError(code)

    monkeypatch.setattr(cli, "run_agent", runner)
    result = await run(service, workspace, **{**_package(**ACCEPT), "agent": "first", "fallback_agent": "coder"})
    assert result["routed_agent"] == "coder" and result["verification"]["accept"] == "failed"
    assert (workspace / "tests/test_given.py").read_text() == GIVEN


async def test_a_bent_test_is_named_even_if_the_repair_leaves_it_alone(tmp_path: Path) -> None:
    bends = _code(7) + "    " + ALIBI + "    " + _test("def test_answer():\n    pass\n", "test_given.py")
    body = 'if "--session" in sys.argv:\n    ' + _code(42) + "    " + OWN + "    reply(prompt)\nelse:\n    "
    service, workspace = _service(tmp_path, body + bends + "    reply()\n", pi_session_continuation=True)
    result = await run(service, workspace, **_package(**ACCEPT), verbose=True)
    check = result["verification"]
    assert check["status"] == "passed" and check["accept_restored"] == ["tests/test_given.py"]
    assert "so your changes to them were undone: tests/test_given.py\n" in result["response"]["result"]


async def test_a_repair_turn_learns_which_of_them_failed(tmp_path: Path) -> None:
    body = 'if "--session" in sys.argv:\n    ' + _code(42) + "    " + OWN
    body += '    reply(str("tests/test_given.py::test_answer" in prompt))\nelse:\n    '
    body += _code(7) + "    " + ALIBI + "    reply()\n"
    service, workspace = _service(tmp_path, body, pi_session_continuation=True)
    package = _package(**ACCEPT)
    package["verify"]["repair_attempts"] = 1
    result = await run(service, workspace, **package)
    assert result["verification"]["status"] == "passed" and result["verification"]["accept"] == "passed"
    assert result["summary"] == "True" and result["metrics"]["repair_attempts"] == 1


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"vars": {"accept": "tests/test_missing.py"}}, "invalid_template"),
        ({"vars": {"accept": "tests"}}, "invalid_template"),
        ({"vars": {"accept": "../ws/tests/test_given.py"}}, "invalid_template"),
        ({"vars": {"accept": "tests/link.py"}}, "invalid_template"),
        ({"vars": {"accept": "-x"}}, "invalid_template"),
        ({"vars": {"accept": "tests/test_$x.py"}}, "invalid_template"),
        ({"verify": None}, "invalid_verification"),
        ({"verify": {"command": "fixed"}}, "invalid_verification"),
    ],
)
async def test_unusable_ones_are_refused_before_a_worker_starts(
    tmp_path: Path, change: dict[str, Any], code: str
) -> None:
    service, workspace = _service(tmp_path, 'Path("started").touch()\nreply()')
    (workspace / "tests/link.py").symlink_to("test_given.py")
    (workspace / "tests/test_$x.py").write_text(GIVEN)  # exists, but the command does not take such a name
    commands = service.config.verification_commands
    commands["fixed"] = commands["check"].model_copy(update={"allow_args": False})
    package = _package("change", **ACCEPT)
    package["vars"].update(change.get("vars", {}))
    if "verify" in change:
        package["verify"] = change["verify"]
    arguments = {"agent": "coder", "workspace": str(workspace), **package}
    arguments = {key: value for key, value in arguments.items() if value is not None}
    jobs = JobManager.for_service(service)
    try:
        server = mcp_server.make_server(service, jobs=jobs)
        is_error, payload = await _call(server, "delegate_async", arguments)
        # The same without the check at submission.
        direct = await service.execute("delegate", arguments)  # type: ignore[arg-type]
        await asyncio.sleep(0)
    finally:
        await jobs.close()
    assert is_error and payload["error"]["code"] == code and "accept" in payload["error"]["detail"]
    assert not direct["ok"] and direct["error"]["code"] == code
    assert not (workspace / "started").exists() and not (workspace / ".frontierease-jobs").exists()


def test_callers_and_workers_are_told() -> None:
    assert "accept" in mcp_server.VERIFY_SCHEMA["description"]
    offered = [name for name, template in BUILTIN_TEMPLATES.items() if "accept" in template.variables]
    assert offered == ["feature", "module", "change", "fix"]
    for name in offered:
        assert "`accept`" in BUILTIN_TEMPLATES[name].body and "accept" not in BUILTIN_TEMPLATES[name].required


# --- tests that need no work --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("template", ["feature", "module"])
async def test_tests_that_need_no_work_prove_nothing(tmp_path: Path, template: str) -> None:
    for name, body in {"nothing else": ALIBI, "with code": _code(7) + ALIBI}.items():
        service, workspace = _service(tmp_path / name, body + "reply()")
        result = await run(service, workspace, **_package(template))
        check = result["verification"]
        assert check["status"] == "inconclusive" and check["pass_without_changes"] == ["tests/test_own.py"]
        # The worker says it is finished, so its work is delivered like work without a check.
        assert result["ok"] and (workspace / "tests/test_own.py").exists()
        assert result["metrics"]["verification_status"] == "inconclusive"
        assert not (workspace / ".frontierease-jobs").exists()

    service, workspace = _service(tmp_path / "real", RIGHT + "reply()")
    check = (await run(service, workspace, **_package(template)))["verification"]
    assert check["status"] == "passed" and "pass_without_changes" not in check


async def test_the_tests_may_be_named_by_their_folder(tmp_path: Path) -> None:
    for body, status in ((ALIBI, "inconclusive"), (RIGHT, "passed")):
        service, workspace = _service(tmp_path / status, body + "reply()")
        (workspace / "tests/test_given.py").unlink()
        check = (await run(service, workspace, **_package(tests="tests", files="calc.py tests")))["verification"]
        assert check["status"] == status


async def test_tests_with_unusual_names_are_weighed_too(tmp_path: Path) -> None:
    for value, status in (("0", "inconclusive"), ("calc.answer()", "passed")):
        own = f"import calc\ndef test_own():\n    assert {value} in (0, 42) and {value} == {value if value == '0' else 42}\n"
        write = f'Path("checks").mkdir(); Path("checks/own.py").write_text({own!r})\n'
        service, workspace = _service(tmp_path / status, _code(42) + write + "reply()")
        package = _package(tests="checks/own.py", files="calc.py,checks/own.py")
        assert (await run(service, workspace, **package))["verification"]["status"] == status


async def test_only_pytest_is_weighed(tmp_path: Path) -> None:
    """A linter also passes on the old code; that says nothing about the work."""
    service, workspace = _service(tmp_path, RIGHT + "reply()")
    commands = service.config.verification_commands
    linter = tmp_path / "pytest-venv" / "lint"
    linter.parent.mkdir()
    linter.write_text("import sys\n[compile(open(name).read(), name, 'exec') for name in sys.argv[1:] if name != '-q']\n")
    commands["check"] = commands["check"].model_copy(
        update={"argv": [commands["check"].argv[0], str(linter)], "read_only_paths": [linter.parent]}
    )
    check = (await run(service, workspace, **_package()))["verification"]
    assert check["status"] == "passed" and "pass_without_changes" not in check


async def test_tests_that_someone_else_changed_meanwhile_are_not_weighed(tmp_path: Path, monkeypatch: Any) -> None:
    """The version from before the work is gone, so nothing can be said about it."""
    service, workspace = _service(tmp_path, RIGHT + "reply()")
    (workspace / "tests/test_own.py").write_text("import calc\n")
    real = cli.run_agent

    async def runner(*args: Any, **options: Any) -> Any:
        result = await real(*args, **options)
        (workspace / "tests/test_own.py").write_text("def test_other():\n    pass\n")
        return result

    monkeypatch.setattr(cli, "run_agent", runner)
    check = (await run(service, workspace, **_package()))["verification"]
    assert check["status"] == "passed" and "pass_without_changes" not in check


async def test_a_peer_review_follows_all_the_more(tmp_path: Path) -> None:
    """Tests that prove nothing are no reason to skip the review, and no failure of the fix after it."""
    body = 'if "Review files" in prompt:\n    reply("calc.py:2 wrong answer"); raise SystemExit\n'
    service, workspace = _service(tmp_path, body + _code(7) + ALIBI + "reply()", pi_session_continuation=True)
    result = await run(service, workspace, **_package(), peer_review=True)
    assert result["verification"]["status"] == "inconclusive"
    assert result["peer_review"] == {"status": "fixed", "defects": 1}


async def test_one_test_that_needs_the_work_is_enough(tmp_path: Path) -> None:
    service, workspace = _service(tmp_path, "")
    (workspace / "tests/test_own.py").write_text("def test_before():\n    pass\n")
    more = _test("def test_before():\n    pass\ndef test_own():\n    assert calc.answer() == 42\n")
    script = tmp_path / "pi" / PI_CLI
    script.write_text(script.read_text() + _code(42) + more + "reply()")
    check = (await run(service, workspace, **_package()))["verification"]
    assert check["status"] == "passed" and "pass_without_changes" not in check


@pytest.mark.parametrize(
    "package",
    [
        _package("tests"),
        {**_package("tests"), "paths": ["tests"]},
        {**_package("tests"), "paths": ["tests/test_own.py", "tests/conftest.py"]},
        _package("tests", tests="checks/own.py"),
        _package(files="tests/test_own.py"),
    ],
)
async def test_tests_for_existing_code_are_no_alibi(tmp_path: Path, package: dict[str, Any]) -> None:
    name = package["vars"]["tests"]
    write = f'Path({name!r}).parent.mkdir(exist_ok=True)\nPath({name!r}).write_text("def test_own():\\n    pass\\n")\n'
    service, workspace = _service(tmp_path, write + "reply()")
    check = (await run(service, workspace, **package))["verification"]
    assert check["status"] == "passed" and "pass_without_changes" not in check and (workspace / name).exists()


async def test_one_alibi_among_several_files_is_named(tmp_path: Path) -> None:
    """The others show the work, so the package counts. A file that only has to keep passing is no alibi."""
    alibi = _test("def test_more():\n    pass\n", "test_more.py")
    names = "tests/test_own.py, tests/test_more.py, tests/test_kept.py"
    package = _package(tests=names, files=f"calc.py, {names}")
    service, workspace = _service(tmp_path / "finished", RIGHT + alibi + "reply()")
    (workspace / "tests/test_kept.py").write_text("def test_kept():\n    pass\n")
    check = (await run(service, workspace, **package))["verification"]
    assert check["status"] == "passed" and check["pass_without_changes"] == ["tests/test_more.py"]

    # A stopped worker may not have come to the tests that matter.
    for name, body, delivered in (("stub", RIGHT + alibi, False), ("complete", RIGHT, True)):
        service, workspace = _service(tmp_path / name, body + STALL, pi_stall_test_runs=3)
        (workspace / "tests/test_kept.py").write_text("def test_kept():\n    pass\n")
        (workspace / "tests/test_more.py").write_text("import calc\ndef test_more():\n    assert calc.answer() == 42\n")
        result = await run(service, workspace, **package)
        assert result["ok"] == delivered
        assert result["verification"]["status"] == ("passed" if delivered else "inconclusive")


@pytest.mark.parametrize("helper", ["tests/conftest.py", "tests/data.txt", "conftest.py"])
async def test_what_the_tests_need_goes_with_them(tmp_path: Path, helper: str) -> None:
    """Without it an alibi would fail on the old code and look like a real test."""
    service, workspace = _service(tmp_path, "")
    checker = tmp_path / "checker/pytest.py"
    checker.write_text(
        checker.read_text().replace("failed, reasons", f'assert Path("{helper}").exists()\nfailed, reasons', 1)
    )
    script = tmp_path / "pi" / PI_CLI
    script.write_text(script.read_text() + ALIBI + f'Path("{helper}").write_text("")\nreply()')
    package = _package(files=f"calc.py tests/test_own.py {helper}")
    assert (await run(service, workspace, **package))["verification"]["status"] == "inconclusive"


async def test_the_callers_tests_show_the_work_when_the_workers_do_not(tmp_path: Path) -> None:
    service, workspace = _service(tmp_path, _code(42) + ALIBI + "reply()")
    check = (await run(service, workspace, **_package(**ACCEPT)))["verification"]
    assert check["status"] == "passed" and check["pass_without_changes"] == ["tests/test_own.py"]


async def test_the_caller_learns_that_its_own_tests_needed_no_work(tmp_path: Path) -> None:
    service, workspace = _service(tmp_path, RIGHT + "reply()")
    (workspace / "tests/test_given.py").write_text("def test_given():\n    pass\n")
    check = (await run(service, workspace, **_package(**ACCEPT)))["verification"]
    assert check["status"] == "passed" and check["pass_without_changes"] == ["tests/test_given.py"]

    service, workspace = _service(tmp_path / "both", _code(42) + ALIBI + "reply()")
    (workspace / "tests/test_given.py").write_text("def test_given():\n    pass\n")
    check = (await run(service, workspace, **_package(**ACCEPT)))["verification"]
    assert check["status"] == "inconclusive"
    assert check["pass_without_changes"] == ["tests/test_own.py", "tests/test_given.py"]


async def test_a_shared_workspace_cannot_tell(tmp_path: Path) -> None:
    service, workspace = _service(tmp_path, ALIBI + "reply()", pi_shell=False)
    check = (await run(service, workspace, **_package()))["verification"]
    assert check["status"] == "passed" and "pass_without_changes" not in check


# --- a stopped worker ---------------------------------------------------------------------------------------------------

STALL = 'for n in range(9): tool("bash", "FAILED t.py::a - x\\n1 failed in 1s")\ntime.sleep(60)'


@pytest.mark.parametrize(
    ("body", "values", "delivered"),
    [
        (_code(42) + ALIBI, {}, False),
        (_code(42) + ALIBI, ACCEPT, True),
        (RIGHT, {}, True),
        (_code(7) + ALIBI, ACCEPT, False),
    ],
)
async def test_an_alibi_does_not_deliver_a_stopped_worker(
    tmp_path: Path, body: str, values: dict[str, str], delivered: bool
) -> None:
    service, workspace = _service(tmp_path, body + STALL, pi_stall_test_runs=3)
    result = await run(service, workspace, **_package(**values))
    assert result["ok"] == delivered and result["verification"].get("worker_stopped") == (
        "worker_stalled" if delivered else None
    )
    assert ((workspace / "calc.py").read_text() != OLD_CODE) == delivered
    if not delivered:
        assert result["verification"]["status"] == ("failed" if values else "inconclusive")


@pytest.mark.parametrize(
    ("package", "body"),
    [(_package("tests"), ALIBI), (_package(tests="tests/test_given.py", files="calc.py", **ACCEPT), _code(42))],
)
async def test_an_old_failure_does_not_show_the_work_of_a_stopped_worker(
    tmp_path: Path, package: dict[str, Any], body: str
) -> None:
    """Without the work the check says the same: only the test that failed all along."""
    service, workspace = _service(tmp_path, body + STALL, pi_stall_test_runs=3)
    (workspace / "tests/test_given.py").write_text("def test_given():\n    pass\n")
    (workspace / "tests/test_old.py").write_text("def test_network():\n    raise OSError\n")
    result = await run(service, workspace, **{**package, "verify": {"command": "check", "args": ["tests"]}})
    assert result["error"]["code"] == "worker_stalled" and result["verification"]["status"] == "inconclusive"
    assert result["verification"]["known_failures"] == ["tests/test_old.py::test_network"]


FINE = "def test_fine():\n    pass\n"


@pytest.mark.parametrize(
    ("body", "other", "tests", "args", "delivered"),
    [
        (RIGHT, FINE, [], ["tests/test_other.py"], False),
        (RIGHT, FINE, ["tests/test_other.py"], ["tests/test_other.py"], False),
        (RIGHT, GIVEN, [], ["tests/test_other.py"], False),  # failed before, so the check excuses it
        (RIGHT + _test(GIVEN, "test_new.py"), FINE, [], ["tests/test_new.py"], True),  # needs the work
        (RIGHT, FINE, [], ["tests"], True),
        (RIGHT, FINE, [], ["-q"], True),  # everything
        (RIGHT + _test(FINE, "test_more.py"), FINE, ["tests/test_more.py"], ["-q"], False),  # maybe unfinished
    ],
)
async def test_only_tests_that_the_check_runs_show_the_work(
    tmp_path: Path, body: str, other: str, tests: list[str], args: list[str], delivered: bool
) -> None:
    """The caller may name other tests for the check. Those of the package fail without the work, but maybe also with it."""
    service, workspace = _service(tmp_path, body + STALL, pi_stall_test_runs=3)
    (workspace / "tests/test_given.py").rename(workspace / "tests/test_other.py").write_text(other)
    names = ",".join(["tests/test_own.py", *tests])
    package = {**_package(tests=names, files=f"calc.py,{names}"), "verify": {"command": "check", "args": args}}
    result = await run(service, workspace, **package)
    assert result["ok"] == delivered
    assert result["verification"]["status"] == ("passed" if delivered else "inconclusive")


@pytest.mark.parametrize("named", [True, False])
async def test_a_slow_check_does_not_show_the_work_of_a_stopped_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, named: bool
) -> None:
    """On the old code the check gets little time. If it is cut off there, it may just be slow."""
    monkeypatch.setattr(verification, "BASELINE_SECONDS", 1.5)
    slow = _test("import time\ndef test_own():\n    time.sleep(2)\n")
    service, workspace = _service(tmp_path, slow + STALL, pi_stall_test_runs=3)
    package = _package() if named else {"prompt": "x", "verify": {"command": "check", "args": ["tests/test_own.py"]}}
    result = await run(service, workspace, **package)
    assert result["error"]["code"] == "worker_stalled" and result["verification"]["status"] == "inconclusive"


@pytest.mark.parametrize(("seconds", "delivered"), [(2, False), (0, True)])
async def test_a_test_of_the_caller_that_was_cut_off_before_the_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seconds: int, delivered: bool
) -> None:
    """It may have hung because the work was missing, unless it takes as long with the work."""
    monkeypatch.setattr(verification, "BASELINE_SECONDS", 1.5)
    service, workspace = _service(tmp_path, _code(42) + ALIBI + STALL, pi_stall_test_runs=3)
    waits = f"import calc, time\ndef test_answer():\n    time.sleep({seconds} if calc.answer() == 42 else 2)\n"
    (workspace / "tests/test_given.py").write_text(waits)
    result = await run(service, workspace, **_package(**ACCEPT))
    assert result["ok"] == delivered and result["verification"]["accept"] == "passed"
    assert result["verification"]["status"] == ("passed" if delivered else "inconclusive")


async def test_a_deleted_test_does_not_deliver_a_stopped_worker(tmp_path: Path) -> None:
    """The check passes because the test that failed is gone. It is gone in the comparison as well."""
    service, workspace = _service(tmp_path, 'Path("tests/test_given.py").unlink()\n' + STALL, pi_stall_test_runs=3)
    (workspace / "tests/test_fine.py").write_text(FINE)
    package = {"paths": ["calc.py", "tests/test_given.py"], "verify": {"command": "check", "args": ["tests"]}}
    result = await run(service, workspace, prompt="make it pass", **package)
    assert result["error"]["code"] == "worker_stalled" and result["verification"]["status"] == "inconclusive"
    assert (workspace / "tests/test_given.py").read_text() == GIVEN


async def test_a_file_without_tests_proves_nothing(tmp_path: Path) -> None:
    service, workspace = _service(tmp_path, _code(42) + _test("") + "reply()")
    (workspace / "tests/test_fine.py").write_text(FINE)
    package = {**_package(), "verify": {"command": "check", "args": ["tests/test_own.py", "tests/test_fine.py"]}}
    check = (await run(service, workspace, **package))["verification"]
    assert check["status"] == "inconclusive" and check["pass_without_changes"] == ["tests/test_own.py"]


async def test_a_rewritten_test_does_not_deliver_a_stopped_worker(tmp_path: Path) -> None:
    """The test failed before and passes now, but only because the worker emptied it."""
    service, workspace = _service(tmp_path, _test("def test_answer():\n    pass\n", "test_given.py") + STALL, pi_stall_test_runs=3)
    verify = {"command": "check", "args": ["tests/test_given.py"]}
    result = await run(service, workspace, prompt="make it pass", verify=verify)
    assert result["error"]["code"] == "worker_stalled" and result["verification"]["status"] == "inconclusive"
    assert (workspace / "tests/test_given.py").read_text() == GIVEN


async def test_a_fallback_worker_gets_no_credit_for_the_first_one(tmp_path: Path, monkeypatch: Any) -> None:
    """The first worker leaves finished code in the shared workspace. Before it, the caller's tests failed."""
    service, workspace = _service(tmp_path, OWN + "reply()")
    service.config.agents["first"] = service.config.agents["coder"].model_copy(update={"pi_shell": False})
    real = cli.run_agent

    async def runner(agent: Any, *args: Any, **options: Any) -> Any:
        if agent is not service.config.agents["first"]:
            return await real(agent, *args, **options)
        (workspace / "calc.py").write_text(OLD_CODE.replace("0", "42"))
        raise BackendError("cli_failed")

    monkeypatch.setattr(cli, "run_agent", runner)
    result = await run(service, workspace, **{**_package(**ACCEPT), "agent": "first", "fallback_agent": "coder"})
    check = result["verification"]
    assert result["routed_agent"] == "coder" and check["status"] == "passed" and check["accept"] == "passed"
    assert check["pass_without_changes"] == ["tests/test_own.py"]


async def test_a_continued_session_is_judged_by_the_callers_tests_too(tmp_path: Path) -> None:
    body = 'if "--session" in sys.argv:\n    ' + _code(42) + "    " + ALIBI + "    reply()\nelse:\n    reply()\n"
    service, workspace = _service(tmp_path, body, pi_session_continuation=True)
    package = _package(**ACCEPT)
    package["verify"]["repair_attempts"] = 0
    first = await run(service, workspace, **package)
    assert first["verification"]["status"] == "failed"
    second = await run(service, workspace, **package, session_handle=first["session_handle"])
    assert second["verification"]["status"] == "passed" and second["verification"]["accept"] == "passed"


def test_the_command_runs_named_tests_alone(tmp_path: Path) -> None:
    service, _workspace = _service(tmp_path, "")
    request = VerifyRequest("check", service.config.verification_commands["check"], ("-q", "tests"), 0)
    limited = alone(request, ("tests/test_own.py",))
    assert limited is not None and limited.args == ("tests/test_own.py",)
    assert alone(request, ()) is None and alone(request, ("--rootdir=/tmp/x.py",)) is None
    assert alone(request, ("tests/test_a.py;",)) is None
