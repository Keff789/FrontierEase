"""A worker may change more in its private copy than reaches the workspace. The check has to pass without the rest."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from fakepi import needs_sandbox, run
from test_given_tests import ACCEPT, OLD_CODE, OWN, STALL, _code, _package, _service, _test

from frontierease import acceptance, cli
from frontierease.isolation import ISOLATION_DIR

pytestmark = needs_sandbox

# The answer is right only with a certain `base.py`, which is not part of the package.
CALC = 'Path("calc.py").write_text("import base\\ndef answer():\\n    return base.ANSWER\\n")\n'
BASE = 'Path("base.py").write_text("ANSWER = 42\\n")\n'
TEST_FILE = "tests/test_own.py"


def _files(folder: Path) -> dict[str, str]:
    found = (path for path in folder.rglob("*") if path.is_file() and ISOLATION_DIR not in path.parts)
    return {path.relative_to(folder).as_posix(): path.read_text() for path in found}


def _turns(first: str, second: str = "") -> str:
    """The second turn is either a repair, which nobody should ask for, or the caller who goes on."""
    return f'if "--session" in sys.argv:\n    {second or "pass"}\nelse:\n' + "".join(
        f"    {line}\n" for line in first.splitlines()
    ) + 'reply("previous worker" in prompt and "another worker" or "done")'


def _needs(kind: str) -> tuple[str, dict[str, str], str, str]:
    """What a worker does, the files that were there before, what the package may change, and what it needs beyond."""
    if kind == "added":
        return CALC + OWN + BASE, {}, "calc.py", "base.py"
    if kind == "modified":
        return CALC + OWN + BASE, {"base.py": "ANSWER = 0\n"}, "calc.py", "base.py"
    # A test for the old behaviour. Its folder is declared, but only a file that is named itself may be deleted.
    old = {"tests/test_old.py": "import calc\ndef test_old():\n    assert calc.answer() == 0\n"}
    return _code(42) + OWN + 'Path("tests/test_old.py").unlink()\n', old, "calc.py,tests", "tests/test_old.py"


@pytest.mark.parametrize("kind", ["added", "modified", "deleted"])
async def test_a_check_must_not_need_more_than_the_package(tmp_path: Path, kind: str) -> None:
    work, existing, files, needed = _needs(kind)
    service, workspace = _service(tmp_path, _turns(work), pi_session_continuation=True)
    for name, text in existing.items():
        (workspace / name).write_text(text)
    agents = service.config.agents
    agents["other"] = agents["coder"].model_copy(update={"routing": "strong"})
    agents["coder"] = agents["coder"].model_copy(update={"routing": "standard"})
    before = _files(workspace)
    package = _package(files=f"{files},{TEST_FILE}")
    package["verify"]["args"] = ["tests"]

    first = await run(service, workspace, **package, agent="auto")
    check = first["verification"]
    assert check["status"] == "failed" and "tests/test_" in check["output_tail"]
    assert check["passes_only_with"] == [needed + " (deleted)" * (kind == "deleted")]
    # Neither another turn nor another worker can change that: it is up to the caller.
    assert first["metrics"]["repair_attempts"] == 0 and "fallback_chain" not in first
    assert _files(workspace) == before and first["isolation"]["applied"] == 0
    kept = workspace / first["isolation"]["kept"]
    assert [path for path in kept.parent.iterdir() if path.is_dir()] == [kept]
    assert (kept / needed).exists() == (kind != "deleted")

    # The caller allows it, and the worker has nothing left to do.
    package["vars"]["files"] += f",{needed}"
    second = await run(service, workspace, **package, session_handle=first["session_handle"])
    assert second["verification"]["status"] == "passed" and "passes_only_with" not in second["verification"]
    assert "answer() == 42" in _files(workspace)[TEST_FILE] and (workspace / needed).exists() == (kind != "deleted")
    assert not (workspace / ISOLATION_DIR).exists()


@pytest.mark.parametrize("exists", [False, True])
async def test_a_test_file_nobody_has_written_yet_belongs_to_the_package(tmp_path: Path, exists: bool) -> None:
    """Even if the caller forgot to list it. One that exists is only there to pass."""
    service, workspace = _service(tmp_path, _code(42) + OWN + "reply()")
    if exists:
        (workspace / TEST_FILE).write_text("def test_own():\n    assert 0\n")
    # A name that leads elsewhere is nothing to write, but no reason to refuse the package either.
    package = _package(files="calc.py", tests=f"{TEST_FILE}::test_own ../elsewhere/test_x.py")
    package["verify"]["args"] = [TEST_FILE]
    result = await run(service, workspace, **package)
    if exists:
        assert result["verification"]["passes_only_with"] == result["outside_paths"] == [TEST_FILE]
    else:
        assert result["verification"]["status"] == "passed" and result["isolation"] == {"applied": 2}
        assert "42" in (workspace / TEST_FILE).read_text() and "outside_paths" not in result


async def test_a_description_of_the_tests_names_no_file(tmp_path: Path) -> None:
    """Otherwise finished work of a stopped worker would seem to lack the files `all`, `of` and `them`."""
    service, workspace = _service(tmp_path, _code(42) + STALL, pi_stall_test_runs=3)
    package = _package(files="calc.py", tests="all of them")
    package["verify"]["args"] = ["tests/test_given.py"]
    result = await run(service, workspace, **package)
    assert result["ok"] and result["verification"]["worker_stopped"] == "worker_stalled"


async def test_changes_the_check_does_not_need_are_only_reported(tmp_path: Path) -> None:
    more = 'Path("notes.txt").write_text("x")\n' + _test("def test_more():\n    pass\n", "test_more.py")
    service, workspace = _service(tmp_path, _code(42) + OWN + more + "reply()")
    package = _package()
    package["verify"]["args"] = ["tests"]
    result = await run(service, workspace, **package)
    check = result["verification"]
    assert check["status"] == "passed" and "passes_only_with" not in check
    # The numbers are those of what was delivered: test_given and test_own.
    assert check["tests"] == {"passed": 2}
    assert result["isolation"] == {"applied": 2, "skipped": ["notes.txt", "tests/test_more.py"]}
    assert not (workspace / ISOLATION_DIR).exists()


@pytest.mark.parametrize(("extra", "shell", "times"), [("", True, 1), (BASE, True, 2), (BASE, False, 1)])
async def test_the_check_is_repeated_only_if_something_stays_behind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extra: str, shell: bool, times: int
) -> None:
    """In a shared workspace, everything the worker does is there at once."""
    real, checks = acceptance.run_verification, []

    async def counting(request: Any, folder: Path, *rest: Any) -> dict[str, Any]:
        report = await real(request, folder, *rest)
        if request.args == ("tests",) and "calc.answer" in (folder / TEST_FILE).read_text():
            checks.append(report["duration_ms"])
        return report

    monkeypatch.setattr(acceptance, "run_verification", counting)
    service, workspace = _service(tmp_path, _code(42) + OWN + extra + "reply()", pi_shell=shell)
    package = _package("change")  # names no tests, so nothing else is run
    package["verify"]["args"] = ["tests"]
    result = await run(service, workspace, **package)
    assert result["verification"]["status"] == "passed" and len(checks) == times
    assert result["verification"]["duration_ms"] == pytest.approx(sum(checks), abs=0.01)


async def test_a_file_somebody_else_changed_meanwhile_counts_as_it_is_now(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, workspace = _service(tmp_path, CALC + OWN + BASE + "reply()")
    (workspace / "base.py").write_text("ANSWER = 0\n")
    real = cli.run_agent

    async def runner(*args: Any, **options: Any) -> Any:
        result = await real(*args, **options)
        (workspace / "base.py").write_text("ANSWER = 40 + 2\n")
        return result

    monkeypatch.setattr(cli, "run_agent", runner)
    result = await run(service, workspace, **_package())
    assert result["verification"]["status"] == "passed" and "base" in (workspace / "calc.py").read_text()
    assert (workspace / "base.py").read_text() == "ANSWER = 40 + 2\n"


async def test_the_tests_of_the_caller_are_repeated_as_well(tmp_path: Path) -> None:
    """Also if tests of the worker rewrite them in the second copy."""
    bend = "from pathlib import Path\ndef test_own():\n    Path('tests/test_given.py').write_text('def test_answer(): pass')\n"
    service, workspace = _service(tmp_path, CALC + _test(bend) + BASE + "reply()")
    package = _package(**ACCEPT)
    package["verify"]["args"] = [TEST_FILE]
    check = (await run(service, workspace, **package))["verification"]
    assert check["status"] == check["accept"] == "failed" and check["passes_only_with"] == ["base.py"]
    assert check["accept_restored"] == ["tests/test_given.py"] and (workspace / "calc.py").read_text() == OLD_CODE


async def test_work_that_cannot_be_separated_is_not_delivered(tmp_path: Path) -> None:
    """A link in place of a folder is not delivered, and nothing can be put back behind it."""
    link = 'import shutil; shutil.rmtree("lib"); Path("lib").symlink_to("/usr/lib")\n'
    service, workspace = _service(tmp_path, _turns(_code(42) + OWN + link), pi_session_continuation=True)
    (workspace / "lib").mkdir()
    (workspace / "lib/old.py").write_text("old\n")
    result = await run(service, workspace, **_package())
    check = result["verification"]
    assert check["status"] == "error" and check["output_tail"].endswith("the package: lib/old.py (deleted)")
    assert result["metrics"]["repair_attempts"] == 0 and result["isolation"]["kept"]
    assert (workspace / "calc.py").read_text() == OLD_CODE and (workspace / "lib/old.py").read_text() == "old\n"


async def test_only_a_few_files_are_named(tmp_path: Path) -> None:
    many = 'for n in range(12): Path(f"extra_{n:02}.py").write_text("")\n'
    own = _test("from pathlib import Path\ndef test_own():\n    assert len([*Path().glob('extra_*')]) == 12\n")
    service, workspace = _service(tmp_path, _code(42) + own + many + "reply()")
    check = (await run(service, workspace, **_package()))["verification"]
    assert check["passes_only_with"] == [*(f"extra_{n:02}.py" for n in range(10)), "and 2 more"]


async def test_a_stopped_worker_is_not_finished_with_it(tmp_path: Path) -> None:
    service, workspace = _service(tmp_path, CALC + OWN + BASE + STALL, pi_stall_test_runs=3)
    result = await run(service, workspace, **_package())
    assert result["error"]["code"] == "worker_stalled" and result["verification"]["passes_only_with"] == ["base.py"]
    assert (workspace / "calc.py").read_text() == OLD_CODE and result["isolation"]["kept"]


async def test_tests_lost_in_a_repair_are_still_counted(tmp_path: Path) -> None:
    second = _test("def test_own():\n    assert calc.answer() == 42\n") + 'Path("notes.txt").write_text("x")'
    first = _code(42) + _test("def test_own():\n    assert calc.answer() == 42\ndef test_bad():\n    assert 0\n")
    service, workspace = _service(tmp_path, _turns(first, second.replace("\n", "\n    ")), pi_session_continuation=True)
    result = await run(service, workspace, **_package())
    check = result["verification"]
    assert check["status"] == "passed" and check["tests_lost_in_repair"] == 1
    assert result["isolation"]["skipped"] == ["notes.txt"]


async def test_also_after_a_repair(tmp_path: Path) -> None:
    first = CALC + OWN + 'Path("base.py").write_text("ANSWER = 7\\n")\n'
    service, workspace = _service(tmp_path, _turns(first, BASE), pi_session_continuation=True)
    result = await run(service, workspace, **_package())
    assert result["metrics"]["repair_attempts"] == 1 and result["verification"]["passes_only_with"] == ["base.py"]
    assert (workspace / "calc.py").read_text() == OLD_CODE and result["session_handle"]
