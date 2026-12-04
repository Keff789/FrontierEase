"""Shared FrontierEase delegation instruction block and marker management."""

from __future__ import annotations

import os
import stat
import tempfile
from pathlib import Path

START_MARKER = "<!-- frontierease-delegation-start -->"
END_MARKER = "<!-- frontierease-delegation-end -->"
START = f"\n{START_MARKER}"
END = f"{END_MARKER}\n"

_BODY_TEMPLATE = (
    "## FrontierEase delegation\n\n"
    "Before substantial implementation in authorized local projects, consider delegating via {server} MCP: "
    "act as architect, coordinator, reviewer and escalation agent, not default implementer.\n\n"
    "Delegate coherent implementation, debugging, analysis, test and doc packages with explicit "
    "scope/acceptance criteria to approved workers; prefer over native premium subagents; run independent "
    "non-overlapping packages concurrently. Choose workers by verified capabilities (list_agents) and data "
    "policy: Antigravity (complex), DeepSeek (coding/analysis), Qwen (synthetic or explicitly non-sensitive "
    "only). Never bypass data/workspace/provider policy; skip unconfigured workers.\n\n"
    "Use delegate_blocking for one package, or delegate_async then one wait_jobs call; never poll. "
    "Compact results; artifacts in approved workspaces (~600 s execution budget, separate caller-wait "
    "deadline).\n\n"
    "Verify delegated changes independently (diff, tests, validators). Use deterministic tools for trivial "
    "tasks; work directly if delegation is unavailable, unsafe, unsuitable or inefficient (not "
    "hook-enforced; editing tools stay available). No recursive delegation or uncontrolled retries; "
    "reassess/escalate after two failed corrections. Record outcomes, rework and available usage "
    "(unknown stays unknown). Optimize verified progress per premium token, not delegation count.\n"
)


def render_block(server: str = "frontierease") -> str:
    """Render the canonical marked FrontierEase delegation block."""
    return f"{START}\n{_BODY_TEMPLATE.format(server=server)}{END}"


def instruction_text(existing: str, server: str = "frontierease", remove: bool = False) -> str:
    """Insert, replace in place, or remove the marked FrontierEase instruction block."""
    before = existing
    after = ""
    if START_MARKER in existing or END_MARKER in existing:
        if existing.count(START_MARKER) != 1 or existing.count(END_MARKER) != 1:
            raise ValueError("Review the existing FrontierEase instruction markers")
        start_token = START if START in existing else START_MARKER
        end_token = END if END in existing else END_MARKER
        if existing.index(end_token) < existing.index(start_token):
            raise ValueError("Review the existing FrontierEase instruction markers")
        before, marked = existing.split(start_token, 1)
        _, after = marked.split(end_token, 1)
    if remove:
        return before + after
    return before + render_block(server) + after


def has_markers(contents: bytes) -> bool:
    """Return whether raw instruction bytes contain either FrontierEase marker."""
    return START_MARKER.encode("utf-8") in contents or END_MARKER.encode("utf-8") in contents


def stage_instructions(path: Path, contents: str, label: str = "instruction file") -> Path:
    """Atomically stage updated instruction contents next to the target file."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.is_symlink():
        raise ValueError(f"Review the symlinked {label} before updating it")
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
