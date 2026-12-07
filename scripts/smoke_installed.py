#!/usr/bin/env python3
"""Exercise the installed console entry point from outside the source checkout."""

from __future__ import annotations

import asyncio
import importlib.metadata
import importlib.util
import json
import os
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

import frontierease


async def main() -> None:
    prefix = Path(sys.prefix).resolve()
    package = Path(frontierease.__file__).resolve()
    assert package.is_relative_to(prefix), f"Package was not imported from the clean environment: {package}"
    from rutherford.acp import session as rutherford_session

    assert Path(rutherford_session.__file__).resolve().is_relative_to(prefix)
    assert importlib.util.find_spec("rutherford.server") is None
    assert importlib.util.find_spec("rutherford.__main__") is None
    from frontierease.config import AppConfig as CanonicalConfig
    from infersplice.config import AppConfig as LegacyConfig

    assert LegacyConfig is CanonicalConfig
    assert (prefix / "bin/infersplice").is_file()
    entrypoint = prefix / "bin/frontierease"
    assert entrypoint.is_file(), "The installed console entry point is missing"
    assert importlib.metadata.version("frontierease") == sys.argv[1]
    params = StdioServerParameters(
        command=str(entrypoint),
        args=[],
        cwd=Path.cwd(),
        env={
            "HOME": str(Path.cwd() / "home"),
            "XDG_STATE_HOME": str(Path.cwd() / "state"),
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "LANG": "C.UTF-8",
        },
    )
    async with asyncio.timeout(30):
        async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
            initialized = await session.initialize()
            assert initialized.serverInfo.name == "FrontierEase"
            assert initialized.serverInfo.version == importlib.metadata.version("frontierease")
            tools = {tool.name for tool in (await session.list_tools()).tools}
            assert tools == {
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
                "review_task",
                "report_issue",
            }
            for tool, field in (("list_models", "models"), ("list_agents", "agents"), ("list_providers", "providers")):
                result = await session.call_tool(tool, {})
                assert not result.isError and json.loads(result.content[0].text)[field] == []
            registry = await session.call_tool("list_agents", {})
            listing = json.loads(registry.content[0].text)
            # Installed registry agents are listed; the remainder is only counted (compact caller context).
            assert all(hint["executable_found"] for hint in listing["acp_registry"])
            assert len(listing["acp_registry"]) + listing["acp_registry_not_installed"] >= 1
            health = await session.call_tool("health_check", {})
            assert not health.isError and json.loads(health.content[0].text)["ok"]
            denied = await session.call_tool("ask", {"model": "unconfigured", "prompt": "synthetic smoke"})
            failure = json.loads(denied.content[0].text)
            assert denied.isError and failure["error"]["code"] == "unknown_model"
            feedback = await session.call_tool(
                "report_feedback",
                {"task_id": failure["task_id"], "dimension": "caller_evaluation", "value": "rejected"},
            )
            assert not feedback.isError and json.loads(feedback.content[0].text)["ok"]
            unknown = await session.call_tool(
                "report_issue",
                {"task_id": "f" * 32, "category": "configuration", "basis": "hypothesis"},
            )
            assert unknown.isError and json.loads(unknown.content[0].text)["error"]["code"] == "unknown_task"
    print("Installed wheel MCP initialize, discovery, invocation and failure smoke passed")


if __name__ == "__main__":
    assert os.getuid() != 0, "Run the smoke as an ordinary unprivileged user"
    asyncio.run(main())
