"""Run an operator-selected local ACP executable through vendored Rutherford."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import os
import stat
import re
import shutil
import tempfile
from collections.abc import Iterator
from contextlib import AsyncExitStack, contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

from rutherford.acp.descriptors import AgentDescriptor, default_registry
from rutherford.acp.permission import PermissionPolicy
from rutherford.acp.session import ACPHandshakeError, ACPSession, _neutralize_stderr
from rutherford.domain.enums import SafetyMode
from rutherford.domain.error_codes import ErrorCode

from .diagnostics import record_timeout
from .errors import BackendError
from .egress import scoped_proxy
from .worker_cleanup import current_cleanup

if TYPE_CHECKING:
    from .cli import AgentResult
    from .config import AgentConfig, ModelConfig


def discover_local_acp() -> list[dict[str, str | bool]]:
    """Inspect the restricted PATH without launching agents or consulting external registries."""
    from .cli import SAFE_PATH

    return [
        {
            "id": descriptor.id,
            "display_name": descriptor.display_name,
            "executable_found": shutil.which(
                "agy" if descriptor.id == "antigravity" else descriptor.command[0], path=SAFE_PATH
            )
            is not None,
        }
        for descriptor in default_registry().all()
        if descriptor.id != "fast_agent"  # uvx alone cannot establish that its agent is installed.
    ]


_MAX_START_FAILURE = 400
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")


def _start_failure(text: str) -> dict[str, Any] | None:
    """Why an agent did not start, in its own words: without them nobody can tell an old CPU from a lost network.

    The one exception to the rule that a worker's words stay private. It has not received the package yet.
    Credentials, mail addresses and the home directory are masked.
    """
    masked = _EMAIL.sub("[email]", _neutralize_stderr(text.encode("utf-8"))).replace(str(Path.home()), "~")
    line = " ".join(masked.split())
    if len(line) > _MAX_START_FAILURE:
        line = line[: _MAX_START_FAILURE - 1] + "…"
    return {"message": line} if line else None


class _NoHostTools(PermissionPolicy):
    @property
    def allow_fs_read(self) -> bool:
        return False

    @property
    def allow_writes(self) -> bool:
        return False

    @property
    def allow_terminal(self) -> bool:
        return False

    @property
    def allow_tool_calls(self) -> bool:
        # Permission prompts may authorize native tools only. Host callbacks stay denied.
        return self.mode is SafetyMode.WRITE


async def _close_session(session: ACPSession) -> None:
    await session.close()
    closed = asyncio.Event()
    session.when_closed(closed.set)
    await closed.wait()


def _profile_directory(value: str, workspace: Path) -> Path:
    """Accept only a dedicated private directory with no symlink or workspace overlap."""
    path = Path(value)
    try:
        canonical = path.resolve(strict=True)
        details = canonical.stat()
    except (OSError, RuntimeError):
        raise BackendError("acp_profile_unavailable") from None
    real_home = Path.home().resolve()
    if (
        canonical != path
        or not stat.S_ISDIR(details.st_mode)
        or details.st_uid != os.getuid()
        or stat.S_IMODE(details.st_mode) & 0o077
        or real_home.is_relative_to(canonical)
        or canonical.is_relative_to(workspace)
        or workspace.is_relative_to(canonical)
    ):
        raise BackendError("acp_profile_unsafe")
    return canonical


@contextmanager
def _profile_lease(profile: Path) -> Iterator[None]:
    """Keep separate server processes from mutating the same client cache concurrently."""
    import fcntl

    descriptor = os.open(profile, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise BackendError("acp_profile_busy") from None
        yield
    finally:
        os.close(descriptor)


async def run_local_acp(
    agent: AgentConfig,
    model: ModelConfig,
    prompt: str,
    workspace: Path,
    write: bool,
    timeout: float,
    *,
    resume_session_id: str | None = None,
) -> AgentResult:
    from .cli import MAX_OUTPUT_BYTES, RELAY_PORT, SAFE_PATH, AgentResult, _bwrap_command, _executable, _run_process
    from .config import resolve_model_name

    if not agent.acp_executable_sha256 or (write and not agent.acp_allow_write):
        raise BackendError("acp_isolation_required")
    if resume_session_id is not None and not agent.acp_session_continuation:
        raise BackendError("acp_continuation_disabled")
    if agent.locality == "external" and (agent.acp_profile is None or not agent.acp_egress_hosts):
        raise BackendError("acp_isolation_required")
    if model.reasoning_effort is not None:
        raise BackendError("acp_effort_unsupported")
    if len(prompt.encode("utf-8")) > 256 * 1024:
        raise BackendError("invalid_prompt")
    executable = _executable(agent)
    try:
        with Path(executable).open("rb") as stream:
            actual = hashlib.file_digest(stream, "sha256").hexdigest()
    except OSError:
        raise BackendError("acp_executable_unavailable") from None
    if not hmac.compare_digest(actual, agent.acp_executable_sha256):
        raise BackendError("acp_executable_mismatch")
    with tempfile.TemporaryDirectory(prefix="infersplice-acp-") as directory:
        runtime = Path(directory)
        home = runtime / "home"
        home.mkdir()
        wrapper = _bwrap_command(executable, workspace, runtime, write)
        launch_executable = executable
        filtered = {
            "PATH": SAFE_PATH,
            "LANG": "C.UTF-8",
            "HOME": str(home),
            "INFERSPLICE_DELEGATION_DEPTH": "1",
            "FRONTIEREASE_DELEGATION_DEPTH": "1",
        }
        profile = None
        if agent.acp_profile is not None:
            profile = _profile_directory(agent.acp_profile.home, workspace)
            home = Path.home()
            mounts = ["--tmpfs", "/run", "--bind", str(profile), str(home)]
            if agent.acp_profile.support_directory is not None:
                support = _profile_directory(agent.acp_profile.support_directory, workspace)
                if support.is_relative_to(profile) or profile.is_relative_to(support):
                    raise BackendError("acp_profile_unsafe")
                mounts += ["--ro-bind", str(support), "/run/infersplice-profile"]
            # The persistent home mount can hide an executable under the real home path.
            launch_executable = "/run/infersplice-agent"
            mounts += ["--ro-bind", executable, launch_executable]
            workspace_mount = ["--bind" if write else "--ro-bind", str(workspace), str(workspace)]
            mount_index = next(
                index for index in range(len(wrapper) - 2) if wrapper[index : index + 3] == workspace_mount
            )
            # Keep approved workspaces visible when their paths are beneath the namespace home.
            wrapper[mount_index:mount_index] = mounts
            filtered["HOME"] = str(home)
        async with AsyncExitStack() as lifetime:
            if profile is not None:
                lifetime.enter_context(_profile_lease(profile))
            launch = [launch_executable, *agent.acp_args]
            if agent.acp_egress_hosts:
                proxy = await lifetime.enter_async_context(scoped_proxy(tuple(agent.acp_egress_hosts), runtime))
                helper = runtime / "proxy_bridge.py"
                helper.write_bytes(Path(__file__).with_name("cli_bridge.py").read_bytes())
                launch = ["/usr/bin/python3", str(helper), str(proxy), str(RELAY_PORT), *launch]
                proxy_url = f"http://127.0.0.1:{RELAY_PORT}"
                filtered.update(
                    HTTP_PROXY=proxy_url,
                    HTTPS_PROXY=proxy_url,
                    http_proxy=proxy_url,
                    https_proxy=proxy_url,
                    NO_PROXY="",
                    no_proxy="",
                )
            descriptor = AgentDescriptor(
                id="configured-acp",
                display_name="Configured ACP agent",
                command=(*wrapper, *launch),
                env_passthrough=(),
                env_overrides=tuple(filtered.items()),
                handshake_timeout_s=min(timeout, agent.initialize_timeout_seconds),
            )
            selected = resolve_model_name(model)
            session = ACPSession(
                descriptor,
                policy=_NoHostTools(SafetyMode.WRITE if write else SafetyMode.READ_ONLY),
                cwd=str(workspace),
                sandbox_root=str(workspace),
                model=None if selected == "default" else selected,
                max_journal_bytes=MAX_OUTPUT_BYTES,
                resume_session_id=resume_session_id,
            )
            tracking = current_cleanup()
            if tracking is not None:
                tracking.started()
            try:
                async with asyncio.timeout(timeout):
                    code, _, _ = await _run_process(
                        wrapper + ["/bin/true"], cwd=runtime, env=filtered, timeout=min(timeout, 5)
                    )
                    if code:
                        raise BackendError("sandbox_unavailable")
                    # Rutherford bounds individual handshake RPCs. Bound the complete initialization too,
                    # including session creation and model selection, within the overall task deadline.
                    initialization = asyncio.timeout(agent.initialize_timeout_seconds)
                    try:
                        async with initialization:
                            await session.open()
                            options = agent.acp_write_options if write else agent.acp_read_options
                            if options:
                                await session.apply_config_options(options)
                    except TimeoutError:
                        if initialization.expired():
                            record_timeout("acp", "initialization", agent.initialize_timeout_seconds)
                            raise BackendError(
                                "initialization_timeout", detail=_start_failure(session.diagnostic)
                            ) from None
                        raise
                    result = await session.prompt(prompt, timeout_s=timeout)
            except TimeoutError:
                raise BackendError("timeout") from None
            except ACPHandshakeError as exc:
                handshake_error = {
                    ErrorCode.AUTH_REQUIRED: "acp_auth_required",
                    ErrorCode.RESUME_FAILED: "acp_resume_failed",
                }.get(exc.code, "acp_handshake_failed")
                # The advice on signing in names a command of the library that does not exist here.
                reason = "" if exc.code == ErrorCode.AUTH_REQUIRED else exc.message
                prefix = f"ACP handshake with {descriptor.id} failed: "
                raise BackendError(
                    handshake_error, detail=_start_failure(reason.removeprefix(prefix))
                ) from None
            finally:
                # The runtime and service lease belong to this session until all of its teardown finishes.
                cleanup = asyncio.create_task(_close_session(session))
                cancelled = False
                while not cleanup.done():
                    try:
                        await asyncio.shield(cleanup)
                    except asyncio.CancelledError:
                        cancelled = True
                cleanup.result()
                if tracking is not None:
                    tracking.finished()
                if cancelled:
                    raise asyncio.CancelledError
            if not result.ok:
                error_code = result.error.code if result.error is not None else None
                if error_code == ErrorCode.ACP_OUTPUT_LIMIT:
                    raise BackendError("response_too_large")
                if error_code == ErrorCode.ACP_TURN_TIMEOUT:
                    raise BackendError("timeout")
                message = (result.error.message if result.error is not None else "") or ""
                if error_code == ErrorCode.RATE_LIMITED or re.search(
                    r"usage limit|rate.?limit|too many requests|quota|\b429\b", message, re.IGNORECASE
                ):
                    # Subscription allowance exhausted: fail fast; never retry or fall back to paid API billing.
                    raise BackendError("acp_usage_limited")
                raise BackendError("acp_failed")
            if result.stop_reason is not None:
                raise BackendError("acp_incomplete_turn")
            if not result.text.strip() or len(result.text.encode("utf-8")) > MAX_OUTPUT_BYTES:
                raise BackendError("acp_invalid_result")
            version = result.provenance.cli_version if result.provenance else None
            if not version or not re.fullmatch(r"[A-Za-z0-9._+-]{1,96}", version):
                version = None
            metrics: Any = {"backend_roundtrip_ms": result.duration_s * 1000}
            cost = getattr(result, "cost", None)
            if cost is not None:
                for name in ("input_tokens", "output_tokens", "total_tokens", "reasoning_tokens", "cache_read_tokens"):
                    value = getattr(cost, name, None)
                    if value is not None:
                        metrics[name] = value
            return AgentResult(
                result.text,
                version,
                metrics,
                session_id=result.session_id if agent.acp_session_continuation else None,
            )
