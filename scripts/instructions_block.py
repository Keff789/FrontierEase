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
    "In authorized local projects act as architect, coordinator, reviewer and escalation agent, not default "
    "implementer: delegate via {server} MCP BEFORE writing code yourself whenever work adds or changes more "
    "than ~100 lines, spans several files or modules, or includes tests/docs. Implement directly only single "
    "small edits, trivial or urgent fixes, or when delegation is unavailable, unsafe or demonstrably "
    'inefficient; "small enough to do myself" is not a reason for multi-file work.\n\n'
    "Delegate coherent implementation, debugging, analysis, test and doc packages with explicit "
    "scope/acceptance criteria to approved workers; prefer over native premium subagents; size packages to worker capability (a coherent module or feature, up to ~10k "
    "output tokens) and split larger work into non-overlapping jobs; run concurrently only "
    "across different workers/endpoints. Choose workers by verified capabilities (list_agents) and data "
    "policy: prefer self-hosted DeepSeek (coding/analysis) and Qwen (synthetic or explicitly non-sensitive "
    "only); Antigravity or Codex for complex implementation, debugging, review (Codex shares the ChatGPT "
    "allowance of a Codex caller; Codex never delegates to Codex). Set allow_external=true only for non-confidential workspaces; never bypass data/workspace/provider policy.\n\n"
    "Use delegate_blocking for one package, or delegate_async then one wait_jobs call; never poll. "
    "Compact results; artifacts in approved workspaces.\n\n"
    "Verify delegated changes independently in few turns (diff, tests, validators); do not redo the work. Use deterministic tools for trivial "
    "tasks. No recursive delegation or uncontrolled retries; "
    "reassess/escalate after two failed corrections. Record outcomes, rework and available usage "
    "(unknown stays unknown). Optimize verified progress per premium token, not delegation count. "
    "After independently reviewing substantial delegated work, call review_task once with initial quality, "
    "whether and who made corrections, and independent test result. Never treat a missing review as success.\n"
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
