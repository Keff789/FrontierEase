"""Exercise the full OpenCode boundary with a synthetic CLI, never a cloud CLI.

This verifies the production MCP process, config, adapter, namespace, relay and
upstream JSONL parser together. It does not claim to validate OpenCode's own
implementation or its authentication.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from textwrap import dedent

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from infersplice import cli


def _require_bwrap_namespaces() -> None:
    bwrap = shutil.which("bwrap", path=cli.SAFE_PATH)
    if sys.platform != "linux" or bwrap is None:
        pytest.skip("Linux bubblewrap is unavailable")
    probe = subprocess.run(
        [
            bwrap,
            "--die-with-parent",
            "--unshare-pid",
            "--unshare-ipc",
            "--unshare-uts",
            "--unshare-net",
            "--ro-bind",
            "/",
            "/",
            "/bin/true",
        ],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    if probe.returncode and any(
        reason in probe.stderr.lower()
        for reason in (
            "operation not permitted",
            "permission denied",
            "no permissions to create",
            "user namespaces are not enabled",
        )
    ):
        pytest.skip("bubblewrap namespaces are unavailable on this host")
    assert probe.returncode == 0, f"Unexpected bubblewrap preflight failure: {probe.stderr}"


def _write_fixture(path: Path, hidden: Path, host_namespace: str) -> None:
    source = dedent(r"""
        #!/usr/bin/python3 -I
        import http.client
        import json
        import os
        import pathlib
        import socket
        import sys
        from urllib.parse import urlsplit

        if sys.argv[1:] == ["--version"]:
            print("1.2.21")
            raise SystemExit(0)

        assert sys.argv[1:] == ["run", "--format", "json", "--agent", "build", "--model", "infersplice/fixture-served-model"]
        assert os.readlink("/proc/self/ns/net") != __HOST_NAMESPACE__
        config = json.loads(os.environ["OPENCODE_CONFIG_CONTENT"])
        assert config["enabled_providers"] == ["infersplice"]
        assert list(config["provider"]) == ["infersplice"]
        assert config["model"] == "infersplice/fixture-served-model"
        assert config["mcp"] == {} and config["plugin"] == []
        assert config["share"] == "disabled" and config["autoupdate"] is False
        assert config["permission"]["bash"] == "deny"
        assert config["permission"]["edit"] == "deny"
        assert "SYNTHETIC_UNRELATED_KEY" not in os.environ
        assert "HTTP_PROXY" not in os.environ
        assert os.environ["OPENCODE_DISABLE_MODELS_FETCH"] == "true"
        assert os.environ["OPENCODE_DISABLE_PROJECT_CONFIG"] == "true"
        assert os.environ["OPENCODE_DISABLE_DEFAULT_PLUGINS"] == "true"

        # An approved read succeeds; sibling reads and workspace writes fail.
        assert pathlib.Path("canary.txt").read_text() == "synthetic read-only canary"
        try:
            pathlib.Path(__HIDDEN_PATH__).read_text()
        except (FileNotFoundError, PermissionError):
            pass
        else:
            raise AssertionError("outside workspace visible")
        try:
            pathlib.Path("canary.txt").write_text("unexpected edit")
        except OSError:
            pass
        else:
            raise AssertionError("read-only workspace was writable")

        provider = config["provider"]["infersplice"]
        assert provider["npm"] == "@ai-sdk/openai-compatible"
        assert list(provider["models"]) == ["fixture-served-model"]
        options = provider["options"]
        route = urlsplit(options["baseURL"])
        assert route.scheme == "http" and route.hostname == "127.0.0.1"
        assert route.path == "/v1"
        assert options["apiKey"] == "{env:INFERSPLICE_ENDPOINT_API_KEY}"
        endpoint_port = int(options["headers"]["Host"].rsplit(":", 1)[1])
        assert route.port != endpoint_port

        # Documentation-only address: the isolated namespace has no cloud route.
        # The host loopback endpoint is unreachable directly as well; only the
        # in-namespace relay can reach the selected host endpoint.
        for address in [("192.0.2.1", 443), ("127.0.0.1", endpoint_port)]:
            with socket.socket() as blocked:
                blocked.settimeout(0.2)
                assert blocked.connect_ex(address) != 0

        prompt = sys.stdin.read()
        prompt = prompt.split("\n\nEnd your reply with at most 10 lines:", 1)[0]
        assert prompt == "Synthetic local OpenCode stdio question"
        body = json.dumps({"model": "fixture-served-model", "messages": [{"role": "user", "content": prompt}], "stream": False})
        headers = dict(options["headers"])
        headers["Content-Type"] = "application/json"
        headers["Authorization"] = "Bearer " + os.environ["INFERSPLICE_ENDPOINT_API_KEY"]
        connection = http.client.HTTPConnection(route.hostname, route.port, timeout=5)
        connection.request("POST", route.path + "/chat/completions", body=body, headers=headers)
        response = connection.getresponse()
        assert response.status == 200
        answer = json.loads(response.read())
        connection.close()
        print(json.dumps({"type": "text", "part": {"text": answer["choices"][0]["message"]["content"]}}))
        print(json.dumps({"type": "step_finish", "part": {"tokens": {"input": answer["usage"]["prompt_tokens"], "output": answer["usage"]["completion_tokens"]}}}))
        """).lstrip("\n")
    source = source.replace("__HOST_NAMESPACE__", json.dumps(host_namespace)).replace(
        "__HIDDEN_PATH__", json.dumps(str(hidden))
    )
    path.write_text(source, encoding="utf-8")
    path.chmod(0o700)


@pytest.mark.asyncio
async def test_opencode_stdio_uses_selected_loopback_model_through_real_sandbox_and_relay(tmp_path):
    _require_bwrap_namespaces()
    workspace = tmp_path / "approved-workspace"
    workspace.mkdir()
    canary = workspace / "canary.txt"
    canary.write_text("synthetic read-only canary", encoding="utf-8")
    hidden = tmp_path / "outside-workspace.txt"
    hidden.write_text("synthetic sibling must stay hidden", encoding="utf-8")
    fixture = tmp_path / "operator-opencode-fixture"
    _write_fixture(fixture, hidden, os.readlink("/proc/self/ns/net"))
    requests = []
    failures = []

    async def endpoint(reader, writer):
        try:
            header = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
            lines = header.decode("ascii").split("\r\n")
            assert lines[0] == "POST /v1/chat/completions HTTP/1.1"
            headers = dict(line.split(": ", 1) for line in lines[1:] if line)
            assert headers["Host"] == f"127.0.0.1:{port}"
            assert headers["Authorization"] == "Bearer synthetic-selected-key"
            payload = json.loads(await reader.readexactly(int(headers["Content-Length"])))
            requests.append(payload)
            assert payload == {
                "model": "fixture-served-model",
                "messages": [{"role": "user", "content": "Synthetic local OpenCode stdio question"}],
                "stream": False,
            }
            response = json.dumps(
                {
                    "choices": [{"message": {"content": "verified loopback OpenCode answer"}}],
                    "usage": {"prompt_tokens": 11, "completion_tokens": 3},
                }
            ).encode("utf-8")
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\nContent-Length: "
                + str(len(response)).encode("ascii")
                + b"\r\n\r\n"
                + response
            )
            await writer.drain()
        except Exception as exc:
            failures.append(repr(exc))
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(endpoint, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    # Avoid conflating the namespace's fixed relay listener with the host port.
    if port == cli.RELAY_PORT:
        server.close()
        await server.wait_closed()
        server = await asyncio.start_server(endpoint, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
    assert port != cli.RELAY_PORT
    config = {
        "workspaces": [str(workspace)],
        "providers": {"local-fixture": {"protocol": "openai-compatible"}},
        "endpoints": {
            "loopback-fixture": {
                "provider": "local-fixture",
                "base_url": f"http://127.0.0.1:{port}/v1",
                "locality": "local",
                "api_key_env": "SYNTHETIC_SELECTED_KEY",
                "timeout_seconds": 15,
            }
        },
        "models": {
            "selected-local-model": {
                "name": "fixture-served-model",
                "provider": "local-fixture",
                "endpoint": "loopback-fixture",
            }
        },
        "agents": {
            "operator-fixture": {
                "backend": "opencode",
                "executable": str(fixture),
                "locality": "local",
                "models": ["selected-local-model"],
                "timeout_seconds": 15,
            }
        },
        "timeout_seconds": 20,
    }
    config_path = tmp_path / "operator-config.json"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    params = StdioServerParameters(
        command=sys.executable,
        args=["-I", "-m", "infersplice", "--config", str(config_path)],
        cwd=tmp_path,
        env={
            "HOME": str(tmp_path / "isolated-home"),
            "XDG_STATE_HOME": str(tmp_path / "state"),
            "SYNTHETIC_SELECTED_KEY": "synthetic-selected-key",
            "SYNTHETIC_UNRELATED_KEY": "must-not-reach-child",
            "HTTP_PROXY": "http://198.51.100.1:9",
            "OPENCODE_CONFIG_CONTENT": '{"enabled_providers":["forbidden-cloud"]}',
        },
    )
    try:
        async with asyncio.timeout(30):
            async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
                assert (await session.initialize()).serverInfo.name == "FrontierEase"
                assert "delegate" in {tool.name for tool in (await session.list_tools()).tools}
                models = json.loads((await session.call_tool("list_models", {})).content[0].text)["models"]
                assert models[0]["id"] == "selected-local-model"
                assert models[0]["endpoint"] == "loopback-fixture"
                response = await session.call_tool(
                    "delegate",
                    {
                        "agent": "operator-fixture",
                        "model": "selected-local-model",
                        "workspace": str(workspace),
                        "prompt": "Synthetic local OpenCode stdio question",
                        "confidential": True,
                    },
                )
                result = json.loads(response.content[0].text)
                assert not failures, failures
                assert not response.isError, result
                assert result["ok"] is True
                assert result["result"] == "verified loopback OpenCode answer"
                assert result["metrics"]["input_tokens"] == 11
                assert result["metrics"]["output_tokens"] == 3
                assert result["metrics"]["inference_ms"] is None
        assert len(requests) == 1
        assert canary.read_text(encoding="utf-8") == "synthetic read-only canary"
        assert hidden.read_text(encoding="utf-8") == "synthetic sibling must stay hidden"
    finally:
        server.close()
        await server.wait_closed()
