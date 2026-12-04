"""User-scoped Claude registration preserves existing configuration and instructions."""

import importlib.util
import json
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "setup_claude.py"
spec = importlib.util.spec_from_file_location("setup_claude", SCRIPT)
assert spec is not None and spec.loader is not None
setup = importlib.util.module_from_spec(spec)
spec.loader.exec_module(setup)


@pytest.fixture
def profile(tmp_path, monkeypatch):
    directory = tmp_path / "claude"
    directory.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(directory))
    state = {"mcpServers": {"neighbor": {"type": "stdio", "command": "/usr/bin/true"}}, "unrelated": "kept"}
    (directory / ".claude.json").write_text(json.dumps(state))
    (directory / "CLAUDE.md").write_text("Existing instructions.  \n")
    calls = []

    def official_cli(_claude, args, payload=None):
        calls.append((args, payload))
        path = directory / ".claude.json"
        current = json.loads(path.read_text())
        if args[0] == "add-json":
            assert args == ["add-json", "--scope", "user", "frontierease", "-"]
            current["mcpServers"]["frontierease"] = payload
        else:
            assert args == ["remove", "--scope", "user", "frontierease"]
            del current["mcpServers"]["frontierease"]
        path.write_text(json.dumps(current))

    monkeypatch.setattr(setup, "run_cli", official_cli)
    return directory, state, calls


def invoke(*arguments):
    return setup.main(["--claude", "/usr/bin/true", "--command", "/usr/bin/true", *arguments])


def test_register_repeat_and_remove_preserve_unrelated_state(profile):
    directory, original, calls = profile
    before = (directory / "CLAUDE.md").read_bytes()
    assert invoke("--instructions") == 0
    data = json.loads((directory / ".claude.json").read_text())
    server = data["mcpServers"].pop("frontierease")
    assert server == {"type": "stdio", "command": "/usr/bin/true", "args": [], "timeout": 900000}
    assert data == original
    assert (directory / "CLAUDE.md").read_bytes().startswith(before)
    assert invoke("--instructions") == 0
    assert len(calls) == 1
    assert (directory / "CLAUDE.md").read_text().count(setup.START) == 1
    assert invoke("--remove") == 0
    assert json.loads((directory / ".claude.json").read_text()) == original
    assert (directory / "CLAUDE.md").read_bytes() == before


def test_conflicting_registration_is_rejected_before_instruction_edit(profile):
    directory, original, calls = profile
    original["mcpServers"]["frontierease"] = {"type": "stdio", "command": "/different"}
    (directory / ".claude.json").write_text(json.dumps(original))
    before = (directory / "CLAUDE.md").read_bytes()
    assert invoke("--instructions") == 1
    assert calls == []
    assert (directory / "CLAUDE.md").read_bytes() == before
    assert json.loads((directory / ".claude.json").read_text()) == original


def test_failed_official_registration_does_not_change_instructions(profile, monkeypatch, capsys):
    directory, _, _ = profile
    before = (directory / "CLAUDE.md").read_bytes()

    def failure(*args):
        raise RuntimeError("PRIVATE_DIAGNOSTIC")

    monkeypatch.setattr(setup, "run_cli", failure)
    assert invoke("--instructions") == 1
    assert (directory / "CLAUDE.md").read_bytes() == before
    assert not list(directory.glob(".frontierease-instructions-*"))
    assert "PRIVATE_DIAGNOSTIC" not in repr(capsys.readouterr())


def test_symlinked_instruction_is_rejected_before_registration(profile):
    directory, _, calls = profile
    path = directory / "CLAUDE.md"
    path.unlink()
    target = directory / "other.md"
    target.write_text("separate")
    path.symlink_to(target)
    assert invoke("--instructions") == 1
    assert not calls and target.read_text() == "separate"


@pytest.mark.parametrize("name", ["", "../other", "private name"])
def test_invalid_registration_name_is_rejected_without_writes(profile, name):
    _, _, calls = profile
    assert invoke("--name", name) == 1
    assert not calls
