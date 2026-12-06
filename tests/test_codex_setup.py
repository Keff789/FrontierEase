"""User-scoped Codex instruction setup preserves existing AGENTS.md content."""

import importlib.util
import re
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "setup_codex.py"
spec = importlib.util.spec_from_file_location("setup_codex", SCRIPT)
assert spec is not None and spec.loader is not None
setup = importlib.util.module_from_spec(spec)
spec.loader.exec_module(setup)


@pytest.fixture
def profile(tmp_path, monkeypatch):
    directory = tmp_path / "codex"
    directory.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(directory))
    (directory / "AGENTS.md").write_text("Existing Codex instructions.  \n")
    return directory


def test_install_repeat_and_remove_preserve_unrelated_text(profile):
    path = profile / "AGENTS.md"
    before = path.read_bytes()
    assert setup.main(["--instructions"]) == 0
    first = path.read_bytes()
    assert first.startswith(before)
    assert "## FrontierEase delegation" in first.decode("utf-8")
    assert setup.main(["--instructions"]) == 0
    assert path.read_bytes() == first
    assert path.read_text().count(setup.START) == 1
    assert path.read_text().count(setup.END) == 1
    assert setup.main(["--remove"]) == 0
    assert path.read_bytes() == before


def test_refresh_from_old_block_preserves_neighbors_in_place(profile):
    path = profile / "AGENTS.md"
    path.write_text(
        "Neighbor before.\n\n"
        "<!-- frontierease-delegation-start -->\n"
        "## FrontierEase delegation\n\n"
        "Prefer DeepSeek. Codex never delegates to Codex.\n"
        "<!-- frontierease-delegation-end -->\n"
        "Neighbor after.\n"
    )
    assert setup.main(["--instructions"]) == 0
    updated = path.read_text()
    assert updated.startswith("Neighbor before.\n")
    assert updated.endswith("Neighbor after.\n")
    assert "Prefer DeepSeek" not in updated
    assert "your own client or subscription" in updated
    assert updated.count(setup.START) == 1
    assert updated.count(setup.END) == 1
    assert setup.main(["--instructions"]) == 0
    assert path.read_text() == updated
    assert setup.main(["--remove"]) == 0
    assert path.read_text() == "Neighbor before.\nNeighbor after.\n"


def test_remove_without_file_or_markers_is_noop(tmp_path, monkeypatch):
    directory = tmp_path / "empty-codex"
    monkeypatch.setenv("CODEX_HOME", str(directory))
    missing = directory / "AGENTS.md"
    assert setup.main(["--remove"]) == 0
    assert not missing.exists()
    directory.mkdir()
    missing.write_text("Plain user instructions.\n")
    before = missing.read_bytes()
    assert setup.main(["--remove"]) == 0
    assert missing.read_bytes() == before


@pytest.mark.parametrize(
    "broken",
    [
        "<!-- frontierease-delegation-start -->\nunterminated\n",
        "<!-- frontierease-delegation-end -->\nunstarted\n",
        (
            "<!-- frontierease-delegation-start -->\na\n"
            "<!-- frontierease-delegation-start -->\n<!-- frontierease-delegation-end -->\n"
        ),
        "<!-- frontierease-delegation-end -->\n<!-- frontierease-delegation-start -->\n",
    ],
)
def test_malformed_or_duplicate_markers_rejected(profile, broken):
    path = profile / "AGENTS.md"
    path.write_text(broken)
    before = path.read_bytes()
    assert setup.main(["--instructions"]) == 1
    assert setup.main(["--remove"]) == 1
    assert path.read_bytes() == before
    assert not list(profile.glob(".frontierease-instructions-*"))


def test_symlinked_instruction_is_rejected(profile):
    path = profile / "AGENTS.md"
    path.unlink()
    target = profile / "other.md"
    target.write_text("separate")
    path.symlink_to(target)
    assert setup.main(["--instructions"]) == 1
    assert setup.main(["--remove"]) == 1
    assert target.read_text() == "separate"


def test_relative_codex_home_is_rejected(monkeypatch):
    monkeypatch.setenv("CODEX_HOME", "relative/codex")
    assert setup.main(["--instructions"]) == 1


@pytest.mark.parametrize("args", [[], ["--instructions", "--remove"]])
def test_invalid_mode_flags_rejected(profile, args):
    assert setup.main(args) == 1


def test_block_length_and_sanitization():
    block = setup.instruction_text("", "frontierease", False)
    assert len(block) < 2300
    assert "## FrontierEase delegation" in block
    assert "review_task" in block
    assert "/home/" not in block
    assert "infersplice" not in block.lower()
    assert "http" not in block.lower()
    assert re.search(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", block) is None
