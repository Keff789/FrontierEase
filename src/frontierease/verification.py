"""Server-side acceptance check validation and isolated execution."""

from __future__ import annotations

import os
import re
import shutil
import sys
import tempfile
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import cli
from .config import AgentConfig, AppConfig, VerificationCommand
from .errors import BackendError

MAX_OUTPUT_TAIL_LINES = 20
_MAX_VERIFY_ARGS = 32
_MAX_VERIFY_ARG_LEN = 256


@dataclass(frozen=True)
class VerifyRequest:
    """Validated verification request bound to one operator-configured command."""

    command_id: str
    command: VerificationCommand
    args: tuple[str, ...]
    repair_attempts: int


def supports_session_continuation(agent: AgentConfig) -> bool:
    """Return whether the configured agent can continue a session for repair."""
    return (agent.backend == "opencode" and agent.opencode_session_continuation) or (
        agent.backend == "acp" and agent.acp_session_continuation
    )


def validate_verification(
    raw: Any,
    config: AppConfig,
    workspace: Path,
    agent: AgentConfig,
) -> VerifyRequest:
    """Validate caller-supplied verify arguments before starting any worker."""
    if not isinstance(raw, Mapping):
        raise BackendError("invalid_verification")
    if set(raw) - {"command", "args", "repair_attempts"}:
        raise BackendError("invalid_verification")

    command_id = raw.get("command")
    if not isinstance(command_id, str) or not command_id:
        raise BackendError("invalid_verification")
    command = config.verification_commands.get(command_id)
    if command is None:
        raise BackendError("invalid_verification")

    if command.workspaces is not None:
        resolved_workspace = workspace.resolve()
        if not any(
            root.resolve() != Path("/") and resolved_workspace.is_relative_to(root.resolve())
            for root in command.workspaces
        ):
            raise BackendError("invalid_verification")

    raw_args = raw.get("args", [])
    if raw_args is None:
        raw_args = []
    if not isinstance(raw_args, list) or len(raw_args) > _MAX_VERIFY_ARGS:
        raise BackendError("invalid_verification")
    if raw_args and not command.allow_args:
        raise BackendError("invalid_verification")

    pattern = re.compile(command.arg_pattern)
    allowed_flags = set(command.allowed_flags)
    validated_args: list[str] = []
    for item in raw_args:
        if (
            not isinstance(item, str)
            or not 1 <= len(item) <= _MAX_VERIFY_ARG_LEN
            or any(ord(char) < 32 or ord(char) == 127 for char in item)
        ):
            raise BackendError("invalid_verification")
        if item.startswith("-"):
            if item not in allowed_flags:
                raise BackendError("invalid_verification")
        elif not pattern.fullmatch(item):
            raise BackendError("invalid_verification")
        validated_args.append(item)

    repair_attempts = raw.get("repair_attempts", 0)
    if isinstance(repair_attempts, bool) or repair_attempts not in (0, 1):
        raise BackendError("invalid_verification")
    if repair_attempts == 1 and not supports_session_continuation(agent):
        raise BackendError("invalid_verification")

    return VerifyRequest(
        command_id=command_id,
        command=command,
        args=tuple(validated_args),
        repair_attempts=repair_attempts,
    )


def tail_output(text: str, max_bytes: int, max_lines: int = MAX_OUTPUT_TAIL_LINES) -> str:
    """Return at most the last max_lines lines and at most max_bytes UTF-8 bytes."""
    if not text or max_bytes <= 0 or max_lines <= 0:
        return ""
    lines = text.splitlines()[-max_lines:]
    tail = "\n".join(lines)
    encoded = tail.encode("utf-8")
    if len(encoded) <= max_bytes:
        return tail
    return encoded[-max_bytes:].decode("utf-8", errors="ignore")


def build_repair_prompt(command_id: str, output_tail: str) -> str:
    """Build the fixed, deterministic repair prompt for a failed acceptance check."""
    return (
        f"Verification '{command_id}' failed.\n"
        f"Output:\n{output_tail}\n"
        "Fix the cause without modifying the verification check. Reply with the short report."
    )


def _verification_env(command: VerificationCommand) -> dict[str, str]:
    """Build a minimal environment with SAFE_PATH and explicitly allowed variables only."""
    env = {
        "PATH": cli.SAFE_PATH,
        "LANG": "C.UTF-8",
        "NO_COLOR": "1",
        "FRONTIEREASE_DELEGATION_DEPTH": "1",
        "INFERSPLICE_DELEGATION_DEPTH": "1",
    }
    for name in command.allow_env:
        value = os.environ.get(name)
        if value is not None:
            env[name] = value
    return env


async def run_verification(request: VerifyRequest, workspace: Path) -> dict[str, Any]:
    """Execute one validated verification command inside the workspace without a shell."""
    command = request.command
    full_argv = [*command.argv, *request.args]
    env = _verification_env(command)
    started = time.perf_counter()
    use_bwrap = sys.platform == "linux" and shutil.which("bwrap", path=cli.SAFE_PATH) is not None

    try:
        if use_bwrap:
            with tempfile.TemporaryDirectory(prefix="frontierease-verify-") as runtime_dir:
                bwrap_argv = cli._bwrap_command(
                    full_argv[0], workspace, Path(runtime_dir), write=True, read_only=tuple(command.read_only_paths)
                )
                exit_code, stdout, stderr = await cli._run_process(
                    bwrap_argv + full_argv,
                    cwd=workspace,
                    env=env,
                    timeout=command.timeout_seconds,
                )
        else:
            exit_code, stdout, stderr = await cli._run_process(
                full_argv,
                cwd=workspace,
                env=env,
                timeout=command.timeout_seconds,
            )
    except BackendError as exc:
        duration_ms = round((time.perf_counter() - started) * 1000, 3)
        status = "timed_out" if exc.code == "timeout" else "error"
        return {
            "status": status,
            "command": request.command_id,
            "exit_code": None,
            "duration_ms": duration_ms,
            "output_tail": "",
        }

    duration_ms = round((time.perf_counter() - started) * 1000, 3)
    combined = "\n".join(part for part in (stdout.rstrip("\n"), stderr.rstrip("\n")) if part)
    return {
        "status": "passed" if exit_code == 0 else "failed",
        "command": request.command_id,
        "exit_code": exit_code,
        "duration_ms": duration_ms,
        "output_tail": tail_output(combined, command.max_output_bytes),
    }
