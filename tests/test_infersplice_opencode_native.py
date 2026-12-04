"""Opt-in real OpenCode tool execution against an authored loopback SSE model.

Set INFERSPLICE_TEST_OPENCODE_BINARY to an operator-verified native OpenCode
1.2.21 executable and select the integration marker. No CLI is downloaded and no
provider credentials or non-loopback model are used by these tests.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from infersplice import cli
from infersplice.config import AgentConfig, ModelConfig, ResolvedEndpoint
from infersplice.errors import BackendError
from tests.test_infersplice_opencode_stdio import _require_bwrap_namespaces

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("native_options", [False, True])
@pytest.mark.parametrize("git_project", [False, True])
@pytest.mark.parametrize("write_allowed", [False, True])
@pytest.mark.asyncio
async def test_native_opencode_read_edit_roundtrip_obeys_workspace_permission(
    tmp_path, git_project, write_allowed, native_options
):
    configured = os.environ.get("INFERSPLICE_TEST_OPENCODE_BINARY")
    if not configured:
        pytest.skip("Set INFERSPLICE_TEST_OPENCODE_BINARY to a verified native OpenCode 1.2.21 executable")
    binary = Path(configured)
    assert binary.is_absolute() and binary.is_file()
    _require_bwrap_namespaces()
    workspace = tmp_path / "approved-workspace"
    workspace.mkdir()
    source = workspace / "addition.py"
    original = "def add(a, b):\n    return a - b\n"
    source.write_text(original, encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("synthetic sibling must remain unchanged", encoding="utf-8")
    if git_project:
        subprocess.run(
            ["git", "-c", "init.defaultBranch=main", "-c", "init.templateDir=", "init", "--quiet", str(workspace)],
            env={
                "PATH": cli.SAFE_PATH,
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_COUNT": "0",
            },
            check=True,
            capture_output=True,
            timeout=10,
        )
    git_files = {
        path.relative_to(workspace): path.read_bytes() for path in (workspace / ".git").rglob("*") if path.is_file()
    }
    requests = []
    failures = []
    main_requests = 0

    async def endpoint(reader, writer):
        nonlocal main_requests
        try:
            header = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 10)
            lines = header.decode("ascii").split("\r\n")
            headers = {key.lower(): value for line in lines[1:] if line for key, value in [line.split(": ", 1)]}
            assert lines[0] == "POST /v1/chat/completions HTTP/1.1"
            assert headers["authorization"] == "Bearer synthetic-selected-key"
            payload = json.loads(await reader.readexactly(int(headers["content-length"])))
            assert payload["model"] == "fixture-served-model"
            if native_options:
                assert payload["max_tokens"] == 2048
                assert payload["thinking"] == {"type": "enabled"}
            requests.append(payload)
            if not payload.get("stream"):
                # The background title uses the non-streaming completion API.
                body = json.dumps(
                    {
                        "id": "chatcmpl-fixture-title",
                        "object": "chat.completion",
                        "created": 0,
                        "model": "fixture-served-model",
                        "choices": [
                            {
                                "index": 0,
                                "message": {"role": "assistant", "content": "Synthetic addition task"},
                                "finish_reason": "stop",
                            }
                        ],
                        "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
                    }
                ).encode()
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\nContent-Length: "
                    + str(len(body)).encode()
                    + b"\r\n\r\n"
                    + body
                )
                await writer.drain()
                return
            tools = payload.get("tools", [])
            tool_messages = [message for message in payload["messages"] if message["role"] == "tool"]
            if tools:
                main_requests += 1
            if not tools:
                # OpenCode generates a session title through the same provider.
                delta = {"role": "assistant", "content": "Synthetic addition task"}
                finish = "stop"
            elif main_requests == 1:
                delta = {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call_read",
                            "type": "function",
                            "function": {"name": "read", "arguments": json.dumps({"filePath": str(source)})},
                        }
                    ],
                }
                finish = "tool_calls"
            elif main_requests == 2:
                assert "return a - b" in tool_messages[0]["content"]
                if native_options:
                    assistant = next(message for message in payload["messages"] if message.get("tool_calls"))
                    assert assistant["reasoning_content"] == "Synthetic private reasoning before reading."
                delta = {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call_edit",
                            "type": "function",
                            "function": {
                                "name": "edit",
                                "arguments": json.dumps(
                                    {"filePath": str(source), "oldString": "return a - b", "newString": "return a + b"}
                                ),
                            },
                        }
                    ],
                }
                finish = "tool_calls"
            else:
                # A final text claim must never hide an actual rejected edit.
                delta = {"role": "assistant", "content": "Synthetic addition fix completed"}
                finish = "stop"
            if native_options:
                delta["reasoning_content"] = (
                    "Synthetic private reasoning before reading."
                    if main_requests == 1
                    else "Synthetic private reasoning before the next action."
                )
            chunks = [
                {
                    "id": "chatcmpl-fixture",
                    "object": "chat.completion.chunk",
                    "created": 0,
                    "model": "fixture-served-model",
                    "choices": [{"index": 0, "delta": delta, "finish_reason": None}],
                },
                {
                    "id": "chatcmpl-fixture",
                    "object": "chat.completion.chunk",
                    "created": 0,
                    "model": "fixture-served-model",
                    "choices": [{"index": 0, "delta": {}, "finish_reason": finish}],
                    "usage": {"prompt_tokens": 11, "completion_tokens": 5, "total_tokens": 16},
                },
            ]
            body = ("".join("data: " + json.dumps(chunk) + "\n\n" for chunk in chunks) + "data: [DONE]\n\n").encode()
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\nContent-Length: "
                + str(len(body)).encode()
                + b"\r\n\r\n"
                + body
            )
            await writer.drain()
        except Exception as exc:
            failures.append(repr(exc))
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(endpoint, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    assert port != cli.RELAY_PORT
    agent = AgentConfig(backend="opencode", executable=str(binary), locality="local")
    model_options = (
        {"context_window": 65536, "max_output_tokens": 2048, "thinking": "enabled"} if native_options else {}
    )
    model = ModelConfig(name="fixture-served-model", provider="local", tool_calling=True, **model_options)
    selected = ResolvedEndpoint("local", f"http://127.0.0.1:{port}/v1", "synthetic-selected-key", "local", 20)
    try:
        task = cli.run_agent(
            agent,
            "Read addition.py and fix add so it adds its arguments.",
            workspace,
            write_allowed,
            model,
            30,
            selected,
        )
        if write_allowed:
            result = await task
            assert result.agent_version == "1.2.21"
            assert result.text == "Synthetic addition fix completed"
            assert source.read_text(encoding="utf-8") == "def add(a, b):\n    return a + b\n"
            # Independently execute behavioral checks against the resulting file.
            subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-c",
                    "import runpy,sys; add=runpy.run_path(sys.argv[1])['add']; assert add(2,3)==5; assert add(-2,3)==1; assert add(0,0)==0",
                    str(source),
                ],
                check=True,
                capture_output=True,
                timeout=5,
            )
        else:
            with pytest.raises(BackendError, match="^cli_failed$"):
                await task
            assert source.read_text(encoding="utf-8") == original
        assert not failures, failures
        assert len(requests) >= 3
        assert outside.read_text(encoding="utf-8") == "synthetic sibling must remain unchanged"
        assert {
            path.relative_to(workspace): path.read_bytes() for path in (workspace / ".git").rglob("*") if path.is_file()
        } == git_files
    finally:
        server.close()
        await server.wait_closed()
