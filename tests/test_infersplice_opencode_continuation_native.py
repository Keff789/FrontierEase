"""Opt-in official OpenCode continuation against an authored loopback model."""

import asyncio
import json
import os
from pathlib import Path

import pytest

from tests.test_infersplice_opencode_continuation import arguments, make_service
from tests.test_infersplice_opencode_stdio import _require_bwrap_namespaces

pytestmark = pytest.mark.integration


async def test_official_native_sessions_carry_history_without_crossing_conversations(tmp_path):
    configured = os.environ.get("INFERSPLICE_TEST_OPENCODE_BINARY")
    if not configured:
        pytest.skip("Set INFERSPLICE_TEST_OPENCODE_BINARY to a verified native OpenCode 1.2.21 executable")
    binary = Path(configured)
    assert binary.is_absolute() and binary.is_file()
    _require_bwrap_namespaces()
    requests, failures = [], []

    async def endpoint(reader, writer):
        try:
            header = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 10)
            lines = header.decode("ascii").split("\r\n")
            headers = dict(line.lower().split(": ", 1) for line in lines[1:] if line)
            assert lines[0] == "POST /v1/chat/completions HTTP/1.1"
            payload = json.loads(await reader.readexactly(int(headers["content-length"])))
            assert payload["model"] == "fixture-model"
            if payload.get("tools"):
                requests.append(payload)
                last = payload["messages"][-1]["content"]
                text = "Acknowledged DAHLIA-11." if "DAHLIA-11" in last else "Acknowledged ORCHID-47."
                if "Recall" in last:
                    text = "The previous token was ORCHID-47."
            else:
                text = "Synthetic history fixture"
            if payload.get("stream"):
                chunks = [
                    {
                        "id": "fixture",
                        "object": "chat.completion.chunk",
                        "created": 0,
                        "model": "fixture-model",
                        "choices": [
                            {"index": 0, "delta": {"role": "assistant", "content": text}, "finish_reason": None}
                        ],
                    },
                    {
                        "id": "fixture",
                        "object": "chat.completion.chunk",
                        "created": 0,
                        "model": "fixture-model",
                        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
                    },
                ]
                body = (
                    "".join("data: " + json.dumps(chunk) + "\n\n" for chunk in chunks) + "data: [DONE]\n\n"
                ).encode()
                content_type = b"text/event-stream"
            else:
                body = json.dumps(
                    {
                        "id": "fixture",
                        "object": "chat.completion",
                        "created": 0,
                        "model": "fixture-model",
                        "choices": [
                            {"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}
                        ],
                        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
                    }
                ).encode()
                content_type = b"application/json"
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: "
                + content_type
                + b"\r\nConnection: close\r\nContent-Length: "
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
    service = make_service(tmp_path, base_url=f"http://127.0.0.1:{port}/v1")
    service.config.agents["worker"] = service.config.agents["worker"].model_copy(update={"executable": str(binary)})
    try:
        first = await service.execute(
            "delegate", arguments(tmp_path, prompt="Synthetic token is ORCHID-47. Acknowledge it.")
        )
        assert first["ok"], first
        independent = await service.execute(
            "delegate", arguments(tmp_path, prompt="Synthetic token is DAHLIA-11. Acknowledge it.")
        )
        assert independent["ok"], independent
        resumed = await service.execute(
            "delegate",
            arguments(tmp_path, prompt="Recall the previous synthetic token.", session_handle=first["session_handle"]),
        )
        assert resumed["ok"] and resumed["result"] == "The previous token was ORCHID-47.", resumed
        assert first["session_handle"] != resumed["session_handle"]
        assert len(requests) == 3 and not failures
        history = [message for message in requests[-1]["messages"] if message["role"] != "system"]
        assert [message["role"] for message in history] == ["user", "assistant", "user"]
        assert "ORCHID-47" in history[0]["content"] and history[1]["content"] == "Acknowledged ORCHID-47."
        assert "DAHLIA-11" not in json.dumps(history)
        assert len(service._native_states) == 2
        roots = list(service._native_states)
    finally:
        service.close()
        server.close()
        await server.wait_closed()
    assert all(not directory.exists() for directory in roots)
