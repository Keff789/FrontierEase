"""Work that failed its check stays in a private copy; whoever goes on with it has to find it there."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from fakepi import needs_sandbox, pi_service, run
from frontierease import cli
from frontierease.config import AgentConfig
from frontierease.errors import BackendError
from frontierease.isolation import ISOLATION_DIR, EarlierWork, IsolationError, continue_copy, create_copy
from frontierease.service import _lost_note
from frontierease.workspace_changes import diff, snapshot

pytestmark = needs_sandbox

TEST = "def test_answer():\\n    assert open('new.py').read() == '42'\\n"
# The first turn fails its check. Every later turn replies with what it finds.
TWO_TURNS = f"""
import os
if "--session" not in sys.argv:
    Path("new.py").write_text("7")
    Path("tests/test_new.py").write_text("{TEST}")
    Path("old.py").unlink(missing_ok=True)
    reply(os.getcwd())
else:
    found = Path("new.py").read_text() if Path("new.py").exists() else None
    seen = [os.getcwd(), found, Path("old.py").exists(), Path("other.py").exists(), prompt]
    @SECOND@
    reply(json.dumps(seen))
"""
FIX = 'Path("new.py").write_text("42")'
PACKAGE: dict[str, Any] = {
    "template": "feature",
    "vars": {"spec": "SPEC.md", "tests": "tests/test_new.py"},
    "verify": {"command": "check", "repair_attempts": 0},  # here the caller goes on itself
}


def _service(tmp_path: Path, second: str = FIX, **agent: Any) -> tuple[Any, Path]:
    service, workspace = pi_service(
        tmp_path, TWO_TURNS.replace("@SECOND@", second), pi_session_continuation=True, **agent
    )
    (workspace / "SPEC.md").write_text("spec")
    (workspace / "old.py").write_text("old")
    return service, workspace


async def _go_on(service: Any, workspace: Path, first: dict[str, Any], **extra: Any) -> tuple[dict[str, Any], list[Any]]:
    jobs_result = await run(
        service, workspace, **{**PACKAGE, "session_handle": first["session_handle"], **extra}, verbose=True
    )
    return jobs_result, json.loads(jobs_result["response"]["result"])


async def test_a_session_finds_its_files_where_it_left_them(tmp_path: Path) -> None:
    service, workspace = _service(tmp_path)
    first = await run(service, workspace, **PACKAGE)
    kept = workspace / first["isolation"]["kept"]
    assert first["verification"]["status"] == "failed" and not (workspace / "new.py").exists()
    (workspace / "other.py").write_text("written by the caller in the meantime")

    second, (folder, found, old_there, other_there, prompt) = await _go_on(service, workspace, first)
    assert second["verification"]["status"] == "passed" and (workspace / "new.py").read_text() == "42"
    assert folder == str(kept) == first["summary"]
    assert found == "7" and not old_there and other_there and "previous turn" not in prompt
    # The work of both turns arrives, and nothing is left behind.
    assert {item["path"] for item in second["changed_files"]} == {"new.py", "tests/test_new.py", "old.py"}
    assert not (workspace / ISOLATION_DIR).exists()


async def test_a_file_someone_else_changed_keeps_their_version(tmp_path: Path) -> None:
    service, workspace = _service(tmp_path)
    first = await run(service, workspace, **PACKAGE)
    (workspace / "new.py").write_text("8")
    second, (_, found, _, _, prompt) = await _go_on(service, workspace, first)
    assert found == "8" and "is gone: new.py. Read them before you edit." in prompt
    assert second["verification"]["status"] == "passed" and (workspace / "new.py").read_text() == "42"


async def test_a_file_the_caller_took_over_is_no_loss(tmp_path: Path) -> None:
    service, workspace = _service(tmp_path)
    first = await run(service, workspace, **PACKAGE)
    (workspace / "new.py").write_text("7")
    _, (_, found, _, _, prompt) = await _go_on(service, workspace, first)
    assert found == "7" and "previous turn" not in prompt


async def test_a_second_failure_keeps_everything_in_the_same_place(tmp_path: Path) -> None:
    service, workspace = _service(tmp_path, second='Path("more.py").write_text("x")')
    first = await run(service, workspace, **PACKAGE)
    second, _ = await _go_on(service, workspace, first)
    assert second["verification"]["status"] == "failed" and second["isolation"] == first["isolation"]
    copies = [item for item in (workspace / ISOLATION_DIR).iterdir() if item.is_dir()]
    assert copies == [workspace / first["isolation"]["kept"]]
    assert {item.name for item in copies[0].iterdir()} >= {"new.py", "more.py"}
    third, (_, found, *_) = await _go_on(service, workspace, second)
    assert found == "7" and third["isolation"] == first["isolation"]


async def test_a_removed_copy_is_named_as_a_loss(tmp_path: Path) -> None:
    service, workspace = _service(tmp_path)
    first = await run(service, workspace, **PACKAGE)
    shutil.rmtree(workspace / ISOLATION_DIR)
    _, (folder, found, old_there, _, prompt) = await _go_on(service, workspace, first)
    assert found is None and old_there and folder == first["summary"]
    assert "is gone: new.py, old.py, tests/test_new.py." in prompt


async def test_a_delivered_package_goes_on_in_the_same_place(tmp_path: Path) -> None:
    service, workspace = _service(tmp_path)
    first = await run(service, workspace, **{**PACKAGE, "verify": None})
    assert first["isolation"]["applied"] == 2 and not (workspace / ISOLATION_DIR).exists()
    second, (folder, found, *_, prompt) = await _go_on(service, workspace, first)
    assert folder == first["summary"] and found == "7" and "previous turn" not in prompt
    assert second["isolation"] == {"applied": 1}


async def test_the_callers_tests_are_judged_without_the_earlier_work(tmp_path: Path) -> None:
    """They pass at once in the second turn, but only because of the first: that is no sign of weak tests."""
    fixed_test = 'Path("tests/test_new.py").write_text("def test_answer():\\n    assert Path(\'new.py\').exists()\\n")'
    service, workspace = _service(tmp_path, second=fixed_test.replace("Path('new.py').exists()", "open('new.py')"))
    (workspace / "tests/test_given.py").write_text("def test_there():\n    assert open('new.py').read()\n")
    package = {"vars": {**PACKAGE["vars"], "accept": "tests/test_given.py"}}
    first = await run(service, workspace, **{**PACKAGE, **package})
    assert first["verification"]["status"] == "failed" and first["verification"]["accept"] == "passed"
    second, _ = await _go_on(service, workspace, first, **package)
    assert second["verification"]["status"] == "passed" and "pass_without_changes" not in second["verification"]


@pytest.mark.parametrize("since", [False, True])
async def test_failures_from_before_the_first_turn_stay_excused(tmp_path: Path, since: bool) -> None:
    """Only those: what fails since then may be the fault of the session."""
    service, workspace = _service(tmp_path)
    others = workspace / "tests/test_old.py"
    others.write_text("def test_broken():\n    assert 0\n")
    verify = {**PACKAGE["verify"], "args": ["tests/test_new.py", "tests/test_old.py"]}
    first = await run(service, workspace, **{**PACKAGE, "verify": verify})
    assert first["verification"]["status"] == "failed" and not (workspace / "new.py").exists()
    if since:
        others.write_text(others.read_text() + "def test_since():\n    assert 0\n")
    second, seen = await _go_on(service, workspace, first, verify=verify)
    check = second["verification"]
    assert check["known_failures"] == ["tests/test_old.py::test_broken"]
    assert "acceptance check does not count them: tests/test_old.py::test_broken." in seen[-1]
    if since:
        assert check["status"] == "failed" and check["new_failures"] == ["tests/test_old.py::test_since"]
    else:
        assert check["status"] == "passed" and (workspace / "new.py").read_text() == "42"


async def test_old_failures_are_named_even_if_nothing_is_excused(tmp_path: Path) -> None:
    """The calls do not say which tests they have to make pass, so the caller has to know why the check fails."""
    service, workspace = _service(tmp_path)
    (workspace / "tests/test_old.py").write_text("def test_broken():\n    assert 0\n")
    package = {"prompt": "do it", "verify": {**PACKAGE["verify"], "args": ["tests"]}}
    first = await run(service, workspace, **package)
    check = (await run(service, workspace, **package, session_handle=first["session_handle"]))["verification"]
    assert check["status"] == "failed" and check["known_failures"] == ["tests/test_old.py::test_broken"]
    assert "new_failures" not in check


async def test_unfinished_work_stays_private_without_being_asked_again(tmp_path: Path) -> None:
    """The second call does not repeat `isolate`; working in the shared workspace would lose the files."""
    service, workspace = _service(tmp_path, pi_shell=False)
    first = await run(service, workspace, **PACKAGE, isolate=True)
    second, (folder, found, *_) = await _go_on(service, workspace, first)
    assert found == "7" and folder == first["summary"]
    assert second["isolation"] == {"applied": 2, "deletions_not_applied": ["old.py"]}
    third, (folder, *_) = await _go_on(service, workspace, second)
    assert folder == str(workspace) and "isolation" not in third  # nothing is unfinished any more


@pytest.mark.parametrize("failure", [None, "task_timeout"])
async def test_the_next_worker_takes_over_the_files(tmp_path: Path, monkeypatch: Any, failure: str | None) -> None:
    """It is told that a worker tried before it and how the check failed, so it must see what that refers to."""
    body = """
    import os
    seen = [os.getcwd(), Path("new.py").read_text(), "Files may already be partly written" in prompt]
    Path("new.py").write_text("42")
    reply(json.dumps(seen))
    """
    service, workspace = pi_service(tmp_path, body)
    (workspace / "SPEC.md").write_text("spec")
    first_agent = service.config.agents["coder"].model_copy()
    service.config.agents["first"] = first_agent
    folders: list[Path] = []
    real = cli.run_agent

    async def runner(agent: AgentConfig, prompt: str, work_dir: Path, *args: Any, **options: Any) -> Any:
        if agent is not first_agent:
            return await real(agent, prompt, work_dir, *args, **options)
        folders.append(work_dir)
        (work_dir / "new.py").write_text("7")
        (work_dir / "tests/test_new.py").write_text(TEST.replace("\\n", "\n"))
        if failure is not None:
            raise BackendError(failure)
        return cli.AgentResult("done", "1.0.0", {})

    monkeypatch.setattr(cli, "run_agent", runner)
    result = await run(service, workspace, **PACKAGE, agent="first", fallback_agent="coder", verbose=True)
    assert result["routed_agent"] == "coder" and result["verification"]["status"] == "passed"
    assert json.loads(result["response"]["result"]) == [str(folders[0]), "7", True]
    assert (workspace / "new.py").read_text() == "42" and not (workspace / ISOLATION_DIR).exists()


async def test_every_worker_adds_to_what_is_there(tmp_path: Path, monkeypatch: Any) -> None:
    service, workspace = pi_service(tmp_path, 'reply(" ".join(sorted(item.name for item in Path().glob("*.py"))))')
    (workspace / "SPEC.md").write_text("spec")
    agents = service.config.agents
    for name, routing in (("first", "standard"), ("second", "strong"), ("coder", "reserve")):
        agents[name] = agents["coder"].model_copy(update={"routing": routing})
    order = {id(agents["first"]): "first", id(agents["second"]): "second"}
    real = cli.run_agent

    async def runner(agent: AgentConfig, prompt: str, work_dir: Path, *args: Any, **options: Any) -> Any:
        name = order.get(id(agent))
        if name is None:
            return await real(agent, prompt, work_dir, *args, **options)
        (work_dir / f"{name}.py").write_text("")
        raise BackendError("task_timeout")

    monkeypatch.setattr(cli, "run_agent", runner)
    result = await run(service, workspace, **{**PACKAGE, "verify": None, "agent": "auto"})
    assert [item["agent"] for item in result["fallback_chain"]] == ["first", "second"]
    assert result["routed_agent"] == "coder" and result["summary"] == "first.py second.py"


async def test_the_check_runs_again_only_if_the_worker_changed_something(tmp_path: Path, monkeypatch: Any) -> None:
    service, workspace = _service(tmp_path)
    agents = service.config.agents
    for name, routing in (("first", "standard"), ("second", "strong")):
        agents[name] = agents["coder"].model_copy(update={"routing": routing})

    async def runner(agent: AgentConfig, _prompt: str, work_dir: Path, *_: Any, **__: Any) -> Any:
        if agent is agents["first"]:
            (work_dir / "new.py").write_text("7")
            (work_dir / "tests/test_new.py").write_text(TEST.replace("\\n", "\n"))
            raise BackendError("task_timeout")
        raise BackendError("acp_handshake_failed")

    monkeypatch.setattr(cli, "run_agent", runner)
    result = await run(service, workspace, **{**PACKAGE, "agent": "auto"})
    assert result["error"]["code"] == "acp_handshake_failed" and result["verification"] == "not_performed"
    assert result["fallback_chain"][0]["verification"] == "failed"
    kept = workspace / result["isolation"]["kept"]
    assert (kept / "new.py").read_text() == "7"  # still there for whoever comes next


async def test_packages_do_not_inherit_from_each_other(tmp_path: Path) -> None:
    service, workspace = _service(tmp_path, second="pass")
    await run(service, workspace, **PACKAGE)
    folders = {(await run(service, workspace, **PACKAGE))["summary"] for _ in range(2)}
    assert len(folders) == 2


def _earlier(workspace: Path) -> EarlierWork:
    """A copy in which a worker changed a file, added one and removed one."""
    before = snapshot(workspace)
    copy = create_copy(workspace, "one")
    (copy.path / "a.py").write_text("worker")
    (copy.path / "sub").mkdir()
    (copy.path / "sub/new.py").write_text("worker")
    (copy.path / "gone.py").unlink()
    changes = diff(before, snapshot(copy.path)).files
    assert before.files is not None and changes is not None
    base = {item.path: before.files[item.path].sha256 for item in changes if item.path in before.files}
    return EarlierWork(copy, changes, base)


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    for name in ("a.py", "gone.py", "same.py"):
        (tmp_path / name).write_text("caller")
    return tmp_path


def test_a_deletion_by_someone_else_counts_as_a_change(workspace: Path) -> None:
    earlier = _earlier(workspace)
    (workspace / "a.py").unlink()
    (workspace / "gone.py").write_text("still needed")
    copy, lost = continue_copy(workspace, "two", earlier)
    assert lost == ("a.py", "gone.py") and copy.path == earlier.copy.path
    assert not (copy.path / "a.py").exists() and (copy.path / "gone.py").read_text() == "still needed"
    assert (copy.path / "sub/new.py").read_text() == "worker"


def test_both_removed_the_same_file(workspace: Path) -> None:
    earlier = _earlier(workspace)
    (workspace / "gone.py").unlink()
    assert continue_copy(workspace, "two", earlier)[1] == ()


def test_a_copy_that_cannot_be_replaced_goes_on_elsewhere(workspace: Path, monkeypatch: Any) -> None:
    earlier = _earlier(workspace)

    def refuse(*_: Any, **__: Any) -> None:
        raise PermissionError

    monkeypatch.setattr("frontierease.isolation.shutil.rmtree", refuse)
    copy, lost = continue_copy(workspace, "two", earlier)
    assert copy.path.name == "two" and lost == () and (copy.path / "a.py").read_text() == "worker"


def test_the_earlier_copy_survives_if_there_is_no_room_for_a_new_one(workspace: Path, monkeypatch: Any) -> None:
    earlier = _earlier(workspace)

    def refuse(*_: Any, **__: Any) -> None:
        raise IsolationError("isolation_too_large")

    monkeypatch.setattr("frontierease.isolation.create_copy", refuse)
    with pytest.raises(IsolationError):
        continue_copy(workspace, "two", earlier)
    assert (earlier.copy.path / "a.py").read_text() == "worker"


def test_a_long_list_of_lost_files_is_shortened() -> None:
    note = _lost_note(tuple(f"f{number:02}" for number in range(12)))
    assert "f09 and 2 more. Read them" in note and "f10" not in note and _lost_note(()) == ""
