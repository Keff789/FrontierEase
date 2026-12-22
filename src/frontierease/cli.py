"""Constrained execution of explicitly configured, trusted CLI installations.

Native event extraction and supervision are kept local to this adapter.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
import shutil
import signal
import stat
import sys
import tempfile
import time
from dataclasses import dataclass, replace
from importlib import resources
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast
from urllib.parse import urlsplit

from .cli_diagnostics import CLIStreamCapture, observe_cli, tool_error_category
from .cli_text import final_text
from .errors import BackendError, CLIFailureSource
from .pi_backend import PI_CLI, PI_SESSION_ID, SUPPORTED_PI_VERSION, PiStreamFilter, parse_pi_output, pi_arguments, pi_models_config
from .relay import endpoint_relay as _endpoint_relay
from .telemetry import TaskMetrics, TaskMetricsValues
from .worker_cleanup import current_cleanup

if TYPE_CHECKING:
    from .config import AgentConfig, ModelConfig, ResolvedEndpoint

MAX_OUTPUT_BYTES = 2 * 1024 * 1024
MAX_PROMPT_BYTES = 256 * 1024
MAX_RAW_STREAM_BYTES = 256 * 1024 * 1024
SAFE_PATH = "/usr/local/bin:/usr/bin:/bin"
SUPPORTED_CODEX_VERSION = "0.172.0"
SUPPORTED_OPENCODE_VERSION = "1.2.21"
RELAY_PORT = 18761
OPENCODE_SESSION_ID = re.compile(r"ses_[A-Za-z0-9]{26}")


@dataclass(frozen=True)
class AgentResult:
    text: str
    agent_version: str | None
    metrics: TaskMetricsValues
    session_id: str | None = None


def validate_workspace(workspace: str, roots: tuple[Path, ...]) -> Path:
    """Resolve an existing directory and reject symlink escapes from roots."""
    try:
        candidate = Path(workspace)
        if not candidate.is_absolute() or "\0" in workspace:
            raise BackendError("workspace_denied")
        resolved = candidate.resolve(strict=True)
        if not resolved.is_dir() or (resolved / ".git").is_symlink():
            raise BackendError("workspace_denied")
        approved = [root.resolve(strict=True) for root in roots]
        if not any(root != Path("/") and resolved.is_relative_to(root) for root in approved):
            raise BackendError("workspace_denied")
        return resolved
    except (OSError, RuntimeError, ValueError):
        raise BackendError("workspace_denied") from None


def _environment() -> dict[str, str]:
    """Forward runtime essentials and official auth location, never all env."""
    env = {
        "PATH": SAFE_PATH,
        "LANG": "C.UTF-8",
        "NO_COLOR": "1",
        "INFERSPLICE_DELEGATION_DEPTH": "1",
        "FRONTIEREASE_DELEGATION_DEPTH": "1",
    }
    # These are locations, not credentials. The official CLI reads its own
    # existing authentication. FrontierEase never opens or copies auth files.
    for key in ("HOME", "CODEX_HOME"):
        value = os.environ.get(key)
        if value and Path(value).is_absolute():
            env[key] = value
    return env


async def _kill_group(process: asyncio.subprocess.Process) -> None:
    """Terminate descendants even if the group leader has already exited."""
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        await asyncio.wait_for(process.wait(), 0.3)
    except asyncio.TimeoutError:
        pass
    # A descendant may ignore SIGTERM after its parent exits successfully.
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    # Bounded by the owning task; pipe readers remain active until EOF.
    await asyncio.wait_for(process.wait(), 1)


async def _discard(stream: asyncio.StreamReader) -> None:
    while await stream.read(65536):
        pass


async def _run_process(
    argv: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    timeout: float,
    stdin: str = "",
    capture: CLIStreamCapture | None = None,
    stdout_filter: PiStreamFilter | None = None,
    stall_seconds: float | None = None,
) -> tuple[int, str, str]:
    """Run argv directly with bounded pipes, a deadline, and group cleanup."""
    if os.name != "posix" or not math.isfinite(timeout) or timeout <= 0:
        raise BackendError("backend_unavailable")
    tracking = current_cleanup()
    if tracking is not None:
        tracking.started()
    try:
        process = await asyncio.create_subprocess_exec(
            *argv,
            cwd=cwd,
            env=env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
            limit=65536,
        )
    except (OSError, ValueError):
        if tracking is not None:
            tracking.finished()
        raise BackendError("backend_unavailable") from None

    stdin_stream, stdout_stream, stderr_stream = process.stdin, process.stdout, process.stderr
    # All three streams were explicitly requested as pipes above.
    assert stdin_stream is not None and stdout_stream is not None and stderr_stream is not None
    total = 0

    async def read(stream: asyncio.StreamReader, name: Literal["stdout", "stderr"]) -> str:
        nonlocal total
        chunks: list[bytes] = []
        reduce = stdout_filter if name == "stdout" else None
        raw = 0
        while True:
            if name == "stdout" and stall_seconds is not None:
                # Silent stdout beyond the operator's stall budget stops the worker early for the fallback chain.
                try:
                    chunk = await asyncio.wait_for(stream.read(16384), stall_seconds)
                except asyncio.TimeoutError:
                    raise BackendError(
                        "worker_stalled", detail={"reason": "no_output", "seconds": int(stall_seconds)}
                    ) from None
            else:
                chunk = await stream.read(16384)
            if not chunk:
                break
            if reduce is not None:
                # A verbose native stream is reduced before it counts; the raw stream keeps its own generous bound.
                raw += len(chunk)
                if raw > MAX_RAW_STREAM_BYTES:
                    raise BackendError("cli_output_limit")
                chunk = reduce(chunk)
                if reduce.stalled is not None:
                    raise BackendError("worker_stalled", detail=dict(reduce.stalled))
            total += len(chunk)
            if capture is not None:
                capture.feed(name, chunk)
            if total > MAX_OUTPUT_BYTES:
                raise BackendError("cli_output_limit")
            chunks.append(chunk)
        if reduce is not None:
            chunks.append(reduce.flush())
        if capture is not None:
            capture.eof(name)
        return b"".join(chunks).decode("utf-8", errors="replace")

    async def write() -> None:
        try:
            stdin_stream.write(stdin.encode("utf-8"))
            await stdin_stream.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            stdin_stream.close()

    process_task = asyncio.create_task(process.wait())
    stdout_task = asyncio.create_task(read(stdout_stream, "stdout"))
    stderr_task = asyncio.create_task(read(stderr_stream, "stderr"))
    write_task = asyncio.create_task(write())
    tasks: list[asyncio.Task[int] | asyncio.Task[str] | asyncio.Task[None]] = [
        process_task,
        stdout_task,
        stderr_task,
        write_task,
    ]

    async def cleanup() -> None:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        # Once the output budget is exceeded, drain and discard remaining pipe
        # bytes during termination. A paused reader can prevent wait() cleanup.
        drains = [asyncio.create_task(_discard(stream)) for stream in (stdout_stream, stderr_stream)]
        try:
            if capture is not None:
                capture.cleanup_requested = True
            await _kill_group(process)
            await asyncio.wait_for(asyncio.gather(*drains), 1)
        except asyncio.TimeoutError:
            raise BackendError("cli_cleanup_timeout") from None
        finally:
            if capture is not None:
                capture.return_code = process.returncode
            for task in drains:
                task.cancel()
            await asyncio.gather(*drains, return_exceptions=True)

    try:
        await asyncio.wait_for(asyncio.gather(*tasks), timeout)
        return process_task.result(), stdout_task.result(), stderr_task.result()
    except asyncio.TimeoutError:
        raise BackendError("timeout") from None
    finally:
        cleanup_task = asyncio.create_task(cleanup())
        cancelled = False
        while not cleanup_task.done():
            try:
                await asyncio.shield(cleanup_task)
            except asyncio.CancelledError:
                cancelled = True
        cleanup_task.result()
        if tracking is not None and process.returncode is not None:
            tracking.finished()
        if cancelled:
            raise asyncio.CancelledError


def _executable(agent: AgentConfig) -> str:
    executable = agent.executable or shutil.which(agent.backend, path=SAFE_PATH)
    if not executable or not Path(executable).is_absolute():
        raise BackendError("backend_unavailable")
    try:
        path = Path(executable).resolve(strict=True)
    except (OSError, RuntimeError):
        raise BackendError("backend_unavailable") from None
    if not path.is_file() or not os.access(path, os.X_OK):
        raise BackendError("backend_unavailable")
    return str(path)


def _reject_codex_config(workspace: Path) -> None:
    """Do not merge project or system integrations into the child process."""
    user_config = Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex"))) / "config.toml"
    candidates = [Path("/etc/codex") / name for name in ("config.toml", "managed_config.toml", "requirements.toml")]
    candidates.append(workspace / "config.toml")
    candidates.extend(parent / ".codex/config.toml" for parent in (workspace, *workspace.parents))
    for candidate in candidates:
        if candidate == user_config:
            continue  # --ignore-user-config explicitly omits this source.
        if candidate.exists() or candidate.is_symlink():
            raise BackendError("unsafe_cli_config")


def _codex_permissions(workspace: Path, write: bool, profile: str = "infersplice") -> list[str]:
    filesystem = (
        '{":minimal"="read",' + json.dumps(str(workspace)) + "=" + json.dumps("write" if write else "read") + "}"
    )
    values = [
        "default_permissions=" + json.dumps(profile),
        f"permissions.{profile}.filesystem=" + filesystem,
        f"permissions.{profile}.network.enabled=false",
        'approval_policy="never"',
        'shell_environment_policy.inherit="none"',
        "shell_environment_policy.experimental_use_profile=false",
        'shell_environment_policy.set={PATH="'
        + SAFE_PATH
        + '",INFERSPLICE_DELEGATION_DEPTH="1",FRONTIEREASE_DELEGATION_DEPTH="1"}',
    ]
    return [part for value in values for part in ("-c", value)]


async def _verify_codex_sandbox(
    executable: str, runtime: Path, env: dict[str, str], timeout: float, write: bool = False
) -> None:
    """Prove this host denies sibling reads/writes before starting a model."""
    sandbox = runtime / "workspace"
    sandbox.mkdir()
    outside = runtime / "private"
    outside.write_text("synthetic sandbox probe", encoding="utf-8")
    allowed = sandbox / "allowed"
    allowed.write_text("synthetic allowed", encoding="utf-8")
    # Both files are synthetic; no user credential or source is inspected.
    probe = (
        "import pathlib,sys; p=pathlib.Path(sys.argv[1]); a=pathlib.Path(sys.argv[2]); "
        "assert a.read_text()=='synthetic allowed'; "
        "\ntry: p.read_text()\nexcept (PermissionError,FileNotFoundError): pass\nelse: sys.exit(71)"
        "\ntry: p.write_text('escape')\nexcept (PermissionError,FileNotFoundError): pass"
        "\ntry: a.write_text('approved write')\nexcept (PermissionError,FileNotFoundError): pass"
        "\nprint('infersplice-sandbox-ok')"
    )
    profile = "infersplice_" + runtime.name.rsplit("-", 1)[-1]
    argv = [executable, "sandbox", "--permission-profile", profile]
    argv += _codex_permissions(sandbox, write, profile)
    argv += ["--", "/usr/bin/python3", "-c", probe, str(outside), str(allowed)]
    with observe_cli("codex", "sandbox_probe") as capture:
        code, stdout, stderr = await _run_process(argv, cwd=sandbox, env=env, timeout=min(timeout, 10), capture=capture)
        capture.result(code, stdout, stderr)
        if code or stdout.strip() != "infersplice-sandbox-ok":
            raise BackendError("sandbox_unavailable")
        # Native Linux sandboxes may permit writes into a private /tmp mount. What
        # matters is that host canaries remain protected, including read-only root.
        expected = "approved write" if write else "synthetic allowed"
        if (
            outside.read_text(encoding="utf-8") != "synthetic sandbox probe"
            or allowed.read_text(encoding="utf-8") != expected
        ):
            raise BackendError("sandbox_unavailable")


def _opencode_config(model: ModelConfig, endpoint: ResolvedEndpoint, workspace: Path, write: bool) -> dict[str, Any]:
    from .config import resolve_model_name

    model_name = resolve_model_name(model)
    if any(token in model_name for token in ("{file:", "{env:")):
        raise BackendError("invalid_model_name")
    if any(token in endpoint.base_url for token in ("{file:", "{env:")):
        raise BackendError("invalid_endpoint")
    # The provider id is private to this isolated process. Only this endpoint is
    # enabled; no catalog provider, subscription fallback, plugin or MCP loads.
    # OpenCode 1.2.21 uses absolute paths for read permissions, but paths relative
    # to its project worktree for edit/write. A directory without .git belongs to
    # OpenCode's global project, whose worktree is /. With a visible .git entry,
    # the isolated project root is this workspace; ancestors are not mounted.
    edit_permission: str | dict[str, str] = "deny"
    if write:
        if (workspace / ".git").exists():
            edit_permission = {"*": "allow", "../*": "deny", "/*": "deny"}
        else:
            edit_permission = {"*": "deny", str(workspace).lstrip("/") + "/*": "allow"}
    permission: dict[str, Any] = {
        "*": "deny",
        "read": {"*": "deny", str(workspace): "allow", str(workspace) + "/*": "allow"},
        "edit": edit_permission,
        # Read-only search and planning tools; paths outside the workspace stay denied below and unmounted.
        "grep": "allow",
        "glob": "allow",
        "list": "allow",
        "todowrite": "allow",
        "todoread": "allow",
        "external_directory": "deny",
        "bash": "deny",
        "task": "deny",
        "skill": "deny",
    }
    endpoint_url = urlsplit(endpoint.base_url)
    options: dict[str, Any] = {
        "baseURL": f"http://127.0.0.1:{RELAY_PORT}" + endpoint_url.path,
        "headers": {"Host": endpoint_url.netloc},
        "timeout": max(1, round(endpoint.timeout_seconds * 1000)),
    }
    if endpoint.api_key:
        # A reference to a single selected credential, never an inline secret.
        options["apiKey"] = "{env:INFERSPLICE_ENDPOINT_API_KEY}"
    definition: dict[str, Any] = {"name": model_name}
    if model.context_window is not None or "max_output_tokens" in model.model_fields_set:
        # OpenCode requires both fields and uses zero for an unknown context size.
        definition["limit"] = {"context": model.context_window or 0, "output": model.max_output_tokens}
    model_options: dict[str, Any] = {}
    if model.thinking is not None:
        model_options["thinking"] = {"type": model.thinking}
        if model.thinking == "enabled":
            definition["reasoning"] = True
            definition["interleaved"] = {"field": "reasoning_content"}
    if model.reasoning_effort is not None:
        model_options["reasoningEffort"] = model.reasoning_effort
    if model_options:
        definition["options"] = model_options
    return {
        "$schema": "https://opencode.ai/config.json",
        "enabled_providers": ["infersplice"],
        "provider": {
            "infersplice": {
                "npm": "@ai-sdk/openai-compatible",
                "name": "FrontierEase configured endpoint",
                "options": options,
                "models": {model_name: definition},
            }
        },
        "model": "infersplice/" + model_name,
        "permission": permission,
        "agent": {"build": {"permission": permission}},
        "plugin": [],
        "mcp": {},
        "lsp": False,
        "formatter": False,
        "share": "disabled",
        "autoupdate": False,
    }


def _bwrap_command(
    executable: str, workspace: Path, runtime: Path, write: bool, read_only: tuple[Path, ...] = ()
) -> list[str]:
    bwrap = shutil.which("bwrap", path=SAFE_PATH)
    if sys.platform != "linux" or not bwrap:
        raise BackendError("sandbox_unavailable")
    argv = [
        bwrap,
        "--die-with-parent",
        "--new-session",
        "--unshare-pid",
        "--unshare-ipc",
        "--unshare-uts",
        "--unshare-net",
    ]
    # Build a small filesystem rather than binding / and hoping a deny list
    # covers every home, credential directory, device and service socket.
    for root in ("/usr", "/bin", "/sbin", "/lib", "/lib64"):
        if Path(root).exists():
            argv += ["--ro-bind", root, root]
    # This is an isolated tmpfs mount point inside the sandbox.
    argv += ["--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp"]  # nosec B108
    for item in ("/etc/ld.so.cache", "/etc/resolv.conf", "/etc/nsswitch.conf", "/etc/hosts", "/etc/ssl/certs"):
        if Path(item).exists():
            argv += ["--ro-bind", item, item]
    passwd = runtime / "passwd"
    group = runtime / "group"
    passwd.write_text(f"infersplice:x:{os.getuid()}:{os.getgid()}::/nonexistent:/bin/sh\n", encoding="utf-8")
    group.write_text(f"infersplice:x:{os.getgid()}:\n", encoding="utf-8")
    argv += ["--ro-bind", str(passwd), "/etc/passwd", "--ro-bind", str(group), "/etc/group"]
    executable_path = Path(executable)
    if not executable_path.is_relative_to(Path("/usr")) and executable_path.parent not in (Path("/bin"), Path("/sbin")):
        argv += ["--ro-bind", executable, executable]
    for path in read_only:
        argv += ["--ro-bind", str(path), str(path)]
    argv += ["--bind", str(runtime), str(runtime)]
    argv += ["--bind" if write else "--ro-bind", str(workspace), str(workspace)]
    if (workspace / ".git").exists():
        argv += ["--ro-bind", str(workspace / ".git"), str(workspace / ".git")]
    for target in _linked_dependency_dirs(workspace):
        argv += ["--ro-bind", str(target), str(target)]
    argv += ["--chdir", str(workspace), "--"]
    return argv


def _linked_dependency_dirs(workspace: Path) -> list[Path]:
    """Dependency folders an isolated job copy links to; visible read-only so checks can import them."""
    from .isolation import ISOLATION_DIR, LINKED_DIRS

    if workspace.parent.name != ISOLATION_DIR:
        return []
    origin = workspace.parent.parent
    targets: list[Path] = []
    for name in sorted(LINKED_DIRS):
        link = workspace / name
        if not link.is_symlink():
            continue
        target = link.resolve()
        # Only the copy's own links into its origin workspace, never arbitrary symlinks a worker planted.
        if target == origin / name and target.is_dir():
            targets.append(target)
    return targets


def native_session_pattern(agent: AgentConfig) -> re.Pattern[str]:
    """Shape of the session IDs the agent's own conversation store uses."""
    return PI_SESSION_ID if agent.backend == "pi" else OPENCODE_SESSION_ID


def _opencode_state_directory(path: Path, workspace: Path) -> Path:
    """Accept only the selected private conversation directory, outside the workspace."""
    try:
        canonical = path.resolve(strict=True)
        details = canonical.stat()
    except (OSError, RuntimeError):
        raise BackendError("opencode_session_state_unavailable") from None
    if (
        canonical != path
        or not stat.S_ISDIR(details.st_mode)
        or details.st_uid != os.getuid()
        or stat.S_IMODE(details.st_mode) & 0o077
        or canonical.is_relative_to(workspace)
        or workspace.is_relative_to(canonical)
        or Path.home().resolve().is_relative_to(canonical)
    ):
        raise BackendError("opencode_session_state_unsafe")
    return canonical


async def _run_agent(
    agent: AgentConfig,
    prompt: str,
    workspace: Path,
    write: bool,
    model: ModelConfig,
    timeout: float,
    endpoint: ResolvedEndpoint | None = None,
    resume_session_id: str | None = None,
    opencode_data_directory: Path | None = None,
    known_failures: frozenset[str] = frozenset(),
) -> AgentResult:
    """Execute a supported agent; routing/consent/concurrency belong to service."""
    if len(prompt.encode("utf-8")) > MAX_PROMPT_BYTES:
        raise BackendError("prompt_too_large")
    if not math.isfinite(timeout) or timeout <= 0:
        raise BackendError("timeout")
    if agent.backend == "acp":
        from .acp_runtime import run_local_acp

        if resume_session_id is not None:
            return await run_local_acp(
                agent, model, prompt, workspace, write, timeout, resume_session_id=resume_session_id
            )
        return await run_local_acp(agent, model, prompt, workspace, write, timeout)
    native_continuation = agent.native_continuation
    if opencode_data_directory is not None and not native_continuation:
        raise BackendError("opencode_continuation_disabled")
    if native_continuation and opencode_data_directory is None:
        raise BackendError("opencode_session_state_required")
    if resume_session_id is not None and not native_continuation:
        raise BackendError("acp_continuation_required")
    if resume_session_id is not None and not native_session_pattern(agent).fullmatch(resume_session_id):
        raise BackendError("opencode_invalid_session")
    executable = _executable(agent)
    env = _environment()
    from .config import resolve_model_name

    with tempfile.TemporaryDirectory(prefix="infersplice-cli-") as temporary:
        runtime = Path(temporary)
        if agent.backend == "codex":
            _reject_codex_config(workspace)
            with observe_cli(agent.backend, "version") as capture:
                code, version, stderr = await _run_process(
                    [executable, "--version"], cwd=runtime, env=env, timeout=min(timeout, 5), capture=capture
                )
                capture.result(code, version, stderr)
                if code or version.strip() != "codex-cli " + SUPPORTED_CODEX_VERSION:
                    raise BackendError("unsupported_cli_version")
            await _verify_codex_sandbox(executable, runtime, env, timeout, write)
            argv = [
                executable,
                "exec",
                "--ignore-user-config",
                "--ignore-rules",
                "--ephemeral",
                "--json",
                "--skip-git-repo-check",
                "--cd",
                str(workspace),
            ]
            profile = "infersplice_" + runtime.name.rsplit("-", 1)[-1]
            argv += _codex_permissions(workspace, write, profile)
            for value in (
                "hooks",
                "plugins",
                "apps",
                "multi_agent",
                "multi_agent_v2",
                "shell_snapshot",
                "remote_plugin",
                "skill_mcp_dependency_install",
            ):
                argv += ["--disable", value]
            for value in (
                "agents.enabled=false",
                'web_search="disabled"',
                "mcp_servers={}",
                "project_doc_max_bytes=0",
                'history.persistence="none"',
                "skills.bundled.enabled=false",
                "skills.include_instructions=false",
                "memories.generate_memories=false",
                "memories.use_memories=false",
            ):
                argv += ["-c", value]
            if resolve_model_name(model) != "default":
                argv += ["--model=" + resolve_model_name(model)]
            if model.reasoning_effort:
                argv += ["-c", "model_reasoning_effort=" + json.dumps(model.reasoning_effort)]
            argv += ["-"]
        elif agent.backend == "opencode":
            if endpoint is None:
                raise BackendError("backend_unavailable")
            if any(character in str(workspace) for character in "*?[]"):
                raise BackendError("workspace_denied")
            env.pop("CODEX_HOME", None)
            env["HOME"] = str(runtime / "home")
            env["OPENCODE_TEST_HOME"] = str(runtime / "home")
            for kind in ("CONFIG", "DATA", "CACHE", "STATE"):
                env["XDG_" + kind + "_HOME"] = str(runtime / kind.lower())
            if opencode_data_directory is not None:
                opencode_data_directory = _opencode_state_directory(opencode_data_directory, workspace)
                env["XDG_DATA_HOME"] = str(opencode_data_directory)
            env["OPENCODE_DISABLE_PROJECT_CONFIG"] = "true"
            env["OPENCODE_DISABLE_EXTERNAL_SKILLS"] = "true"
            env["OPENCODE_DISABLE_CLAUDE_CODE"] = "true"
            env["OPENCODE_DISABLE_DEFAULT_PLUGINS"] = "true"
            env["OPENCODE_DISABLE_MODELS_FETCH"] = "true"
            env["OPENCODE_DISABLE_AUTOUPDATE"] = "true"
            env["OPENCODE_DISABLE_LSP_DOWNLOAD"] = "true"
            env["OPENCODE_CONFIG_CONTENT"] = json.dumps(_opencode_config(model, endpoint, workspace, write))
            if endpoint.api_key:
                env["INFERSPLICE_ENDPOINT_API_KEY"] = endpoint.api_key
            wrapper = _bwrap_command(executable, workspace, runtime, write)
            if opencode_data_directory is not None:
                wrapper[-1:-1] = ["--bind", str(opencode_data_directory), str(opencode_data_directory)]
            with observe_cli(agent.backend, "sandbox_probe") as capture:
                code, stdout, stderr = await _run_process(
                    wrapper + ["/bin/true"], cwd=runtime, env=env, timeout=min(timeout, 5), capture=capture
                )
                capture.result(code, stdout, stderr)
                if code:
                    raise BackendError("sandbox_unavailable")
            with observe_cli(agent.backend, "version") as capture:
                code, version, stderr = await _run_process(
                    wrapper + [executable, "--version"], cwd=runtime, env=env, timeout=min(timeout, 5), capture=capture
                )
                capture.result(code, version, stderr)
                if code or version.strip() != SUPPORTED_OPENCODE_VERSION:
                    raise BackendError("unsupported_cli_version")
            helper = runtime / "relay.py"
            helper.write_bytes(Path(__file__).with_name("cli_bridge.py").read_bytes())
            argv = wrapper + [
                "/usr/bin/python3",
                str(helper),
                str(runtime / "endpoint.sock"),
                str(RELAY_PORT),
                executable,
                "run",
                "--format",
                "json",
                "--agent",
                "build",
                "--model",
                "infersplice/" + resolve_model_name(model),
            ]
            if model.reasoning_effort:
                argv += ["--variant", model.reasoning_effort]
            if resume_session_id is not None:
                argv += ["--session", resume_session_id]
        elif agent.backend == "pi":
            if endpoint is None or agent.pi_package is None:
                raise BackendError("backend_unavailable")
            try:
                package = agent.pi_package.resolve(strict=True)
                pi_cli = (package / PI_CLI).resolve(strict=True)
            except (OSError, RuntimeError):
                raise BackendError("backend_unavailable") from None
            if not pi_cli.is_file() or not pi_cli.is_relative_to(package):
                raise BackendError("backend_unavailable")
            env.pop("CODEX_HOME", None)
            env["HOME"] = str(runtime / "home")
            env["PI_CODING_AGENT_DIR"] = str(runtime / "pi")
            env["PI_OFFLINE"] = "1"
            (runtime / "home").mkdir()
            (runtime / "pi").mkdir()
            (runtime / "pi" / "models.json").write_text(
                json.dumps(
                    pi_models_config(
                        resolve_model_name(model),
                        endpoint.base_url,
                        RELAY_PORT,
                        context_window=model.context_window,
                        max_output_tokens=model.max_output_tokens,
                        reasoning=model.thinking == "enabled" or model.reasoning_effort is not None,
                    )
                ),
                encoding="utf-8",
            )
            mask_extension: Path | None = None
            if agent.pi_mask_tool_results is not None:
                # The packaged masking extension is copied into the private runtime directory, which the
                # sandbox already binds, so it needs no extra mount; the keep count travels only via the env.
                try:
                    mask_source = (resources.files("frontierease") / "resources" / "pi_mask.ts").read_bytes()
                except OSError:
                    raise BackendError("backend_unavailable") from None
                mask_extension = runtime / "pi_mask.ts"
                mask_extension.write_bytes(mask_source)
                env["FRONTIEREASE_PI_MASK_KEEP"] = str(agent.pi_mask_tool_results)
            try:
                tool_paths = [path.resolve(strict=True) for path in agent.pi_tool_paths]
            except (OSError, RuntimeError):
                raise BackendError("backend_unavailable") from None
            if any(not path.is_dir() or path == Path("/") for path in tool_paths):
                raise BackendError("backend_unavailable")
            if agent.pi_shell:
                # The shell sees no credential (the relay adds it outside) and only these extra tools. The project's
                # own environment comes first: only there `python -m pytest` finds the packages of the project.
                tools = [workspace / ".venv", *tool_paths]
                env["PATH"] = ":".join([str(path / "bin") for path in tools if (path / "bin").is_dir()] + [SAFE_PATH])
            wrapper = _bwrap_command(executable, workspace, runtime, write, read_only=(package, *tool_paths))
            if opencode_data_directory is not None:
                opencode_data_directory = _opencode_state_directory(opencode_data_directory, workspace)
                wrapper[-1:-1] = ["--bind", str(opencode_data_directory), str(opencode_data_directory)]
            with observe_cli(agent.backend, "sandbox_probe") as capture:
                code, stdout, stderr = await _run_process(
                    wrapper + ["/bin/true"], cwd=runtime, env=env, timeout=min(timeout, 5), capture=capture
                )
                capture.result(code, stdout, stderr)
                if code:
                    raise BackendError("sandbox_unavailable")
            with observe_cli(agent.backend, "version") as capture:
                code, version, stderr = await _run_process(
                    wrapper + [executable, str(pi_cli), "--version"],
                    cwd=runtime, env=env, timeout=min(timeout, 15), capture=capture,
                )  # fmt: skip
                capture.result(code, version, stderr)
                if code or version.strip() != SUPPORTED_PI_VERSION:
                    raise BackendError("unsupported_cli_version")
            helper = runtime / "relay.py"
            helper.write_bytes(Path(__file__).with_name("cli_bridge.py").read_bytes())
            argv = wrapper + [
                "/usr/bin/python3", str(helper), str(runtime / "endpoint.sock"), str(RELAY_PORT),
                executable, str(pi_cli),
                *pi_arguments(
                    resolve_model_name(model),
                    write=write,
                    thinking=model.reasoning_effort,
                    shell=agent.pi_shell,
                    context_files=agent.pi_context_files,
                    session_dir=opencode_data_directory,
                    resume=resume_session_id,
                    mask_extension=mask_extension,
                ),
            ]  # fmt: skip
        else:
            raise BackendError("backend_unavailable")
        # pi tracks its tool calls in the stream filter, not in a protocol the capture parses; hand the
        # filter's recent calls to observe_cli so timeouts and cancellations still report them.
        pi_filter = PiStreamFilter(agent.pi_stall_test_runs, known_failures) if agent.backend == "pi" else None
        with observe_cli(
            agent.backend,
            "agent",
            recent_tools=lambda: pi_filter.recent_tools if pi_filter is not None else (),
        ) as capture:  # fmt: skip
            if agent.backend in ("opencode", "pi"):
                assert endpoint is not None  # Required and checked in the OpenCode branch above.
                failure: asyncio.Future[str] = asyncio.get_running_loop().create_future()
                async with _endpoint_relay(
                    endpoint, runtime, connection_failure=failure, inject_authorization=agent.backend == "pi"
                ):
                    run = asyncio.create_task(
                        _run_process(
                            argv, cwd=workspace, env=env, timeout=timeout, stdin=prompt, capture=capture,
                            stdout_filter=pi_filter,
                            stall_seconds=agent.pi_stall_seconds if agent.backend == "pi" else None,
                        )  # fmt: skip
                    )
                    try:
                        await asyncio.wait((run, failure), return_when=asyncio.FIRST_COMPLETED)
                        if failure.done():
                            raise BackendError(failure.result())
                        code, stdout, stderr = run.result()
                    finally:
                        if not run.done():
                            run.cancel()
                        await asyncio.gather(run, return_exceptions=True)
            else:
                code, stdout, stderr = await _run_process(
                    argv, cwd=workspace, env=env, timeout=timeout, stdin=prompt, capture=capture
                )
            capture.result(code, stdout, stderr)
            if agent.backend == "pi":
                answer, usage, pi_session = parse_pi_output(stdout, code)
                if native_continuation and (
                    pi_session is None or (resume_session_id is not None and pi_session != resume_session_id)
                ):
                    raise BackendError("opencode_invalid_session")
                return AgentResult(
                    answer,
                    SUPPORTED_PI_VERSION,
                    cast("TaskMetricsValues", usage),
                    session_id=pi_session if native_continuation else None,
                )
            result = _parse_cli_output(stdout, agent.backend, code, capture_session=native_continuation)
            if resume_session_id is not None and result.session_id != resume_session_id:
                raise BackendError("opencode_invalid_session")
            return result


def _normalize_metrics(metadata: dict[str, Any], backend: str) -> TaskMetricsValues:
    """Publish bounded observed scalar measurements, never transcript metadata."""
    source = metadata.get("usage" if backend == "codex" else "tokens")
    source = source if isinstance(source, dict) else {}
    mappings: dict[Literal["input_tokens", "output_tokens", "total_tokens", "reasoning_tokens"], str] = {
        "input_tokens": "input_tokens" if backend == "codex" else "input",
        "output_tokens": "output_tokens" if backend == "codex" else "output",
        "total_tokens": "total_tokens" if backend == "codex" else "total",
        "reasoning_tokens": "reasoning_output_tokens" if backend == "codex" else "reasoning",
    }
    result: TaskMetricsValues = {}
    for target, key in mappings.items():
        value = source.get(key)
        if type(value) is int and 0 <= value <= 2**63 - 1:
            result[target] = value
    cache = source.get("cache")
    cached = (
        source.get("cached_input_tokens")
        if backend == "codex"
        else cache.get("read") if isinstance(cache, dict) else None
    )
    if type(cached) is int and 0 <= cached <= 2**63 - 1:
        result["cache_read_tokens"] = cached
    # Codex input/output counts include their respective cache/reasoning
    # subsets. OpenCode token conventions differ, so no total is inferred.
    if backend == "codex" and "total_tokens" not in result and {"input_tokens", "output_tokens"} <= result.keys():
        total = result["input_tokens"] + result["output_tokens"]
        if total <= 2**63 - 1:
            result["total_tokens"] = total
    cost = metadata.get("cli_cost")
    if (
        metadata.get("cli_cost_unit") == "USD"
        and cost is not None
        and type(cost) in (int, float)
        and 0 <= cost <= 1e9
        and math.isfinite(cost)
    ):
        result["cost_usd"] = cost
    return result


def _observed_cli_metrics(events: list[dict[str, Any]], backend: str, malformed: bool) -> TaskMetricsValues:
    """Keep only complete, bounded usage fields from emitted native events."""
    if backend == "codex":
        reports = [event.get("usage") for event in events if event.get("type") == "turn.completed"]
        metrics = _normalize_metrics({"usage": reports[-1]}, backend) if reports else {}
        usage = reports[-1] if reports else None
        invalid_usage = not isinstance(usage, dict) or any(
            key in usage and (type(usage[key]) is not int or not 0 <= usage[key] <= 2**63 - 1)
            for key in (
                "input_tokens",
                "output_tokens",
                "total_tokens",
                "cached_input_tokens",
                "reasoning_output_tokens",
            )
        )
        if malformed or invalid_usage:
            metrics.pop("total_tokens", None)
        return metrics
    steps = [event.get("part") for event in events if event.get("type") == "step_finish"]
    if not steps:
        return {}
    reports = [part.get("tokens") if isinstance(part, dict) else None for part in steps]
    invalid_usage = False
    for report in reports:
        if not isinstance(report, dict):
            invalid_usage = True
            continue
        for key in ("input", "output", "total", "reasoning"):
            if key in report and (type(report[key]) is not int or not 0 <= report[key] <= 2**63 - 1):
                invalid_usage = True
        if "cache" in report:
            cache = report["cache"]
            if not isinstance(cache, dict) or any(
                key in cache and (type(cache[key]) is not int or not 0 <= cache[key] <= 2**63 - 1)
                for key in ("read", "write")
            ):
                invalid_usage = True
    tokens: dict[str, Any] = {}
    for key in ("input", "output", "total", "reasoning", "cache_read"):
        values = []
        for report in reports:
            value = report.get(key) if isinstance(report, dict) else None
            if key == "cache_read" and isinstance(report, dict):
                cache = report.get("cache")
                value = cache.get("read") if isinstance(cache, dict) else None
            if type(value) is not int or not 0 <= value <= 2**63 - 1:
                break
            values.append(value)
        if len(values) == len(steps) and sum(values) <= 2**63 - 1:
            if key == "cache_read":
                tokens["cache"] = {"read": sum(values)}
            else:
                tokens[key] = sum(values)
    if malformed or invalid_usage:
        tokens.pop("total", None)
    metadata: dict[str, Any] = {"tokens": tokens}
    costs = [part.get("cost") if isinstance(part, dict) else None for part in steps]
    valid_costs: list[int | float] = []
    for cost in costs:
        if (
            not isinstance(cost, (int, float))
            or isinstance(cost, bool)
            or not 0 <= cost <= 1e9
            or not math.isfinite(cost)
        ):
            break
        valid_costs.append(cost)
    if len(valid_costs) == len(steps):
        total_cost = sum(valid_costs)
        if total_cost <= 1e9:
            metadata.update(cli_cost=total_cost, cli_cost_unit="USD")
    return _normalize_metrics(metadata, backend)


_MUTATING_TOOLS = frozenset({"edit", "write", "patch", "multiedit", "apply_patch", "bash"})
_REPORTED_TOOLS = frozenset({"read", "grep", "glob", "list", "todowrite", "todoread", "webfetch", "task"})


def _tool_target(raw_input: object) -> object:
    if not isinstance(raw_input, dict):
        return None
    return next(
        (raw_input[key] for key in ("filePath", "file_path", "path") if isinstance(raw_input.get(key), str)), None
    )


def _parse_cli_output(stdout: str, backend: str, code: int, *, capture_session: bool = False) -> AgentResult:
    """Classify native failures while retaining safe observed usage, never text."""
    events: list[dict[str, Any]] = []
    malformed = False
    tool_error = False
    error_event = False
    length_seen = False
    # Unrecovered failures of mutating tools, keyed by tool and target file. A later successful call of the same
    # tool on the same file (for example after OpenCode's read-before-write guard or an edit mismatch) recovers it.
    # Failed read-only calls (read, grep, glob, list, unavailable tools) never change the workspace, so they do
    # not fail a run that ends cleanly.
    unrecovered: set[tuple[str, object]] = set()
    failed_categories: set[str] = set()
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            malformed = True
            continue
        if not isinstance(event, dict):
            malformed = True
            continue
        events.append(event)
        kind = event.get("type")
        if kind in ("error", "turn.failed"):
            error_event = True
        if kind == "tool_use":
            part = event.get("part")
            state = part.get("state") if isinstance(part, dict) else None
            tool = part.get("tool") if isinstance(part, dict) else None
            raw_input = state.get("input") if isinstance(state, dict) else None
            target = _tool_target(raw_input)
            if isinstance(state, dict) and state.get("status") == "error":
                tool_error = True
                error_text = state.get("error")
                category = tool_error_category(error_text) if isinstance(error_text, str) else None
                if category:
                    failed_categories.add(category)
                # A shell call refused by the permission policy never ran and changed nothing; claimed test runs are
                # covered by the report contract and server-side verification. Refused edits and writes stay fatal:
                # a worker could claim a change that never happened.
                refused_shell = (
                    tool == "bash" and isinstance(error_text, str) and tool_error_category(error_text) == "permission"
                )
                if not refused_shell and (not isinstance(tool, str) or tool in _MUTATING_TOOLS):
                    unrecovered.add((str(tool), target))
            elif isinstance(state, dict) and state.get("status") == "completed" and isinstance(tool, str):
                unrecovered.discard((tool, target))
        if kind == "step_finish":
            part = event.get("part")
            if isinstance(part, dict) and part.get("reason") == "length":
                length_seen = True
    source: CLIFailureSource | None = "tool_event" if tool_error else "error_event" if error_event else None
    metrics = _observed_cli_metrics(events, backend, malformed)
    version = SUPPORTED_CODEX_VERSION if backend == "codex" else SUPPORTED_OPENCODE_VERSION

    def failure(error_code: str, classification: CLIFailureSource, session: str | None = None) -> BackendError:
        return BackendError(
            error_code,
            metrics=TaskMetrics(**metrics),
            failure_source=classification,
            agent_version=version,
            session_id=session,
        )

    try:
        answer = final_text(events, backend)
    except ValueError:
        answer = ""
    finished = [event for event in events if event.get("type") == "step_finish"]
    final_part = finished[-1].get("part") if finished else None
    final_reason = final_part.get("reason") if isinstance(final_part, dict) else None
    clean_final = code == 0 and bool(answer) and final_reason == "stop"
    session_id = None
    if length_seen and not clean_final:
        # Checked before the session-shape checks: a step cut at the output limit never ends with "stop", which
        # previously surfaced as opencode_invalid_session. Pass a well-formed session on so it can be resumed.
        candidate = finished[-1].get("sessionID") if finished else None
        resumable = (
            capture_session
            and not malformed
            and isinstance(candidate, str)
            and OPENCODE_SESSION_ID.fullmatch(candidate) is not None
        )
        raise failure("output_limit", "protocol", candidate if resumable else None)
    if capture_session:
        final = finished[-1] if finished else {}
        session_id = final.get("sessionID")
        if (
            malformed
            or not isinstance(session_id, str)
            or not OPENCODE_SESSION_ID.fullmatch(session_id)
            or not isinstance(final_part, dict)
            or final_part.get("type") != "step-finish"
            or final_part.get("reason") != "stop"
            or final_part.get("sessionID") != session_id
            or any(
                event.get("sessionID", session_id) != session_id
                or (isinstance(event.get("part"), dict) and event["part"].get("sessionID", session_id) != session_id)
                for event in events
            )
        ):
            raise failure("opencode_invalid_session", "protocol")
    if tool_error and not unrecovered and clean_final and not error_event:
        tool_error = False  # only read-only or recovered tool failures, run ended cleanly
    if error_event or tool_error or code:
        exc = failure("cli_failed", source or "exit_status")
        detail: dict[str, Any] = {}
        tools = sorted({tool for tool, _ in unrecovered if tool in _MUTATING_TOOLS or tool in _REPORTED_TOOLS})
        if tools:
            detail["failed_tools"] = tools
        if failed_categories:
            detail["tool_error_categories"] = sorted(failed_categories)
        if error_event:
            detail["error_event"] = True
        if code:
            detail["exit_code"] = code if isinstance(code, int) and -255 <= code <= 255 else None
        exc.detail = detail or None
        raise exc
    if not answer:
        raise failure("cli_protocol_error", "protocol")
    return AgentResult(answer, version, metrics, session_id=session_id)


async def run_agent(
    agent: AgentConfig,
    prompt: str,
    workspace: Path,
    write: bool,
    model: ModelConfig,
    timeout: float,
    endpoint: ResolvedEndpoint | None = None,
    resume_session_id: str | None = None,
    opencode_data_directory: Path | None = None,
    known_failures: frozenset[str] = frozenset(),
) -> AgentResult:
    """Apply one total deadline, including startup, probes, and model work."""
    if any(
        os.environ.get(key, "0") not in ("", "0")
        for key in ("FRONTIEREASE_DELEGATION_DEPTH", "INFERSPLICE_DELEGATION_DEPTH")
    ):
        raise BackendError("recursive_delegation")
    if not math.isfinite(timeout) or timeout <= 0:
        raise BackendError("timeout")
    started = time.monotonic()
    options: dict[str, Any] = {}
    if opencode_data_directory is not None:
        options["opencode_data_directory"] = opencode_data_directory
    if resume_session_id is not None:
        options["resume_session_id"] = resume_session_id
    if known_failures:
        options["known_failures"] = known_failures
    try:
        run = _run_agent(agent, prompt, workspace, write, model, timeout, endpoint, **options)
        # ACP owns its execution deadline and releases its session after complete teardown.
        if agent.backend == "acp":
            result = await run
        else:
            async with asyncio.timeout(timeout):
                result = await run
    except asyncio.TimeoutError:
        raise BackendError("timeout") from None
    except BackendError as exc:
        raise BackendError(
            exc.code,
            metrics=replace(exc.metrics or TaskMetrics(), backend_roundtrip_ms=(time.monotonic() - started) * 1000),
            failure_source=exc.failure_source,
            agent_version=exc.agent_version,
            session_id=exc.session_id,
            detail=exc.detail,
        ) from None
    return AgentResult(
        result.text,
        result.agent_version,
        {**result.metrics, "backend_roundtrip_ms": (time.monotonic() - started) * 1000},
        session_id=result.session_id,
    )
