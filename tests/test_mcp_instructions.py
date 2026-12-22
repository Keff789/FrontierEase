"""The MCP initialize result carries short, provider-independent delegation guidance."""

import json
import re
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from frontierease import mcp_server
from frontierease.config import AgentConfig, AppConfig
from frontierease.service import Service
from frontierease.telemetry import TelemetryStore
from frontierease.usage.evaluation import ResultDisposition, WorkflowRecord
from frontierease.usage.evalstore import EvaluationStore
from scripts.instructions_block import render_block
from tests.test_infersplice_continuation import make_service

_DELEGATE = {"delegate", "delegate_async", "delegate_blocking"}
_PROVIDER_NAMES = ("Qwen", "DeepSeek", "Antigravity", "ChatGPT", "Codex", "Claude", "OpenAI", "OpenCode")


async def test_initialize_returns_delegation_instructions(tmp_path):
    service = make_service(tmp_path)
    async with create_connected_server_and_client_session(mcp_server.make_server(service)) as client:
        result = await client.initialize()
    assert result.instructions == mcp_server.INSTRUCTIONS


def test_instructions_are_short_and_provider_independent():
    text = mcp_server.INSTRUCTIONS
    assert len(text) <= 900
    for forbidden in ("/home/", "http", "InferSplice", *_PROVIDER_NAMES):
        assert forbidden.lower() not in text.lower()
    assert not re.search(r"\d+\.\d+\.\d+\.\d+", text)
    for required in ("delegate_blocking", "delegate_async", "wait_jobs", "never poll"):
        assert required in text
    assert "Use list_agents only if" in text


def test_setup_instructions_are_provider_independent() -> None:
    block = render_block()
    assert all(name.lower() not in block.lower() for name in _PROVIDER_NAMES)
    assert "Use list_agents only if" in block
    assert "your own client or subscription" in block


async def test_delegate_discovery_is_bounded_and_server_specific(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agents = {
        "first": AgentConfig(backend="codex", executable="/private/runner", hint="For review"),
        "path": AgentConfig(backend="codex", hint="Use /private/hint-path"),
        "program": AgentConfig(backend="codex", executable="/private/runner", hint="Use runner"),
        "disabled": AgentConfig(backend="codex", enabled=False, hint="Disabled hint"),
        **{f"worker-{i}": AgentConfig(backend="codex", hint="x" * 160) for i in range(8)},
    }
    telemetry = TelemetryStore(tmp_path / "telemetry.sqlite3")
    task = telemetry.start_task(backend="codex", agent_id="first")
    telemetry.finish_task(task.task_id, status="completed")
    with telemetry._connection() as db:
        db.execute("UPDATE tasks SET duration_ms=106000 WHERE task_id=?", (task.task_id,))
    store = EvaluationStore(tmp_path / "usage.sqlite3")
    store.add_workflow(WorkflowRecord(workflow_id=task.task_id))
    store.add_disposition(ResultDisposition(task_id=task.task_id, workflow_id=task.task_id))
    service = Service(AppConfig(agents=agents), telemetry)
    execute = AsyncMock()
    monkeypatch.setattr(service, "execute", execute)
    empty_service = Service(AppConfig(), telemetry)
    server, empty_server = mcp_server.make_server(service), mcp_server.make_server(empty_service)

    async with (
        create_connected_server_and_client_session(server) as client,
        create_connected_server_and_client_session(empty_server) as empty_client,
    ):
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
        empty_tools = {tool.name: tool for tool in (await empty_client.list_tools()).tools}
        assert tools.keys() == empty_tools.keys()
        for name in _DELEGATE:
            tool = tools[name]
            assert tool.inputSchema["properties"]["agent"]["enum"] == sorted(set(agents) - {"disabled"})
            assert "enum" not in empty_tools[name].inputSchema["properties"]["agent"]
            description = tool.description or ""
            assert len(description) <= 600
            assert "Agents: first – For review, ok 1/1, Median 106 s" in description
            assert all(value not in description for value in ("/private", "runner", "Disabled hint", "worker-7"))
            for agent in ("unknown", "disabled"):
                result = await client.call_tool(name, {"agent": agent, "workspace": str(tmp_path), "prompt": "test"})
                assert result.isError
                assert json.loads(result.content[0].text) == {"ok": False, "error": {"code": "invalid_arguments"}}
    execute.assert_not_awaited()


async def test_the_first_choice_comes_first_and_reserves_last(tmp_path: Path) -> None:
    hint = "x" * 150
    agents = {
        name: AgentConfig(backend="codex", hint=hint, routing=routing)
        for name, routing in (("a", "reserve"), ("b", "off"), ("c", "strong"), ("e", "standard"), ("d", "standard"))
    }
    service = Service(AppConfig(agents=agents), TelemetryStore(tmp_path / "telemetry.sqlite3"))
    async with create_connected_server_and_client_session(mcp_server.make_server(service)) as client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
    for name in _DELEGATE:
        assert tools[name].inputSchema["properties"]["agent"]["enum"] == ["d", "e", "c", "b", "a", "auto"]
        description = tools[name].description or ""
        assert f"Agents: d – {hint}; e – {hint}" in description and "a – " not in description
