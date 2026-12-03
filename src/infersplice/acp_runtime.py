"""Run an operator-selected local ACP executable through vendored Rutherford."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import re
import shutil
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

from rutherford.acp.descriptors import AgentDescriptor, default_registry
from rutherford.acp.permission import PermissionPolicy
from rutherford.acp.session import ACPHandshakeError, ACPSession
from rutherford.domain.enums import SafetyMode
from rutherford.domain.error_codes import ErrorCode

from .diagnostics import record_timeout
from .errors import BackendError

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


class _NoHostTools(PermissionPolicy):
    @property
    def allow_fs_read(self) -> bool:
        return False


async def _close_session(session: ACPSession) -> None:
    await session.close()
    closed = asyncio.Event()
    session.when_closed(closed.set)
    await closed.wait()


async def run_local_acp(
    agent: AgentConfig, model: ModelConfig, prompt: str, workspace: Path, write: bool, timeout: float
) -> AgentResult:
    from .cli import MAX_OUTPUT_BYTES, SAFE_PATH, AgentResult, _bwrap_command, _executable, _run_process
    from .config import resolve_model_name

    if write or agent.locality != "local" or not agent.acp_executable_sha256:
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
        wrapper = _bwrap_command(executable, workspace, runtime, False)
        filtered = {"PATH": SAFE_PATH, "LANG": "C.UTF-8", "HOME": str(home), "INFERSPLICE_DELEGATION_DEPTH": "1"}
        descriptor = AgentDescriptor(
            id="configured-acp",
            display_name="Configured ACP agent",
            command=(*wrapper, executable, *agent.acp_args),
            env_passthrough=(),
            env_overrides=tuple(filtered.items()),
            handshake_timeout_s=min(timeout, agent.initialize_timeout_seconds),
        )
        selected = resolve_model_name(model)
        session = ACPSession(
            descriptor,
            policy=_NoHostTools(SafetyMode.READ_ONLY),
            cwd=str(workspace),
            sandbox_root=str(workspace),
            model=None if selected == "default" else selected,
            max_journal_bytes=MAX_OUTPUT_BYTES,
        )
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
                except TimeoutError:
                    if initialization.expired():
                        record_timeout("acp", "initialization", agent.initialize_timeout_seconds)
                        raise BackendError("initialization_timeout") from None
                    raise
                result = await session.prompt(prompt, timeout_s=timeout)
        except TimeoutError:
            raise BackendError("timeout") from None
        except ACPHandshakeError as exc:
            handshake_error = "acp_auth_required" if exc.code == ErrorCode.AUTH_REQUIRED else "acp_handshake_failed"
            raise BackendError(handshake_error) from None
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
            if cancelled:
                raise asyncio.CancelledError
        if not result.ok:
            error_code = result.error.code if result.error is not None else None
            if error_code == ErrorCode.ACP_OUTPUT_LIMIT:
                raise BackendError("response_too_large")
            if error_code == ErrorCode.ACP_TURN_TIMEOUT:
                raise BackendError("timeout")
            raise BackendError("acp_failed")
        if result.stop_reason is not None:
            raise BackendError("acp_incomplete_turn")
        if not result.text.strip() or len(result.text.encode("utf-8")) > MAX_OUTPUT_BYTES:
            raise BackendError("acp_invalid_result")
        version = result.provenance.cli_version if result.provenance else None
        if not version or not re.fullmatch(r"[A-Za-z0-9._+-]{1,96}", version):
            version = None
        return AgentResult(result.text, version, {"backend_roundtrip_ms": result.duration_s * 1000})
