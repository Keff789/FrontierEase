"""Exercise the secure executor with real child processes and synthetic data."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from infersplice import cli
from infersplice.config import AgentConfig, ModelConfig, ResolvedEndpoint
from infersplice.errors import BackendError


def test_workspace_requires_existing_absolute_approved_directory(tmp_path):
    allowed = tmp_path / "approved"
    allowed.mkdir()
    nested = allowed / "nested"
    nested.mkdir()
    assert cli.validate_workspace(str(nested), (allowed,)) == nested
    for candidate in ("relative", str(tmp_path), str(allowed / "missing")):
        with pytest.raises(BackendError, match="workspace_denied"):
            cli.validate_workspace(candidate, (allowed,))
    with pytest.raises(BackendError, match="workspace_denied"):
        cli.validate_workspace(str(allowed), (Path("/"),))


def test_workspace_rejects_symlink_escape_and_file(tmp_path):
    allowed = tmp_path / "approved"
    allowed.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (allowed / "escape").symlink_to(outside, target_is_directory=True)
    (allowed / "file").touch()
    for candidate in (allowed / "escape", allowed / "file"):
        with pytest.raises(BackendError, match="workspace_denied"):
            cli.validate_workspace(str(candidate), (allowed,))


def test_environment_drops_credentials_runtime_hooks_and_parent_recursion(monkeypatch):
    keys = ("OPENAI_API_KEY", "NODE_OPTIONS", "PYTHONPATH", "OPENCODE_CONFIG_CONTENT", "CODEX_THREAD_ID", "SECRET")
    for key in keys:
        monkeypatch.setenv(key, "synthetic-not-forwarded")
    env = cli._environment()
    assert not set(keys).intersection(env)
    assert env["INFERSPLICE_DELEGATION_DEPTH"] == "1"
    assert env["PATH"] == cli.SAFE_PATH


def test_process_uses_stdin_literally_without_shell(tmp_path):
    prompt = "$(touch injected); `touch injected2`\n--dangerously-bypass-approvals-and-sandbox"
    result = asyncio.run(
        cli._run_process(
            [sys.executable, "-c", "import sys; sys.stdout.write(sys.stdin.read())"],
            cwd=tmp_path,
            env=cli._environment(),
            timeout=3,
            stdin=prompt,
        )
    )
    assert result == (0, prompt, "")
    assert not (tmp_path / "injected").exists()
    assert not (tmp_path / "injected2").exists()


def _process_stopped(pid):
    try:
        return Path(f"/proc/{pid}/stat").read_text().split()[2] == "Z"
    except FileNotFoundError:
        return True


@pytest.mark.parametrize("mode", ["timeout", "cancel", "repeat_cancel", "normal"])
def test_process_group_cleanup_reaches_stubborn_descendant(tmp_path, mode, monkeypatch):
    marker = tmp_path / "pid"
    script = (
        "import subprocess,sys,time; "
        "p=subprocess.Popen([sys.executable,'-c','import signal,time;signal.signal(signal.SIGTERM,signal.SIG_IGN);time.sleep(30)'],"
        "stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL); "
        "open(sys.argv[1],'w').write(str(p.pid)); " + ("time.sleep(30)" if mode != "normal" else "time.sleep(.1)")
    )

    async def execute():
        started_cleanup, release_cleanup = asyncio.Event(), asyncio.Event()
        if mode == "repeat_cancel":
            real_kill = cli._kill_group

            async def delay_kill(process):
                started_cleanup.set()
                await release_cleanup.wait()
                await real_kill(process)

            monkeypatch.setattr(cli, "_kill_group", delay_kill)
        task = asyncio.create_task(
            cli._run_process(
                [sys.executable, "-c", script, str(marker)],
                cwd=tmp_path,
                env=cli._environment(),
                timeout=0.4 if mode == "timeout" else 3,
            )
        )
        if mode in {"cancel", "repeat_cancel"}:
            for _ in range(100):
                if marker.exists():
                    break
                await asyncio.sleep(0.01)
            assert marker.exists()
            task.cancel()
            if mode == "repeat_cancel":
                await asyncio.wait_for(started_cleanup.wait(), 2)
                try:
                    task.cancel()
                    await asyncio.sleep(0)
                    assert not task.done()
                finally:
                    release_cleanup.set()
            with pytest.raises(asyncio.CancelledError):
                await task
        elif mode == "timeout":
            with pytest.raises(BackendError, match="timeout"):
                await task
        else:
            assert (await task)[0] == 0
        pid = int(marker.read_text())
        for _ in range(100):
            if _process_stopped(pid):
                return
            await asyncio.sleep(0.01)
        os.kill(pid, signal.SIGKILL)
        pytest.fail("executor left its descendant running")

    asyncio.run(execute())


def test_output_limit_counts_both_streams(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "MAX_OUTPUT_BYTES", 128)
    with pytest.raises(BackendError, match="cli_output_limit"):
        asyncio.run(
            cli._run_process(
                [sys.executable, "-c", "import sys; sys.stdout.write('a'*80); sys.stderr.write('b'*80)"],
                cwd=tmp_path,
                env=cli._environment(),
                timeout=3,
            )
        )


def test_child_spawn_failure_is_sanitized(tmp_path):
    with pytest.raises(BackendError, match="^backend_unavailable$"):
        asyncio.run(cli._run_process(["/synthetic/missing-secret-path"], cwd=tmp_path, env={}, timeout=1))


def test_codex_project_configuration_is_rejected_without_reading_it(tmp_path):
    workspace = tmp_path / "repo"
    workspace.mkdir()
    (workspace / ".codex").mkdir()
    (workspace / ".codex/config.toml").write_text("synthetic secret must not appear in error")
    with pytest.raises(BackendError, match="^unsafe_cli_config$"):
        cli._reject_codex_config(workspace)


def test_opencode_policy_uses_one_provider_and_deny_by_default(tmp_path):
    model = ModelConfig(name="synthetic", provider="local")
    endpoint = ResolvedEndpoint("local", "http://127.0.0.1:19000/v1", "synthetic-key", "local", 2)
    config = cli._opencode_config(model, endpoint, tmp_path, False)
    assert config["permission"]["*"] == "deny"
    assert config["permission"]["edit"] == "deny"
    assert config["permission"]["bash"] == "deny"
    # Search tools let workers find code without a shell; external paths and network stay denied.
    assert {config["permission"][tool] for tool in ("grep", "glob", "list")} == {"allow"}
    assert config["permission"]["external_directory"] == "deny"
    assert "webfetch" not in config["permission"] and "websearch" not in config["permission"]
    assert config["enabled_providers"] == ["infersplice"]
    assert config["mcp"] == {}
    assert config["plugin"] == []
    assert "synthetic-key" not in json.dumps(config)
    assert config["provider"]["infersplice"]["options"]["baseURL"] == f"http://127.0.0.1:{cli.RELAY_PORT}/v1"
    assert config["provider"]["infersplice"]["options"]["headers"]["Host"] == "127.0.0.1:19000"


@pytest.mark.parametrize("git_project", [False, True])
def test_opencode_write_rules_use_native_project_relative_paths(tmp_path, git_project):
    if git_project:
        (tmp_path / ".git").mkdir()
    config = cli._opencode_config(
        ModelConfig(name="synthetic", provider="local"),
        ResolvedEndpoint("local", "http://127.0.0.1:19000/v1", None, "local", 2),
        tmp_path,
        True,
    )
    rules = config["permission"]["edit"]
    if git_project:
        assert rules == {"*": "allow", "../*": "deny", "/*": "deny"}
    else:
        assert rules == {"*": "deny", str(tmp_path).lstrip("/") + "/*": "allow"}
    assert config["permission"]["external_directory"] == "deny"
    assert config["permission"]["bash"] == "deny"


def test_bwrap_never_binds_executable_parent_or_host_root(tmp_path, monkeypatch):
    monkeypatch.setattr(cli.shutil, "which", lambda *a, **k: "/usr/bin/bwrap")
    executable = tmp_path / "home/opencode"
    workspace = tmp_path / "repo"
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    argv = cli._bwrap_command(str(executable), workspace, runtime, False)
    assert "--unshare-net" in argv
    assert ["--ro-bind", str(executable), str(executable)] == argv[
        argv.index(str(executable)) - 1 : argv.index(str(executable)) + 2
    ]
    assert str(executable.parent) not in argv
    assert "/" not in argv
    assert "--ro-bind" in argv


def test_recursive_calls_rejected_before_spawn(tmp_path, monkeypatch):
    monkeypatch.setenv("INFERSPLICE_DELEGATION_DEPTH", "1")
    with pytest.raises(BackendError, match="recursive_delegation"):
        asyncio.run(cli.run_agent(SimpleNamespace(), "hello", tmp_path, False, None, 1))


@pytest.mark.parametrize("location", ["https://external.invalid/private", "/redirected"])
def test_relay_connects_only_configured_destination_and_does_not_follow_redirect(tmp_path, location):
    async def exercise():
        requests = []

        async def handler(reader, writer):
            requests.append(await reader.readuntil(b"\r\n\r\n"))
            writer.write(
                b"HTTP/1.1 302 Found\r\nLocation: "
                + location.encode("ascii")
                + b"\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
            )
            await writer.drain()
            writer.close()

        endpoint_server = await asyncio.start_server(handler, "127.0.0.1", 0)
        port = endpoint_server.sockets[0].getsockname()[1]
        endpoint = ResolvedEndpoint("local", f"http://127.0.0.1:{port}/v1", None, "local", 2)
        try:
            async with cli._endpoint_relay(endpoint, tmp_path) as socket_path:
                reader, writer = await asyncio.open_unix_connection(str(socket_path))
                writer.write(b"GET /v1/models HTTP/1.1\r\nHost: synthetic\r\n\r\n")
                await writer.drain()
                response = await reader.read()
                writer.close()
                await writer.wait_closed()
            assert response.startswith(b"HTTP/1.1 502")
            assert b"Location:" not in response
            assert len(requests) == 1
        finally:
            endpoint_server.close()
            await endpoint_server.wait_closed()

    asyncio.run(exercise())


def test_codex_native_sandbox_failure_prevents_model_execution(tmp_path, monkeypatch):
    calls = []

    async def fake(argv, **kwargs):
        calls.append(argv)
        if argv[-1] == "--version":
            return 0, "codex-cli 0.172.0\n", ""
        return 1, "", "synthetic sandbox unavailable"

    monkeypatch.setattr(cli, "_run_process", fake)
    monkeypatch.setattr(cli, "_reject_codex_config", lambda workspace: None)
    agent = AgentConfig(backend="codex", executable=sys.executable)
    model = ModelConfig(name="default", provider="codex")
    with pytest.raises(BackendError, match="sandbox_unavailable"):
        asyncio.run(cli.run_agent(agent, "hello", tmp_path, False, model, 2))
    assert all("exec" not in argv for argv in calls)


def test_default_model_is_omitted_and_only_normalized_usage_returned(tmp_path, monkeypatch):
    calls = []

    async def probe(*args, **kwargs):
        return None

    async def fake(argv, **kwargs):
        calls.append((argv, kwargs))
        if argv[-1] == "--version":
            return 0, "codex-cli 0.172.0\n", ""
        output = [
            {"type": "item.completed", "item": {"type": "agent_message", "text": "synthetic answer"}},
            {"type": "turn.completed", "usage": {"input_tokens": 9, "cached_input_tokens": 3, "output_tokens": 4}},
        ]
        return 0, "\n".join(json.dumps(item) for item in output), "never expose synthetic diagnostics"

    monkeypatch.setattr(cli, "_run_process", fake)
    monkeypatch.setattr(cli, "_verify_codex_sandbox", probe)
    monkeypatch.setattr(cli, "_reject_codex_config", lambda workspace: None)
    agent = AgentConfig(backend="codex", executable=sys.executable)
    model = ModelConfig(name="default", provider="codex")
    result = asyncio.run(cli.run_agent(agent, "synthetic prompt", tmp_path, False, model, 2))
    argv, kwargs = calls[-1]
    assert "--model" not in argv
    assert "synthetic prompt" not in argv
    assert kwargs["stdin"] == "synthetic prompt"
    assert result.text == "synthetic answer"
    assert result.agent_version == "0.172.0"
    assert result.metrics["input_tokens"] == 9
    assert result.metrics["output_tokens"] == 4
    assert result.metrics["total_tokens"] == 13
    assert result.metrics["cache_read_tokens"] == 3
    assert result.metrics["backend_roundtrip_ms"] >= 0
    assert "events" not in result.metrics
    assert "usage" not in result.metrics
    assert "inference_ms" not in result.metrics


def test_usage_rejects_booleans_negative_counts_unbounded_numbers_and_unknown_currency():
    metrics = cli._normalize_metrics(
        {
            "usage": {"input_tokens": True, "output_tokens": -1, "total_tokens": 2**64},
            "cli_cost": 3,
            "cli_cost_unit": "tokens",
        },
        "codex",
    )
    assert metrics == {}
    assert cli._normalize_metrics(
        {"tokens": {"input": 7, "output": 2, "cache": {"read": 4}}, "cli_cost": 0.2, "cli_cost_unit": "USD"}, "opencode"
    ) == {
        "input_tokens": 7,
        "output_tokens": 2,
        "cache_read_tokens": 4,
        "cost_usd": 0.2,
    }


def test_missing_counter_in_earlier_step_does_not_hide_malformed_later_usage():
    events = [
        {"type": "step_finish", "part": {"tokens": {"input": 3, "total": 3}}},
        {"type": "step_finish", "part": {"tokens": {"input": 2, "output": "invalid", "total": 3}}},
    ]
    assert cli._observed_cli_metrics(events, "opencode", False) == {"input_tokens": 5}


def test_deadline_includes_all_startup_probes(tmp_path, monkeypatch):
    async def fake(*args, **kwargs):
        await asyncio.sleep(0.06)
        return 0, "codex-cli 0.172.0\n", ""

    async def probe(*args, **kwargs):
        await asyncio.sleep(0.06)

    monkeypatch.setattr(cli, "_run_process", fake)
    monkeypatch.setattr(cli, "_verify_codex_sandbox", probe)
    monkeypatch.setattr(cli, "_reject_codex_config", lambda workspace: None)
    agent = AgentConfig(backend="codex", executable=sys.executable)
    model = ModelConfig(name="default", provider="codex")
    with pytest.raises(BackendError, match="^timeout$"):
        asyncio.run(cli.run_agent(agent, "hello", tmp_path, False, model, 0.1))


@pytest.mark.parametrize("event_type", ["error", "turn.failed", "tool_use"])
def test_partial_answer_and_zero_exit_do_not_hide_failed_turn(tmp_path, monkeypatch, event_type):
    async def probe(*args, **kwargs):
        return None

    async def fake(argv, **kwargs):
        if argv[-1] == "--version":
            return 0, "codex-cli 0.172.0\n", ""
        return (
            0,
            json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "partial"}})
            + "\n"
            + json.dumps({"type": event_type, "part": {"state": {"status": "error"}}}),
            "",
        )

    monkeypatch.setattr(cli, "_run_process", fake)
    monkeypatch.setattr(cli, "_verify_codex_sandbox", probe)
    monkeypatch.setattr(cli, "_reject_codex_config", lambda workspace: None)
    agent = AgentConfig(backend="codex", executable=sys.executable)
    model = ModelConfig(name="default", provider="codex")
    with pytest.raises(BackendError, match="^cli_failed$"):
        asyncio.run(cli.run_agent(agent, "hello", tmp_path, False, model, 1))


def test_workspace_with_symlinked_git_metadata_is_rejected(tmp_path):
    repo = tmp_path / "workspace"
    repo.mkdir()
    (repo / ".git").symlink_to(tmp_path / "elsewhere")
    with pytest.raises(BackendError, match="workspace_denied"):
        cli.validate_workspace(str(repo), (repo,))


def test_large_writer_releases_pipes_after_exceeding_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "MAX_OUTPUT_BYTES", 128)
    with pytest.raises(BackendError, match="cli_output_limit"):
        asyncio.run(
            cli._run_process(
                [sys.executable, "-c", "import sys; sys.stdout.buffer.write(bytes(2**20))"],
                cwd=tmp_path,
                env={},
                timeout=2,
            )
        )


async def test_opencode_connection_refusal_stops_waiting_for_cli_retry(tmp_path, monkeypatch):
    import socket

    from infersplice.diagnostics import capture_timeouts

    with socket.socket() as refused:
        refused.bind(("127.0.0.1", 0))
        port = refused.getsockname()[1]
        endpoint = ResolvedEndpoint("test", f"http://127.0.0.1:{port}/v1", None, "local", 600)
        agent = AgentConfig(backend="opencode", models=["test"], executable=sys.executable, locality="local")
        model = ModelConfig(name="fixture", provider="test", endpoint="test")
        stopped = asyncio.Event()
        monkeypatch.setattr(cli, "_bwrap_command", lambda *args: [])

        async def fake_child(argv, *, cwd, **kwargs):
            if argv[-1] == "/bin/true":
                return 0, "", ""
            if argv[-1] == "--version":
                return 0, cli.SUPPORTED_OPENCODE_VERSION, ""
            relay_path = next(argument for argument in argv if argument.endswith("/endpoint.sock"))
            reader, writer = await asyncio.open_unix_connection(relay_path)
            try:
                writer.write(b"POST /v1/chat/completions HTTP/1.1\r\nHost: synthetic\r\nContent-Length: 2\r\n\r\n{}")
                await writer.drain()
                assert await reader.read() == b""
                await asyncio.Event().wait()  # A retry delay in a CLI must not hold the caller until task deadline.
            finally:
                writer.close()
                await writer.wait_closed()
                stopped.set()

        monkeypatch.setattr(cli, "_run_process", fake_child)
        with capture_timeouts() as trace:
            async with asyncio.timeout(3):
                with pytest.raises(BackendError, match="backend_unreachable"):
                    await cli.run_agent(agent, "synthetic", tmp_path, False, model, 600, endpoint)
        assert stopped.is_set()
        assert (trace.http_attempts, trace.http_headers) == (1, 0)


def test_opencode_config_sets_provider_timeout_in_milliseconds(tmp_path):
    model = ModelConfig(name="synthetic", provider="local")
    endpoint = ResolvedEndpoint("local", "http://127.0.0.1:19000/v1", None, "local", 600)
    config = cli._opencode_config(model, endpoint, tmp_path, False)
    timeout_ms = config["provider"]["infersplice"]["options"]["timeout"]
    assert type(timeout_ms) is int
    assert timeout_ms == 600_000
