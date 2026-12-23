"""Server-side acceptance check validation and isolated execution."""

from __future__ import annotations

import os
import re
import shutil
import sys
import tempfile
import time
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal

from . import cli, pytest_output
from .cli_diagnostics import CLIStreamCapture
from .config import AgentConfig, AppConfig, VerificationCommand
from .errors import BackendError

MAX_OUTPUT_TAIL_LINES = 20
_MAX_VERIFY_ARGS = 32
_MAX_VERIFY_ARG_LEN = 256
# The check before the work is a help, not a gate: it may not hold up the worker for long.
BASELINE_SECONDS = 120.0
MAX_REPORTED_FAILURES = 10
MAX_SKIP_REASONS = 5
# What pytest returns if it finds no tests, or only files that are skipped as a whole.
NO_TESTS = 5
# pytest-cov also exits with 1 when only the coverage is too low; its message starts like this.
_COVERAGE_FAILURE = re.compile(r"^(?:FAIL|ERROR:?) .*coverage", re.IGNORECASE | re.MULTILINE)
# Changes only what pytest prints: why tests were skipped, then the failures, in plain text. The options of the
# command come later and win.
_PYTEST_OUTPUT = "--color=no -rsfE"


@dataclass(frozen=True)
class VerifyRequest:
    """Validated verification request bound to one operator-configured command."""

    command_id: str
    command: VerificationCommand
    args: tuple[str, ...]
    repair_attempts: int


@dataclass(frozen=True)
class Baseline:
    """Tests of the acceptance check that failed before the worker started."""

    failed: frozenset[str] = frozenset()
    # The part of them that is not the worker's job: the check passes although they still fail.
    excused: frozenset[str] = frozenset()


def supports_session_continuation(agent: AgentConfig) -> bool:
    """Return whether the configured agent can continue a session."""
    return agent.native_continuation or (agent.backend == "acp" and agent.acp_session_continuation)


def validate_verification(raw: Any, config: AppConfig, workspace: Path) -> VerifyRequest:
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

    repair_attempts = raw.get("repair_attempts", 1)
    if isinstance(repair_attempts, bool) or repair_attempts not in (0, 1):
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


def build_repair_prompt(request: VerifyRequest, report: Mapping[str, Any]) -> str:
    """Build the fixed, deterministic repair prompt for a failed acceptance check."""
    printed = report["output_tail"]
    if report["status"] == "timed_out":
        outcome = f"was stopped after {request.command.timeout_seconds:g} seconds"
        details = "Something hangs, waits for input or takes far too long. Set a time limit if you run it yourself."
        details += f"\nOutput until then:\n{printed}" if printed else ""
    else:
        outcome, details = "failed", f"Output:\n{printed}"
    if "accept_restored" in report:
        details += "\nThese tests are given, so your changes to them were undone: " + ", ".join(report["accept_restored"])
    return (
        f"Verification '{request.command_id}' {outcome}, so your work is not accepted yet.\n"
        f"{details}\n"
        "Fix the cause. If a test you wrote is wrong or cannot pass in this environment, rewrite it so that it still "
        "checks the behaviour; do not weaken, skip or delete tests to get a pass. Reply with the short report."
    )


def _verification_env(request: VerifyRequest) -> dict[str, str]:
    """Build a minimal environment with SAFE_PATH and explicitly allowed variables only."""
    env = {
        "PATH": cli.SAFE_PATH,
        "LANG": "C.UTF-8",
        "NO_COLOR": "1",
        "FRONTIEREASE_DELEGATION_DEPTH": "1",
        "INFERSPLICE_DELEGATION_DEPTH": "1",
    }
    for name in request.command.allow_env:
        value = os.environ.get(name)
        if value is not None:
            env[name] = value
    if uses_pytest(request):
        env["PYTEST_ADDOPTS"] = f"{_PYTEST_OUTPUT} {env.get('PYTEST_ADDOPTS', '')}".rstrip()
    return env


def covers(target: str, test: str) -> bool:
    """Whether a test file, directory or test ID contains the named test."""
    target = target.removeprefix("./").rstrip("/")
    return test == target or test.startswith((target + "::", target + "/", target + "["))


def names_tests(value: str) -> bool:
    """Whether a value clearly names test files, directories or test IDs instead of describing them."""
    return "/" in value or "::" in value or value.endswith(".py")


def uses_pytest(request: VerifyRequest) -> bool:
    """Whether the check is a pytest run, whose files and failures have a known form."""
    # Of a path only the last part counts: a linter from an environment called `pytest-venv` is not pytest.
    return any("pytest" in (part if " " in part else part.rsplit("/", 1)[-1]) for part in request.command.argv)


def quick(request: VerifyRequest) -> VerifyRequest:
    """The same check with little time, for runs that only add information."""
    seconds = min(request.command.timeout_seconds, BASELINE_SECONDS)
    return replace(request, command=request.command.model_copy(update={"timeout_seconds": seconds}))


def alone(request: VerifyRequest, tests: tuple[str, ...]) -> VerifyRequest | None:
    """The command of the check for these tests only; None if it does not take them as arguments."""
    pattern = re.compile(request.command.arg_pattern)
    usable = request.command.allow_args and 0 < len(tests) <= _MAX_VERIFY_ARGS and all(
        len(name) <= _MAX_VERIFY_ARG_LEN and not name.startswith("-") and pattern.fullmatch(name) for name in tests
    )
    return replace(request, args=tests) if usable else None


def absent_files(request: VerifyRequest, workspace: Path) -> list[str]:
    """Files the check names that do not exist (yet): as long as they are missing it cannot pass."""
    named = [item.split("::", 1)[0] for item in request.args if names_tests(item)]
    return [name for name in named if not (workspace / name).exists()]


def baseline_request(request: VerifyRequest, workspace: Path, targets: tuple[str, ...]) -> VerifyRequest | None:
    """The part of the check that can already run before the work; None when it would say nothing.

    Only pytest names its failures in a known form. `targets` are the tests the package has to make pass: they may
    fail or not even exist before, so they are left out.
    """
    if not uses_pytest(request):
        return None
    absent = absent_files(request, workspace)
    args: list[str] = []
    left_out = remaining = False
    for item in request.args:
        if item.startswith("-") or not names_tests(item) and not (workspace / item).exists():
            args.append(item)
        elif item.split("::", 1)[0] in absent or any(covers(target, item) for target in targets):
            left_out = True
        else:
            args.append(item)
            remaining = True
    if left_out and not remaining:
        return None
    return replace(quick(request), args=tuple(args))


async def failing_before(request: VerifyRequest, workspace: Path) -> frozenset[str]:
    """Names of the tests that already fail; empty when none do or the output does not name them all."""
    exit_code, output, _ = await _run_command(request, workspace)
    return (pytest_output.failed_tests(output) or frozenset()) if exit_code else frozenset()


def _named_skips(output: str) -> list[str]:
    """A few reasons why tests were skipped."""
    reasons = pytest_output.skip_reasons(output)
    named = [reason[:200] for reason in reasons[:MAX_SKIP_REASONS]]
    return [*named, f"and {len(reasons) - len(named)} more"] if len(reasons) > len(named) else named


async def run_verification(request: VerifyRequest, workspace: Path, baseline: Baseline = Baseline()) -> dict[str, Any]:
    """Run the acceptance check. Failures of the baseline are reported separately and, if excused, do not fail it.

    `inconclusive` is a pytest run in which nothing went wrong, but not a single test passed: all were skipped.
    """
    started = time.perf_counter()
    exit_code, output, status = await _run_command(request, workspace)
    tests = pytest_output.tally(output) if exit_code is not None and uses_pytest(request) else {}
    good = "inconclusive" if tests and "passed" not in tests else "passed"
    ends_well = exit_code == 0 or exit_code == NO_TESTS and "skipped" in tests
    report: dict[str, Any] = {
        "status": good if ends_well else status,
        "command": request.command_id,
        "exit_code": exit_code,
        "duration_ms": round((time.perf_counter() - started) * 1000, 3),
    }
    if tests:
        report["tests"] = tests
        if reasons := _named_skips(output):
            report["skip_reasons"] = reasons
        output = pytest_output.without_skips(output)
    report["output_tail"] = tail_output(output, request.command.max_output_bytes)
    # Exit code 1 means that all tests ran and some failed; anything else may hide tests that never ran.
    failed = pytest_output.failed_tests(output) if baseline.failed and exit_code == 1 else None
    if failed:
        # By name: only the caller can tell an old failure from a test it wrote for this very package.
        for field, names in (("known_failures", failed & baseline.failed), ("new_failures", failed - baseline.failed)):
            if names:
                report[field] = [name[:200] for name in sorted(names)[:MAX_REPORTED_FAILURES]]
            if len(names) > MAX_REPORTED_FAILURES:
                report[field + "_total"] = len(names)
        if failed <= baseline.excused and not _COVERAGE_FAILURE.search(output):
            report["status"] = good
            report["output_tail"] = tail_output(output, request.command.max_output_bytes, max_lines=1)
    return report


class _Printed(CLIStreamCapture):
    """Keeps what a check prints, because the place where it got stuck shows only there."""

    def __init__(self) -> None:
        super().__init__("check", "running")
        self._parts = {"stdout": bytearray(), "stderr": bytearray()}

    def feed(self, stream: Literal["stdout", "stderr"], chunk: bytes) -> None:
        self._parts[stream] += chunk

    def text(self) -> str:
        return _joined(*(bytes(part).decode("utf-8", errors="replace") for part in self._parts.values()))


def _joined(stdout: str, stderr: str) -> str:
    return "\n".join(part for part in (stdout.rstrip("\n"), stderr.rstrip("\n")) if part)


async def _run_command(request: VerifyRequest, workspace: Path) -> tuple[int | None, str, str]:
    """Execute one validated verification command inside the workspace without a shell: exit code, output, status.

    A command that was stopped has no exit code, but the output it had until then.
    """
    command = request.command
    full_argv = [*command.argv, *request.args]
    env = _verification_env(request)
    use_bwrap = sys.platform == "linux" and shutil.which("bwrap", path=cli.SAFE_PATH) is not None
    printed = _Printed()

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
                    capture=printed,
                )
        else:
            exit_code, stdout, stderr = await cli._run_process(
                full_argv,
                cwd=workspace,
                env=env,
                timeout=command.timeout_seconds,
                capture=printed,
            )
    except BackendError as exc:
        if exc.code == "cli_output_limit":  # for example a loop that never ends and prints something every time
            return None, f"{printed.text()}\nStopped: more than {cli.MAX_OUTPUT_BYTES} bytes of output.", "failed"
        return None, printed.text(), "timed_out" if exc.code == "timeout" else "error"
    return exit_code, _joined(stdout, stderr), "passed" if exit_code == 0 else "failed"
