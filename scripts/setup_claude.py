#!/usr/bin/env python3
"""Register the selected FrontierEase stdio launcher with the official Claude Code CLI."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

START = "\n<!-- frontierease-delegation-start -->"
END = "<!-- frontierease-delegation-end -->\n"


def config_directory() -> Path:
    selected = os.environ.get("CLAUDE_CONFIG_DIR")
    directory = Path(selected) if selected else Path.home() / ".claude"
    if not directory.is_absolute():
        raise ValueError("CLAUDE_CONFIG_DIR must be absolute")
    return directory


def registry_path(directory: Path) -> Path:
    return directory / ".claude.json" if os.environ.get("CLAUDE_CONFIG_DIR") else Path.home() / ".claude.json"


def read_registry(path: Path) -> dict[str, Any]:
    if path.is_symlink():
        raise ValueError("Review the symlinked Claude registry before registration")
    if not path.exists():
        return {}
    if path.stat().st_size > 4 * 1024 * 1024:
        raise ValueError("Review the existing Claude registry before registration")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("mcpServers", {}), dict):
        raise ValueError("Invalid existing Claude registry")
    return data


def instruction_text(existing: str, server: str, remove: bool) -> str:
    if START in existing or END in existing:
        if existing.count(START) != 1 or existing.count(END) != 1:
            raise ValueError("Review the existing FrontierEase instruction markers")
        before, marked = existing.split(START, 1)
        _, after = marked.split(END, 1)
        existing = before + after
    if remove:
        return existing
    block = (
        f"{START}\n"
        "## FrontierEase delegation\n\n"
        f"In FrontierEase projects, use the configured {server} MCP server for approved, coherent work packages. "
        "Use delegate_blocking for one package, or submit independent scopes once with delegate_async and "
        "collect them with one blocking wait_jobs call. Keep outputs compact and artifacts in approved workspaces. "
        "Use the configured worker reasoning level and approximately 600 seconds for execution, with a separate "
        "caller-wait deadline. Independently validate artifacts. Keep failures, rework, latency and available usage "
        "in the local record. Unknown subscription usage stays unknown. Restrict unencrypted routes to synthetic "
        "or explicitly non-sensitive inputs.\n"
        f"{END}"
    )
    return existing + block


def stage_instructions(path: Path, contents: str) -> Path:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.is_symlink():
        raise ValueError("Review the symlinked Claude instruction file before updating it")
    mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else 0o600
    descriptor, temporary = tempfile.mkstemp(prefix=".frontierease-instructions-", dir=path.parent)
    try:
        os.fchmod(descriptor, mode)
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            output.write(contents)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
    return Path(temporary)


def run_cli(claude: str, arguments: list[str], payload: dict[str, Any] | None = None) -> None:
    result = subprocess.run(
        [claude, "mcp", *arguments],
        input=json.dumps(payload) if payload is not None else None,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if result.returncode:
        raise RuntimeError("Claude MCP registration failed; inspect the selected client configuration")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--claude", default=shutil.which("claude"), help="Official Claude Code executable")
    parser.add_argument("--name", default="frontierease", help="User-scoped MCP server name")
    parser.add_argument("--command", type=Path, help="Absolute reviewed MCP executable or private launcher")
    parser.add_argument("--arg", action="append", default=[], help="MCP argument; use --arg=--config for option values")
    parser.add_argument("--tool-timeout-seconds", type=int, default=900)
    parser.add_argument("--instructions", action="store_true", help="Maintain a marked section in user CLAUDE.md")
    parser.add_argument(
        "--remove", action="store_true", help="Remove this user-scoped registration and its marked instructions"
    )
    options = parser.parse_args(argv)
    staged: Path | None = None
    try:
        if not options.claude or not Path(options.claude).is_absolute() or not os.access(options.claude, os.X_OK):
            raise ValueError("Choose an installed official Claude Code executable")
        if not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", options.name):
            raise ValueError("Invalid MCP server name")
        if not 1 <= options.tool_timeout_seconds <= 86400:
            raise ValueError("Tool timeout must be between 1 and 86400 seconds")
        directory = config_directory()
        registry = read_registry(registry_path(directory))
        servers = registry.get("mcpServers", {})
        existing = servers.get(options.name)
        if options.remove:
            desired = None
        else:
            if options.command is None or not options.command.is_absolute() or not os.access(options.command, os.X_OK):
                raise ValueError("Choose an absolute executable MCP command")
            desired = {
                "type": "stdio",
                "command": str(options.command),
                "args": options.arg,
                "timeout": options.tool_timeout_seconds * 1000,
            }
            if existing is not None and existing != desired:
                raise ValueError(
                    "An existing server has different settings; choose another name or remove it explicitly"
                )
        instructions = directory / "CLAUDE.md"
        prior = None
        if options.instructions or options.remove:
            if instructions.is_symlink():
                raise ValueError("Review the symlinked Claude instructions before updating them")
            if instructions.exists():
                if instructions.stat().st_size > 1024 * 1024:
                    raise ValueError("Review the existing Claude instructions before updating them")
                prior = instructions.read_bytes()
        if options.instructions or (options.remove and prior is not None and START.encode() in prior):
            updated = instruction_text(prior.decode("utf-8") if prior is not None else "", options.name, options.remove)
            staged = stage_instructions(instructions, updated)
        changed = existing is not None if options.remove else existing is None
        if changed:
            if options.remove:
                run_cli(options.claude, ["remove", "--scope", "user", options.name])
            else:
                run_cli(options.claude, ["add-json", "--scope", "user", options.name, "-"], desired)
        if staged is not None:
            current = instructions.read_bytes() if instructions.exists() else None
            if current != prior:
                raise RuntimeError(
                    "Claude instructions changed during setup; registration completed, retry instruction update"
                )
            os.replace(staged, instructions)
        print(
            "FrontierEase Claude registration removed" if options.remove else "FrontierEase Claude registration ready"
        )
        return 0
    except (OSError, ValueError, UnicodeError, RuntimeError, subprocess.TimeoutExpired):
        print(
            "FrontierEase setup failed. Review the selected executable, existing registration and instruction file.",
            file=sys.stderr,
        )
        return 1
    finally:
        if staged is not None:
            staged.unlink(missing_ok=True)


if __name__ == "__main__":
    raise SystemExit(main())
