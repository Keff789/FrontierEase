"""Server-scoped ACP continuation handles bind prior context to its original authority."""

import asyncio
import hashlib
import json
import shutil
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from infersplice import cli, mcp_server
from infersplice.config import AppConfig
from infersplice.errors import BackendError
from infersplice.jobs import JobManager
from infersplice.service import Service
from infersplice.telemetry import TelemetryStore

RAW_SESSION = "private-agent-session-sentinel"


def make_service(tmp_path: Path, *, continuation: bool = True, backend: str = "acp") -> Service:
    workspace = tmp_path / "work"
    workspace.mkdir(exist_ok=True)
    agents = {
        "worker": {
            "backend": backend,
            "locality": "local" if backend == "acp" else "external",
            "models": ["model"],
        }
    }
    if backend == "acp":
        agents["worker"].update(
            executable="/usr/bin/python3",
            acp_executable_sha256="0" * 64,
            acp_session_continuation=continuation,
        )
    cfg = AppConfig.model_validate(
        {
            "providers": {"official": {"protocol": "cli"}},
            "models": {"model": {"provider": "official", "name": "default"}},
            "agents": agents,
            "workspaces": [str(tmp_path)],
            "allow_write": True,
        }
    )
    return Service(cfg, TelemetryStore(tmp_path / "telemetry.sqlite3"))


def arguments(tmp_path: Path, **overrides):
    return {
        "agent": "worker",
        "model": "model",
        "workspace": str(tmp_path / "work"),
        "prompt": "Synthetic context",
        **overrides,
    }


async def test_handle_rotates_and_raw_agent_identity_stays_internal(tmp_path, monkeypatch):
    service = make_service(tmp_path)
    worker = AsyncMock(return_value=cli.AgentResult("answer", None, {}, session_id=RAW_SESSION))
    monkeypatch.setattr(cli, "run_agent", worker)
    first = await service.execute("delegate", arguments(tmp_path))
    handle = first["session_handle"]
    assert first["ok"] and len(handle) == 48
    assert RAW_SESSION not in json.dumps(first)
    assert RAW_SESSION not in service.telemetry.path.read_bytes().decode("latin1")
    resumed = await service.execute("delegate", arguments(tmp_path, session_handle=handle))
    assert resumed["ok"] and resumed["session_handle"] != handle
    assert worker.call_args.kwargs["resume_session_id"] == RAW_SESSION
    rejected = await service.execute("delegate", arguments(tmp_path, session_handle=handle))
    assert rejected["error"]["code"] == "unknown_session_handle"
    assert worker.await_count == 2


@pytest.mark.parametrize("change", ["workspace", "write", "agent", "model", "config"])
async def test_continuation_cannot_cross_the_original_scope(tmp_path, monkeypatch, change):
    service = make_service(tmp_path)
    worker = AsyncMock(return_value=cli.AgentResult("answer", None, {}, session_id=RAW_SESSION))
    monkeypatch.setattr(cli, "run_agent", worker)
    args = arguments(tmp_path)
    handle = (await service.execute("delegate", args))["session_handle"]
    candidate = {**args, "session_handle": handle}
    if change == "workspace":
        other = tmp_path / "other"
        other.mkdir()
        candidate["workspace"] = str(other)
    elif change == "write":
        candidate["write"] = True
    elif change == "agent":
        service.config.agents["other"] = service.config.agents["worker"]
        candidate["agent"] = "other"
    elif change == "model":
        service.config.models["other"] = service.config.models["model"]
        service.config.agents["worker"].models.append("other")
        candidate["model"] = "other"
    else:
        service.config.agents["worker"] = service.config.agents["worker"].model_copy(
            update={"acp_args": ["different-operator-command"]}
        )
    result = await service.execute("delegate", candidate)
    assert result["error"]["code"] == "unknown_session_handle"
    assert worker.await_count == 1
    assert RAW_SESSION not in repr(result)


async def test_handle_is_local_to_one_service_and_expires(tmp_path, monkeypatch):
    service = make_service(tmp_path)
    worker = AsyncMock(return_value=cli.AgentResult("answer", None, {}, session_id=RAW_SESSION))
    monkeypatch.setattr(cli, "run_agent", worker)
    handle = (await service.execute("delegate", arguments(tmp_path)))["session_handle"]
    other = make_service(tmp_path)
    args = arguments(tmp_path, session_handle=handle)
    assert (await other.execute("delegate", args))["error"]["code"] == "unknown_session_handle"
    fake_clock = SimpleNamespace(monotonic=lambda: time.monotonic() + 3601, perf_counter=time.perf_counter)
    monkeypatch.setattr("infersplice.service.time", fake_clock)
    assert (await service.execute("delegate", args))["error"]["code"] == "unknown_session_handle"
    assert worker.await_count == 1


@pytest.mark.parametrize("continuation,backend", [(False, "acp"), (False, "codex")])
async def test_continuation_is_opt_in_for_acp_only(tmp_path, monkeypatch, continuation, backend):
    service = make_service(tmp_path, continuation=continuation, backend=backend)
    worker = AsyncMock(return_value=cli.AgentResult("answer", None, {}, session_id=RAW_SESSION))
    monkeypatch.setattr(cli, "run_agent", worker)
    args = arguments(tmp_path, allow_external=True)
    first = await service.execute("delegate", args)
    assert first["ok"] and "session_handle" not in first
    denied = await service.execute("delegate", {**args, "session_handle": "a" * 48})
    assert denied["error"]["code"] == "acp_continuation_disabled"
    assert worker.await_count == 1


@pytest.mark.parametrize("failure", ["error", "cancel"])
async def test_failed_or_cancelled_continuation_cannot_be_replayed(tmp_path, monkeypatch, failure):
    service = make_service(tmp_path)
    worker = AsyncMock(return_value=cli.AgentResult("answer", None, {}, session_id=RAW_SESSION))
    monkeypatch.setattr(cli, "run_agent", worker)
    handle = (await service.execute("delegate", arguments(tmp_path)))["session_handle"]
    args = arguments(tmp_path, session_handle=handle)
    worker.side_effect = BackendError("acp_failed") if failure == "error" else asyncio.CancelledError()
    if failure == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await service.execute("delegate", args)
    else:
        result = await service.execute("delegate", args)
        assert result["error"]["code"] == "acp_failed"
    assert (await service.execute("delegate", args))["error"]["code"] == "unknown_session_handle"
    assert worker.await_count == 2


@pytest.mark.parametrize("parallel", [1, 2])
async def test_concurrent_use_of_one_handle_executes_once(tmp_path, monkeypatch, parallel):
    service = make_service(tmp_path)
    service.config = service.config.model_copy(update={"max_parallel": parallel})
    service.config.agents["worker"] = service.config.agents["worker"].model_copy(update={"max_parallel": parallel})
    worker = AsyncMock(return_value=cli.AgentResult("answer", None, {}, session_id=RAW_SESSION))
    monkeypatch.setattr(cli, "run_agent", worker)
    handle = (await service.execute("delegate", arguments(tmp_path)))["session_handle"]
    started, release = asyncio.Event(), asyncio.Event()

    async def hold(*_args, **_kwargs):
        started.set()
        await release.wait()
        return cli.AgentResult("continued", None, {}, session_id=RAW_SESSION)

    worker.side_effect = hold
    args = arguments(tmp_path, session_handle=handle)
    task = asyncio.create_task(service.execute("delegate", args))
    await started.wait()
    try:
        busy = await service.execute("delegate", args)
        assert busy["error"]["code"] == ("busy" if parallel == 1 else "unknown_session_handle")
    finally:
        release.set()
    assert (await task)["ok"]
    assert (await service.execute("delegate", args))["error"]["code"] == "unknown_session_handle"
    assert worker.await_count == 2


async def test_compact_job_mcp_results_preserve_opaque_continuation_handle(tmp_path, monkeypatch):
    service = make_service(tmp_path)
    worker = AsyncMock(return_value=cli.AgentResult("answer", None, {}, session_id=RAW_SESSION))
    monkeypatch.setattr(cli, "run_agent", worker)
    jobs = JobManager.for_service(service)
    try:
        async with create_connected_server_and_client_session(mcp_server.make_server(service, jobs=jobs)) as client:
            first = json.loads((await client.call_tool("delegate_blocking", arguments(tmp_path))).content[0].text)
            resumed = json.loads(
                (await client.call_tool("delegate_async", arguments(tmp_path, session_handle=first["session_handle"])))
                .content[0]
                .text
            )
            waited = json.loads((await client.call_tool("wait_job", {"job_id": resumed["job_id"]})).content[0].text)
            assert waited["status"] == "succeeded"
            assert waited["session_handle"] != first["session_handle"]
            assert RAW_SESSION not in json.dumps(waited)
    finally:
        await jobs.close()


@pytest.mark.skipif(sys.platform != "linux" or not shutil.which("bwrap"), reason="Linux Bubblewrap required")
@pytest.mark.parametrize("resumable", [True, False])
async def test_real_acp_stdio_loads_prior_session_in_a_new_process(tmp_path, resumable):
    service = make_service(tmp_path)
    workspace = tmp_path / "work"
    script = workspace / "agent.py"
    script.write_text(
        """import json,sys
loaded = False
for line in sys.stdin:
    req=json.loads(line)
    method=req['method']
    if method=='initialize':
        result={'protocolVersion':1,'agentCapabilities':{'loadSession':CAPABILITY}}
    elif method=='session/new':
        result={'sessionId':'private-wire-session'}
    elif method=='session/load':
        assert req['params']['sessionId']=='private-wire-session'
        loaded=True
        result={}
    elif method=='session/prompt':
        message={'jsonrpc':'2.0','method':'session/update','params':{'sessionId':'private-wire-session','update':{
            'sessionUpdate':'agent_message_chunk','content':{'type':'text','text':'continued' if loaded else 'fresh'}}}}
        print(json.dumps(message),flush=True)
        result={'stopReason':'end_turn'}
    else: continue
    print(json.dumps({'jsonrpc':'2.0','id':req['id'],'result':result}),flush=True)
""".replace("CAPABILITY", repr(resumable))
    )
    executable = Path("/usr/bin/python3").resolve()
    with executable.open("rb") as stream:
        pin = hashlib.file_digest(stream, "sha256").hexdigest()
    service.config.agents["worker"] = service.config.agents["worker"].model_copy(
        update={"executable": str(executable), "acp_args": ["-I", str(script)], "acp_executable_sha256": pin}
    )
    fresh = await service.execute("delegate", arguments(tmp_path))
    assert fresh["ok"] and fresh["result"] == "fresh", fresh
    resumed = await service.execute("delegate", arguments(tmp_path, session_handle=fresh["session_handle"]))
    if resumable:
        assert resumed["ok"] and resumed["result"] == "continued", resumed
    else:
        assert resumed["error"]["code"] == "acp_resume_failed"
        assert "result" not in resumed
    assert "private-wire-session" not in json.dumps(resumed)


@pytest.mark.parametrize("raw_id", ["", "x" * 4097, "line\nbreak"])
async def test_untrusted_raw_session_ids_are_bounded_without_echoing(tmp_path, monkeypatch, raw_id):
    service = make_service(tmp_path)
    worker = AsyncMock(return_value=cli.AgentResult("answer", None, {}, session_id=raw_id))
    monkeypatch.setattr(cli, "run_agent", worker)
    result = await service.execute("delegate", arguments(tmp_path))
    assert result["error"]["code"] == "acp_invalid_session"
    assert "session_handle" not in result and "result" not in result
    assert not service._sessions


async def test_session_handle_retention_is_bounded(tmp_path, monkeypatch):
    service = make_service(tmp_path)
    worker = AsyncMock(return_value=cli.AgentResult("answer", None, {}, session_id=RAW_SESSION))
    monkeypatch.setattr(cli, "run_agent", worker)
    monkeypatch.setattr("infersplice.service._SESSION_LIMIT", 2)
    first = (await service.execute("delegate", arguments(tmp_path)))["session_handle"]
    for _ in range(2):
        await service.execute("delegate", arguments(tmp_path))
    assert len(service._sessions) == 2
    result = await service.execute("delegate", arguments(tmp_path, session_handle=first))
    assert result["error"]["code"] == "unknown_session_handle"
    assert worker.await_count == 3
