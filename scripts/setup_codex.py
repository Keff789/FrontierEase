#!/usr/bin/env python3
"""Maintain the managed FrontierEase delegation block in user Codex AGENTS.md."""

from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from instructions_block import END, START, has_markers, instruction_text, stage_instructions  # noqa: E402, F401


def codex_home() -> Path:
    """Resolve and validate the target Codex home directory."""
    selected = os.environ.get("CODEX_HOME")
    directory = Path(selected) if selected else Path.home() / ".codex"
    if not directory.is_absolute():
        raise ValueError("CODEX_HOME must be absolute")
    return directory


def main(argv: list[str] | None = None) -> int:
    """Install, refresh, or remove the marked FrontierEase block in AGENTS.md."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--name", default="frontierease", help="Configured MCP server name")
    parser.add_argument("--instructions", action="store_true", help="Maintain a marked section in user AGENTS.md")
    parser.add_argument(
        "--remove", action="store_true", help="Remove the marked FrontierEase section from user AGENTS.md"
    )
    options = parser.parse_args(argv)
    staged: Path | None = None
    try:
        if options.instructions == options.remove:
            raise ValueError("Choose either --instructions or --remove")
        if not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", options.name):
            raise ValueError("Invalid MCP server name")
        instructions = codex_home() / "AGENTS.md"
        prior: bytes | None = None
        if instructions.is_symlink():
            raise ValueError("Review the symlinked Codex instructions before updating them")
        if instructions.exists():
            if instructions.stat().st_size > 1024 * 1024:
                raise ValueError("Review the existing Codex instructions before updating them")
            prior = instructions.read_bytes()
        if options.instructions or (prior is not None and has_markers(prior)):
            updated = instruction_text(prior.decode("utf-8") if prior is not None else "", options.name, options.remove)
            staged = stage_instructions(instructions, updated, label="Codex instruction file")
        if staged is not None:
            current = instructions.read_bytes() if instructions.exists() else None
            if current != prior:
                raise RuntimeError("Codex instructions changed during setup; retry instruction update")
            os.replace(staged, instructions)
        print("FrontierEase Codex instructions removed" if options.remove else "FrontierEase Codex instructions ready")
        return 0
    except (OSError, ValueError, UnicodeError, RuntimeError):
        print(
            "FrontierEase Codex setup failed. Review CODEX_HOME and the instruction file.",
            file=sys.stderr,
        )
        return 1
    finally:
        if staged is not None:
            staged.unlink(missing_ok=True)


if __name__ == "__main__":
    raise SystemExit(main())
