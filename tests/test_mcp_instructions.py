"""The MCP initialize result carries short, provider-independent delegation guidance."""

import re

from mcp.shared.memory import create_connected_server_and_client_session

from frontierease import mcp_server
from tests.test_infersplice_continuation import make_service


async def test_initialize_returns_delegation_instructions(tmp_path):
    service = make_service(tmp_path)
    async with create_connected_server_and_client_session(mcp_server.make_server(service)) as client:
        result = await client.initialize()
    assert result.instructions == mcp_server.INSTRUCTIONS


def test_instructions_are_short_and_provider_independent():
    text = mcp_server.INSTRUCTIONS
    assert len(text) <= 900
    for forbidden in ("/home/", "http", "InferSplice", "Qwen", "DeepSeek", "Antigravity"):
        assert forbidden.lower() not in text.lower()
    assert not re.search(r"\d+\.\d+\.\d+\.\d+", text)
    for required in ("delegate_blocking", "delegate_async", "wait_jobs", "never poll"):
        assert required in text
