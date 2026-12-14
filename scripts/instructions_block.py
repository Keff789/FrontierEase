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
    "In authorized local projects delegate via {server} MCP only when it saves premium work: a coherent "
    "package you would otherwise build over many turns (300+ changed lines, several files with tests, "
    "or a long analysis). Do small and medium changes yourself. Every coordination turn (discovery, prompt, "
    "waiting, review) re-reads your whole context, so a delegation you then re-check line by line costs more "
    "than doing the work.\n\n"
    "Delegate packages with scope and an acceptance check (command or checklist) to approved workers; "
    "size them to worker capability (one module or feature, up to ~10k output tokens). Choose workers using the hints and observed values "
    "in the delegate tool description and follow data policy; prefer self-hosted workers whose hint fits and "
    "give them narrowly scoped packages (named files, one module). Use list_agents only if you need more detail. "
    "Never delegate to an agent that uses your own client or subscription. "
    "Set allow_external=true only for non-confidential workspaces (agents marked operator-approved need none) and "
    "honor data and provider policy.\n\n"
    "Plan before writing code: split large work into independent modules; hand each module (code plus "
    "tests) to self-hosted workers via delegate_async with agent auto (queues to free workers; mark hard "
    "ones). Never write modules or docs yourself; write shared interfaces once to a spec file. Do not write "
    "package prompts: pass a template with vars (files, spec section; notes only for what the spec lacks); "
    "it sets write, paths and check args. Delegate base modules first, then dependents as small "
    "parallel packages. Keep integration and final checks; one wait_jobs call per wave. Never poll.\n\n"
    "Verify with the deterministic acceptance check (tests, validator, type check) and the diff; read files only "
    "where a check fails and never redo the worker's work. On a failed check send the failure once to the same "
    "worker (session_handle) before correcting it yourself; escalate after two failed corrections. No recursive "
    "delegation or uncontrolled retries. After substantial delegated work call review_task once (initial "
    "quality, who corrected, test result); a missing review is not success. Unknown usage stays unknown.\n"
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
