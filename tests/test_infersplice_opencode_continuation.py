"""Native continuation retains only the selected private conversation state."""

import asyncio
import json
import os
import stat
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from infersplice import cli
from infersplice.config import AgentConfig, AppConfig, ModelConfig, ResolvedEndpoint
from infersplice.errors import BackendError
from infersplice.service import Service
from infersplice.telemetry import TelemetryStore
from frontierease.worker_cleanup import current_cleanup

SESSION = "ses_" + "a" * 26
OTHER_SESSION = "ses_" + "b" * 26


def native_events(session_id=SESSION):
    return [
        {"type": "text", "sessionID": session_id, "part": {"sessionID": session_id, "text": "answer"}},
        {
            "type": "step_finish",
            "sessionID": session_id,
            "part": {"sessionID": session_id, "type": "step-finish", "reason": "stop"},
        },
    ]


def make_service(tmp_path, *, continuation=True, base_url="http://127.0.0.1:19000/v1"):
    (tmp_path / "work").mkdir(exist_ok=True)
    cfg = AppConfig.model_validate(
        {
            "max_parallel": 3,
            "allow_write": True,
            "workspaces": [str(tmp_path)],
            "providers": {"local": {"protocol": "openai-compatible"}},
            "endpoints": {"selected": {"provider": "local", "base_url": base_url, "max_parallel": 3}},
            "models": {"model": {"provider": "local", "endpoint": "selected", "name": "fixture-model"}},
            "agents": {
                "worker": {
                    "backend": "opencode",
                    "locality": "local",
                    "models": ["model"],
                    "max_parallel": 3,
                    "opencode_session_continuation": continuation,
                }
            },
        }
    )
    return Service(cfg, TelemetryStore(tmp_path / "telemetry.sqlite3"))


def arguments(tmp_path, **overrides):
    return {"agent": "worker", "workspace": str(tmp_path / "work"), "prompt": "Synthetic context", **overrides}


def test_native_continuation_configuration_is_opt_in_and_backend_scoped():
    assert not AgentConfig(backend="opencode").opencode_session_continuation
    with pytest.raises(ValidationError, match="requires the OpenCode backend"):
        AgentConfig(backend="codex", opencode_session_continuation=True)


def test_session_cut_at_output_limit_is_reported_as_resumable_output_limit():
    events = native_events()
    events[1]["part"]["reason"] = "length"
    with pytest.raises(BackendError, match="output_limit") as raised:
        cli._parse_cli_output("\n".join(json.dumps(event) for event in events), "opencode", 0, capture_session=True)
    assert raised.value.session_id == events[1]["sessionID"]


@pytest.mark.parametrize("corruption", ["missing", "malformed", "mismatch", "part", "invalid"])
def test_only_consistent_completed_native_session_ids_are_trusted(corruption):
    events = native_events()
    if corruption == "missing":
        events.pop()
    elif corruption == "malformed":
        events[1]["sessionID"] = "ses_untrusted/../raw"
    elif corruption == "mismatch":
        events[0]["sessionID"] = OTHER_SESSION
    elif corruption == "part":
        events[1]["part"]["sessionID"] = OTHER_SESSION
    else:
        events.append("invalid-event")
    with pytest.raises(BackendError, match="opencode_invalid_session"):
        cli._parse_cli_output("\n".join(json.dumps(event) for event in events), "opencode", 0, capture_session=True)


def test_native_identity_is_internal_and_stateless_parser_stays_compatible():
    output = "\n".join(json.dumps(event) for event in native_events())
    assert cli._parse_cli_output(output, "opencode", 0).session_id is None
    result = cli._parse_cli_output(output, "opencode", 0, capture_session=True)
    assert result.session_id == SESSION and result.text == "answer"


async def test_native_handle_rotates_with_same_private_data_and_endpoint_admission(tmp_path, monkeypatch):
    service = make_service(tmp_path)
    calls = []

    async def worker(*args, **kwargs):
        directory = kwargs["opencode_data_directory"]
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700
        assert service._active["total"] == service._active[("endpoint", "selected")] == 1
        assert kwargs["endpoint"].base_url == "http://127.0.0.1:19000/v1"
        calls.append(kwargs)
        (directory / "context").write_text("synthetic saved conversation")
        return cli.AgentResult("answer", "1.2.21", {}, session_id=SESSION)

    monkeypatch.setattr(cli, "run_agent", worker)
    try:
        first = await service.execute("delegate", arguments(tmp_path))
        second = await service.execute("delegate", arguments(tmp_path, session_handle=first["session_handle"]))
        assert first["ok"] and second["ok"] and first["session_handle"] != second["session_handle"]
        assert calls[0]["resume_session_id"] is None and calls[1]["resume_session_id"] == SESSION
        assert calls[0]["opencode_data_directory"] == calls[1]["opencode_data_directory"]
        replay = await service.execute("delegate", arguments(tmp_path, session_handle=first["session_handle"]))
        assert replay["error"]["code"] == "unknown_session_handle"
        assert SESSION not in json.dumps([first, second, replay])
        assert SESSION.encode() not in service.telemetry.path.read_bytes()
    finally:
        service.close()
    assert not calls[0]["opencode_data_directory"].exists()


async def test_new_native_conversations_and_other_services_do_not_share_state(tmp_path, monkeypatch):
    service, other = make_service(tmp_path), make_service(tmp_path)
    worker = AsyncMock(return_value=cli.AgentResult("answer", "1.2.21", {}, session_id=SESSION))
    monkeypatch.setattr(cli, "run_agent", worker)
    try:
        first = await service.execute("delegate", arguments(tmp_path))
        second = await service.execute("delegate", arguments(tmp_path))
        assert first["session_handle"] != second["session_handle"]
        roots = [call.kwargs["opencode_data_directory"] for call in worker.call_args_list]
        assert roots[0] != roots[1]
        rejected = await other.execute("delegate", arguments(tmp_path, session_handle=first["session_handle"]))
        assert rejected["error"]["code"] == "unknown_session_handle" and worker.await_count == 2
    finally:
        service.close()
        other.close()


@pytest.mark.parametrize(
    "change", ["workspace", "write", "model", "endpoint", "resolved_url", "credential", "tls", "egress"]
)
async def test_native_continuation_cannot_change_its_original_authority(tmp_path, monkeypatch, change):
    monkeypatch.setenv("SYNTHETIC_ENDPOINT", "http://127.0.0.1:19000/v1")
    monkeypatch.setenv("SYNTHETIC_CREDENTIAL", "synthetic-first-key")
    service = make_service(tmp_path, base_url="${SYNTHETIC_ENDPOINT}")
    service.config.endpoints["selected"] = service.config.endpoints["selected"].model_copy(
        update={"api_key_env": "SYNTHETIC_CREDENTIAL"}
    )
    worker = AsyncMock(return_value=cli.AgentResult("answer", "1.2.21", {}, session_id=SESSION))
    monkeypatch.setattr(cli, "run_agent", worker)
    try:
        first = await service.execute("delegate", arguments(tmp_path))
        candidate = arguments(tmp_path, session_handle=first["session_handle"])
        if change == "workspace":
            (tmp_path / "other").mkdir()
            candidate["workspace"] = str(tmp_path / "other")
        elif change == "write":
            candidate["write"] = True
        elif change == "model":
            service.config.models["other"] = service.config.models["model"]
            service.config.agents["worker"].models.append("other")
            candidate["model"] = "other"
        elif change == "endpoint":
            service.config.endpoints["selected"] = service.config.endpoints["selected"].model_copy(
                update={"max_parallel": 2}
            )
        elif change == "resolved_url":
            monkeypatch.setenv("SYNTHETIC_ENDPOINT", "http://127.0.0.1:19001/v1")
        elif change == "credential":
            monkeypatch.setenv("SYNTHETIC_CREDENTIAL", "synthetic-second-key")
        elif change == "egress":
            service.config.agents["worker"] = service.config.agents["worker"].model_copy(
                update={"locality": "external"}
            )
            service.config.endpoints["selected"] = service.config.endpoints["selected"].model_copy(
                update={"locality": "external", "base_url": "https://192.0.2.1/v1"}
            )
            candidate["allow_external"] = True
        else:
            # A change in the configured transport policy is part of the scope even on loopback.
            service.config.endpoints["selected"] = service.config.endpoints["selected"].model_copy(
                update={"connect_timeout_seconds": 2.0}
            )
        denied = await service.execute("delegate", candidate)
        assert denied["error"]["code"] == "unknown_session_handle" and worker.await_count == 1
    finally:
        service.close()


async def test_stateless_native_mode_does_not_create_or_accept_continuation(tmp_path, monkeypatch):
    service = make_service(tmp_path, continuation=False)
    worker = AsyncMock(return_value=cli.AgentResult("answer", "1.2.21", {}, session_id=SESSION))
    monkeypatch.setattr(cli, "run_agent", worker)
    first = await service.execute("delegate", arguments(tmp_path))
    assert first["ok"] and "session_handle" not in first
    assert "opencode_data_directory" not in worker.call_args.kwargs and not service._native_states
    denied = await service.execute("delegate", arguments(tmp_path, session_handle="a" * 48))
    assert denied["error"]["code"] == "acp_continuation_disabled"
    service.close()


@pytest.mark.parametrize("failure", ["error", "cancel", "invalid_session"])
@pytest.mark.parametrize("resume", [False, True])
async def test_failed_or_cancelled_native_state_is_deleted_and_handle_consumed(tmp_path, monkeypatch, failure, resume):
    service = make_service(tmp_path)
    worker = AsyncMock(return_value=cli.AgentResult("answer", "1.2.21", {}, session_id=SESSION))
    monkeypatch.setattr(cli, "run_agent", worker)
    args = arguments(tmp_path)
    if resume:
        args["session_handle"] = (await service.execute("delegate", args))["session_handle"]
    if failure == "invalid_session":
        worker.return_value = cli.AgentResult("answer", "1.2.21", {}, session_id="untrusted-raw-id")
    else:
        worker.side_effect = asyncio.CancelledError() if failure == "cancel" else BackendError("cli_failed")
    try:
        if failure == "cancel":
            with pytest.raises(asyncio.CancelledError):
                await service.execute("delegate", args)
        else:
            assert not (await service.execute("delegate", args))["ok"]
        assert not service._native_states and not service._sessions
        for call in worker.call_args_list:
            assert not call.kwargs["opencode_data_directory"].exists()
        if resume:
            assert (await service.execute("delegate", args))["error"]["code"] == "unknown_session_handle"
    finally:
        service.close()


async def test_native_state_expires_without_another_request(tmp_path, monkeypatch):
    monkeypatch.setattr("infersplice.service._SESSION_TTL_SECONDS", 0.02)
    service = make_service(tmp_path)
    worker = AsyncMock(return_value=cli.AgentResult("answer", "1.2.21", {}, session_id=SESSION))
    monkeypatch.setattr(cli, "run_agent", worker)
    try:
        await service.execute("delegate", arguments(tmp_path))
        directory = worker.call_args.kwargs["opencode_data_directory"]
        await asyncio.sleep(0.06)
        assert not directory.exists() and not service._sessions and not service._native_states
    finally:
        service.close()


async def test_native_state_eviction_is_bounded_and_deletes_old_conversation(tmp_path, monkeypatch):
    monkeypatch.setattr("infersplice.service._SESSION_LIMIT", 2)
    service = make_service(tmp_path)
    worker = AsyncMock(return_value=cli.AgentResult("answer", "1.2.21", {}, session_id=SESSION))
    monkeypatch.setattr(cli, "run_agent", worker)
    try:
        first = await service.execute("delegate", arguments(tmp_path))
        old_directory = worker.call_args.kwargs["opencode_data_directory"]
        for _ in range(2):
            assert (await service.execute("delegate", arguments(tmp_path)))["ok"]
        assert len(service._native_states) == len(service._sessions) == 2
        assert not old_directory.exists()
        assert (await service.execute("delegate", arguments(tmp_path, session_handle=first["session_handle"])))[
            "error"
        ]["code"] == "unknown_session_handle"
    finally:
        service.close()


async def test_unconfirmed_cleanup_quarantines_state_and_counts_towards_capacity(tmp_path, monkeypatch):
    monkeypatch.setattr("infersplice.service._SESSION_LIMIT", 1)
    service = make_service(tmp_path)
    observed = {}

    async def worker(*_args, **kwargs):
        observed.update(directory=kwargs["opencode_data_directory"], cleanup=current_cleanup())
        observed["cleanup"].started()
        raise BackendError("cli_cleanup_timeout")

    monkeypatch.setattr(cli, "run_agent", worker)
    result = await service.execute("delegate", arguments(tmp_path))
    assert result["error"]["code"] == "cli_cleanup_timeout" and not service._sessions
    assert observed["directory"].exists()
    blocked = await service.execute("delegate", arguments(tmp_path))
    assert blocked["error"]["code"] == "opencode_session_capacity"
    service.close()
    assert observed["directory"].exists()
    observed["cleanup"].finished()
    service.close()
    assert not observed["directory"].exists()


async def test_close_during_active_native_turn_waits_to_delete_state(tmp_path, monkeypatch):
    service = make_service(tmp_path)
    started, release = asyncio.Event(), asyncio.Event()
    observed = {}

    async def worker(*_args, **kwargs):
        observed["directory"] = kwargs["opencode_data_directory"]
        started.set()
        await release.wait()
        assert observed["directory"].exists()
        return cli.AgentResult("answer", "1.2.21", {}, session_id=SESSION)

    monkeypatch.setattr(cli, "run_agent", worker)
    task = asyncio.create_task(service.execute("delegate", arguments(tmp_path)))
    await started.wait()
    service.close()
    assert observed["directory"].exists()
    release.set()
    result = await task
    assert result["error"]["code"] == "service_closed" and not observed["directory"].exists()


@pytest.mark.parametrize("boundary", ["service", "cli"])
async def test_external_cancel_wins_when_native_completion_is_ready(tmp_path, monkeypatch, boundary):
    loop = asyncio.get_running_loop()
    complete = loop.create_future()
    entered = asyncio.Event()
    observed = {}

    async def worker(*_args, **kwargs):
        observed.update(kwargs)
        entered.set()
        return await complete

    service = make_service(tmp_path)
    if boundary == "service":
        monkeypatch.setattr(cli, "run_agent", worker)
        request = asyncio.create_task(service.execute("delegate", arguments(tmp_path)))
    else:
        monkeypatch.setattr(cli, "_run_agent", worker)
        request = asyncio.create_task(
            cli.run_agent(
                service.config.agents["worker"],
                "Synthetic context",
                tmp_path / "work",
                False,
                service.config.models["model"],
                10,
            )
        )
    try:
        await entered.wait()
        # Both callbacks are ready before the suspended request can resume. On Python 3.11,
        # wait_for can swallow this cancellation after its child concurrently completes.
        loop.call_soon(complete.set_result, cli.AgentResult("answer", "1.2.21", {}, session_id=SESSION))
        loop.call_soon(request.cancel)
        with pytest.raises(asyncio.CancelledError):
            await request
        assert not service._sessions and not service._native_states
        if boundary == "service":
            assert not observed["opencode_data_directory"].exists()
    finally:
        service.close()


async def test_native_cli_reuses_only_data_mount_and_refreshes_config_cache(tmp_path, monkeypatch):
    workspace, data = tmp_path / "work", tmp_path / "data"
    workspace.mkdir()
    data.mkdir(mode=0o700)
    calls = []

    async def process(argv, **kwargs):
        if argv[-1] == "/bin/true":
            return 0, "", ""
        if argv[-1] == "--version":
            return 0, "1.2.21", ""
        calls.append((argv, kwargs["env"]))
        assert ["--bind", str(data), str(data)] == argv[1:4]
        return 0, "\n".join(json.dumps(event) for event in native_events()), ""

    @asynccontextmanager
    async def relay(*_args, **_kwargs):
        yield

    monkeypatch.setattr(cli, "_bwrap_command", lambda *_args: ["synthetic-bwrap", "--"])
    monkeypatch.setattr(cli, "_run_process", process)
    monkeypatch.setattr(cli, "_endpoint_relay", relay)
    agent = AgentConfig(
        backend="opencode", executable="/usr/bin/true", locality="local", opencode_session_continuation=True
    )
    model = ModelConfig(provider="synthetic", name="fixture-model")
    endpoint = ResolvedEndpoint("synthetic", "http://127.0.0.1:19000/v1", None, "local", 20)
    for session in (None, SESSION):
        result = await cli.run_agent(
            agent,
            "Synthetic question",
            workspace,
            False,
            model,
            20,
            endpoint,
            resume_session_id=session,
            opencode_data_directory=data,
        )
        assert result.session_id == SESSION
    assert "--session" not in calls[0][0] and calls[1][0][-2:] == ["--session", SESSION]
    for _argv, env in calls:
        assert env["XDG_DATA_HOME"] == str(data)
        for key in ("HOME", "OPENCODE_TEST_HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME"):
            assert not Path(env[key]).exists()
        assert not any(key in env for key in ("HTTP_PROXY", "HTTPS_PROXY", "CODEX_HOME"))
    assert calls[0][1]["XDG_CONFIG_HOME"] != calls[1][1]["XDG_CONFIG_HOME"]


@pytest.mark.parametrize("unsafe", ["symlink", "permissions", "workspace"])
def test_native_state_directory_rejects_unsafe_mounts(tmp_path, unsafe):
    workspace, data = tmp_path / "work", tmp_path / "data"
    workspace.mkdir()
    data.mkdir(mode=0o700)
    selected = data
    if unsafe == "symlink":
        selected = tmp_path / "alias"
        selected.symlink_to(data, target_is_directory=True)
    elif unsafe == "permissions":
        os.chmod(data, 0o755)
    else:
        selected = workspace
        os.chmod(workspace, 0o700)
    with pytest.raises(BackendError, match="opencode_session_state_unsafe"):
        cli._opencode_state_directory(selected, workspace)
