"""Transport lifecycle and privacy regressions without a real coding runtime."""

import asyncio
import json
import sys
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from mcp import types

from infersplice import __main__ as entrypoint
from infersplice import cli_bridge, mcp_server
from infersplice.config import AppConfig
from infersplice.errors import BackendError


def service_stub():
    return SimpleNamespace(
        config=AppConfig(),
        list_models=Mock(return_value={"models": []}),
        list_agents=Mock(return_value={"agents": []}),
        list_providers=Mock(return_value={"providers": []}),
        health_check=Mock(return_value={"ok": True}),
        report_feedback=Mock(return_value={"ok": True}),
        report_issue=Mock(return_value={"ok": True}),
        execute=AsyncMock(return_value={"ok": True, "result": "synthetic answer"}),
    )


async def call(server, name, arguments):
    request = types.CallToolRequest(
        method="tools/call", params=types.CallToolRequestParams(name=name, arguments=arguments)
    )
    return (await server.request_handlers[types.CallToolRequest](request)).root


@pytest.mark.parametrize(
    "name,arguments",
    [
        ("unknown_private_tool", {"prompt": "synthetic-private-canary"}),
        ("ask", {"model": "selected", "prompt": "synthetic-private-canary", "command": "private-command"}),
        ("delegate", {"agent": "selected", "workspace": "/synthetic", "prompt": "private", "write": "yes"}),
        ("list_models", {"secret": "synthetic-private-canary"}),
    ],
)
async def test_mcp_sdk_handler_rejects_invalid_requests_before_dispatch_without_echoing(name, arguments):
    service = service_stub()
    result = await call(mcp_server.make_server(service), name, arguments)
    assert result.isError
    assert json.loads(result.content[0].text) == {"ok": False, "error": {"code": "invalid_arguments"}}
    assert "private" not in result.content[0].text
    service.execute.assert_not_awaited()
    service.list_models.assert_not_called()


@pytest.mark.parametrize(
    "failure,code",
    [
        (BackendError("backend_timeout"), "backend_timeout"),
        (RuntimeError("synthetic-private-canary"), "internal_error"),
    ],
)
async def test_mcp_sdk_handler_redacts_backend_and_internal_failures(failure, code):
    service = service_stub()
    service.execute.side_effect = failure
    result = await call(mcp_server.make_server(service), "ask", {"model": "selected", "prompt": "synthetic"})
    assert result.isError
    assert json.loads(result.content[0].text) == {"ok": False, "error": {"code": code}}
    assert "private" not in result.content[0].text


async def test_mcp_sdk_handler_preserves_cancellation_and_successful_reader_results():
    service = service_stub()
    server = mcp_server.make_server(service)
    discovery = await server.request_handlers[types.ListToolsRequest](types.ListToolsRequest(method="tools/list"))
    assert {tool.name for tool in discovery.root.tools} == {
        "ask",
        "delegate",
        "delegate_async",
        "delegate_blocking",
        "wait_job",
        "wait_jobs",
        "cancel_job",
        "job_result",
        "health_check",
        "probe_endpoint",
        "list_agents",
        "list_models",
        "list_providers",
        "report_feedback",
        "report_issue",
        "review_task",
    }
    assert json.loads((await call(server, "list_models", {})).content[0].text) == {"models": []}
    success = await call(server, "ask", {"model": "selected", "prompt": "synthetic"})
    assert not success.isError and json.loads(success.content[0].text)["result"] == "synthetic answer"
    service.execute.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await call(server, "ask", {"model": "selected", "prompt": "synthetic"})


async def test_stdio_transport_context_closes_when_server_run_fails(monkeypatch):
    events = []
    reader, writer = object(), object()

    @asynccontextmanager
    async def transport():
        events.append("open")
        try:
            yield reader, writer
        finally:
            events.append("closed")

    server = SimpleNamespace(
        run=AsyncMock(side_effect=RuntimeError("synthetic transport failure")),
        create_initialization_options=Mock(return_value={"synthetic": True}),
    )
    monkeypatch.setattr(mcp_server, "stdio_server", transport)
    monkeypatch.setattr(mcp_server, "make_server", lambda service, **kwargs: server)
    service = service_stub()
    service.close = lambda: events.append("service_closed")
    with pytest.raises(RuntimeError, match="transport failure"):
        await mcp_server.serve(service)
    server.run.assert_awaited_once_with(reader, writer, {"synthetic": True})
    assert events == ["open", "closed", "service_closed"]


def test_console_rejects_root_before_opening_configuration_or_state(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["infersplice"])
    monkeypatch.setattr(entrypoint.os, "getuid", lambda: 0)
    state = Mock(side_effect=AssertionError("must not create state"))
    monkeypatch.setattr(entrypoint, "TelemetryStore", state)
    with pytest.raises(SystemExit) as failure:
        entrypoint.main()
    assert failure.value.code == 2
    assert "unprivileged" in capsys.readouterr().err
    state.assert_not_called()


def test_console_configuration_failure_prints_only_public_error(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["infersplice", "--config", "/synthetic-private-canary/operator.json"])
    monkeypatch.setattr(entrypoint.os, "getuid", lambda: 1000)
    monkeypatch.setattr(entrypoint, "load_config", Mock(side_effect=BackendError("invalid_config")))
    with pytest.raises(SystemExit) as failure:
        entrypoint.main()
    assert failure.value.code == 2
    output = capsys.readouterr()
    assert output.out == "" and output.err == "FrontierEase: invalid_config\n"


def test_console_uses_empty_configuration_and_treats_interrupt_as_clean_shutdown(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["infersplice"])
    monkeypatch.delenv("INFERSPLICE_CONFIG", raising=False)
    monkeypatch.setattr(entrypoint.os, "getuid", lambda: 1000)
    service = object()
    factory = Mock(return_value=service)
    state = object()
    server = AsyncMock(side_effect=KeyboardInterrupt)
    monkeypatch.setattr(entrypoint, "TelemetryStore", lambda: state)
    monkeypatch.setattr(entrypoint, "Service", factory)
    monkeypatch.setattr(entrypoint, "serve", server)
    entrypoint.main()
    config, received_state = factory.call_args.args
    assert config.models == {} and config.agents == {} and config.workspaces == []
    assert received_state is state
    server.assert_awaited_once_with(service)


@pytest.mark.parametrize("missing_destination", [False, True])
async def test_private_cli_bridge_forwards_loopback_bytes_and_closes_failed_destination(
    tmp_path, monkeypatch, missing_destination
):
    socket_path = tmp_path / "selected-relay.sock"
    requests = []
    completed = asyncio.Event()
    expected = b"" if missing_destination else b"verified synthetic reply\n"

    async def endpoint(reader, writer):
        try:
            requests.append(await reader.readuntil(b"\n"))
            writer.write(expected)
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()
            completed.set()

    remote = None if missing_destination else await asyncio.start_unix_server(endpoint, str(socket_path))
    real_start_server = asyncio.start_server
    listeners = []

    async def capture_listener(*args, **kwargs):
        server = await real_start_server(*args, **kwargs)
        listeners.append(server)
        return server

    async def process_wait():
        port = listeners[0].sockets[0].getsockname()[1]
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            writer.write(b"synthetic relay request\n")
            await writer.drain()
            try:
                response = await asyncio.wait_for(reader.read(), 2)
            except ConnectionResetError:
                assert missing_destination
            else:
                assert response == expected
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except ConnectionResetError:
                assert missing_destination
        return 17

    spawn = AsyncMock(return_value=SimpleNamespace(wait=process_wait))
    monkeypatch.setattr(sys, "argv", ["cli-bridge", str(socket_path), "0", "synthetic-executable", "literal argument"])
    monkeypatch.setattr(asyncio, "start_server", capture_listener)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    try:
        assert await asyncio.wait_for(cli_bridge.main(), 3) == 17
        spawn.assert_awaited_once_with("synthetic-executable", "literal argument")
        assert not listeners[0].is_serving()
        if not missing_destination:
            await asyncio.wait_for(completed.wait(), 2)
            assert requests == [b"synthetic relay request\n"]
        else:
            assert requests == []
    finally:
        if remote is not None:
            remote.close()
            await remote.wait_closed()
