"""Exercise the shared queue at MCP dispatch and worker cleanup boundaries."""

import asyncio
import json
from contextlib import AsyncExitStack
from pathlib import Path

import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from frontierease import api, cli
from frontierease.config import AppConfig
from frontierease.errors import BackendError
from frontierease.mcp_server import make_server
from frontierease.service import Service
from frontierease.telemetry import TelemetryStore
from frontierease.worker_cleanup import current_cleanup


def settings(root, *, queue=1):
    work = root / "work"
    work.mkdir(exist_ok=True)
    routes = ["qwen", "deepseek"]
    return AppConfig.model_validate(
        {
            "workspaces": [str(work)],
            "allow_write": True,
            "job_queue_timeout_seconds": queue,
            "providers": {alias: {} for alias in routes},
            "endpoints": {
                alias: {"provider": alias, "base_url": f"http://127.0.0.1:{port}/v1", "max_parallel": 1}
                for alias, port in zip(routes, [41001, 41002])
            },
            "models": {alias: {"provider": alias, "endpoint": alias, "name": alias} for alias in routes},
            "agents": {alias: {"backend": "opencode", "locality": "local", "models": [alias]} for alias in routes},
            "shared_scheduling": {
                "state_directory": str(root / "state"),
                "group_limits": {"qwen-account": 1},
                "providers": {"qwen": ["qwen-account"]},
            },
        }
    )


def decode(result):
    return json.loads(result.content[0].text)


async def test_two_mcp_clients_queue_for_one_endpoint_but_can_use_another(tmp_path, monkeypatch):
    config = settings(tmp_path)
    assert config.timeout_profile == "development" and config.timeout_seconds == 600
    assert config.agents["qwen"].timeout_seconds == 600
    assert config.endpoints["qwen"].read_timeout_seconds == 240
    journal = tmp_path / "telemetry.sqlite3"
    first, second = Service(config, TelemetryStore(journal)), Service(config, TelemetryStore(journal))
    entered, finish = asyncio.Event(), asyncio.Event()
    worker_timeouts = []

    async def hold(_config, model, _prompt, **_kwargs):
        if model == "qwen":
            entered.set()
            await finish.wait()
        return {"result": model}

    async def run(_agent, _prompt, _workspace, _write, model, timeout, **_kwargs):
        worker_timeouts.append(timeout)
        return cli.AgentResult(model.name, None, {})

    monkeypatch.setattr(api, "ask", hold)
    monkeypatch.setattr(cli, "run_agent", run)
    try:
        async with AsyncExitStack() as stack:
            one = await stack.enter_async_context(create_connected_server_and_client_session(make_server(first)))
            two = await stack.enter_async_context(create_connected_server_and_client_session(make_server(second)))
            request = asyncio.create_task(one.call_tool("ask", {"model": "qwen", "prompt": "Fixture"}))
            await asyncio.wait_for(entered.wait(), 1)
            item = decode(
                await two.call_tool(
                    "delegate_async",
                    {
                        "agent": "qwen",
                        "workspace": str(tmp_path / "work"),
                        "prompt": "Fixture",
                    },
                )
            )
            independent = await two.call_tool("ask", {"model": "deepseek", "prompt": "Fixture"})
            assert decode(independent)["result"] == "deepseek"
            assert worker_timeouts == []
            foreign = decode(await one.call_tool("job_result", {"job_id": item["job_id"]}))
            assert foreign["error"]["code"] == "job_not_found"
            finish.set()
            assert decode(await request)["ok"]
            result = decode(await two.call_tool("wait_job", {"job_id": item["job_id"], "timeout_seconds": 1}))
            assert result["status"] == "succeeded" and result["metrics"]["queue_ms"] >= 0
            assert worker_timeouts == [600]
    finally:
        finish.set()
        first.close()
        second.close()


async def test_unconfirmed_worker_cleanup_quarantines_only_conflicting_requests(tmp_path, monkeypatch):
    config = settings(tmp_path, queue=0.1)
    service = Service(config, TelemetryStore(tmp_path / "journal.sqlite3"))

    async def unfinished(*_args, **_kwargs):
        current_cleanup().started()
        raise BackendError("cli_cleanup_timeout")

    async def echo(_config, model, _prompt, **_kwargs):
        return {"result": model}

    monkeypatch.setattr(cli, "run_agent", unfinished)
    monkeypatch.setattr(api, "ask", echo)
    try:
        result = await service.execute(
            "delegate",
            {
                "agent": "qwen",
                "workspace": str(tmp_path / "work"),
                "prompt": "Fixture",
                "write": True,
            },
        )
        assert result["error"]["code"] == "cli_cleanup_timeout"
        refused = await service.execute("ask", {"model": "qwen", "prompt": "Fixture"})
        assert refused["error"]["code"] == "scheduler_quarantined"
        assert (await service.execute("ask", {"model": "deepseek", "prompt": "Fixture"}))["ok"]
    finally:
        service.close()


def test_shared_catalogue_cannot_be_in_a_worker_workspace(tmp_path):
    config = settings(tmp_path).model_dump()
    config["shared_scheduling"]["state_directory"] = Path(config["workspaces"][0]) / "state"
    with pytest.raises(ValueError, match="outside approved workspaces"):
        AppConfig.model_validate(config)


async def test_two_stdio_processes_share_admission_and_run_on_free_endpoint(tmp_path):
    import sys

    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    qwen_started, release_qwen = asyncio.Event(), asyncio.Event()
    requests = []

    async def respond(reader, writer):
        try:
            header = await reader.readuntil(b"\r\n\r\n")
            target = header.split(b" ", 2)[1].split(b"/")[1].decode()
            length = next(
                int(line.split(b":")[1])
                for line in header.split(b"\r\n")
                if line.lower().startswith(b"content-length:")
            )
            await reader.readexactly(length)
            requests.append(target)
            if target == "qwen" and requests.count("qwen") == 1:
                qwen_started.set()
                await release_qwen.wait()
            body = json.dumps({"choices": [{"message": {"content": target}, "finish_reason": "stop"}]}).encode()
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\nContent-Length: "
                + str(len(body)).encode()
                + b"\r\n\r\n"
                + body
            )
            await writer.drain()
        finally:
            writer.close()

    listener = await asyncio.start_server(respond, "127.0.0.1", 0)
    port = listener.sockets[0].getsockname()[1]
    config = settings(tmp_path, queue=4).model_dump(mode="json", exclude_none=True)
    for key in ("qwen", "deepseek"):
        config["endpoints"][key]["base_url"] = f"http://127.0.0.1:{port}/{key}/v1"
    config_path = tmp_path / "fixture.json"
    config_path.write_text(json.dumps(config))
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "frontierease", "--config", str(config_path)],
        env={"XDG_STATE_HOME": str(tmp_path / "telemetry")},
    )
    async with listener, AsyncExitStack() as stack:
        clients = []
        for _ in range(2):
            stream = await stack.enter_async_context(stdio_client(params))
            client = await stack.enter_async_context(ClientSession(*stream))
            await client.initialize()
            clients.append(client)
        one, two = clients
        first = asyncio.create_task(one.call_tool("ask", {"model": "qwen", "prompt": "Fixture"}))
        await asyncio.wait_for(qwen_started.wait(), 4)
        second = asyncio.create_task(two.call_tool("ask", {"model": "qwen", "prompt": "Fixture"}))
        try:
            other = await asyncio.wait_for(two.call_tool("ask", {"model": "deepseek", "prompt": "Fixture"}), 3)
            assert decode(other)["result"] == "deepseek"
            assert requests == ["qwen", "deepseek"] and not second.done()
        finally:
            release_qwen.set()
            results = await asyncio.wait_for(asyncio.gather(first, second), 5)
        assert [decode(item)["result"] for item in results] == ["qwen", "qwen"]
        assert requests == ["qwen", "deepseek", "qwen"]
