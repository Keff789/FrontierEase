"""Contract checks against a real ACP stdio child in the production sandbox."""

import asyncio
import hashlib
import shutil
import sys
from collections.abc import Callable
from pathlib import Path

import psutil
import pytest

from infersplice import acp_runtime
from infersplice.acp_runtime import ACPSession
from infersplice.config import AppConfig
from infersplice.service import OperationArguments, Service
from infersplice.telemetry import TelemetryStore

FAKE_AGENT = """\
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

def send(message):
    print(json.dumps({"jsonrpc": "2.0", **message}), flush=True)

if Path("start-failure").exists():
    sys.exit(Path("start-failure").read_text())

for line in sys.stdin:
    request = json.loads(line)
    method = request["method"]
    if method == "initialize":
        result = {"protocolVersion": 1}
    elif method == "session/new":
        if Path("require-login").exists():
            send({"id": request["id"], "error": {"code": -32000, "message": "Authentication required",
                 "data": "synthetic private sign-in detail"}})
            continue
        result = {"sessionId": "fixture"}
    elif method == "session/prompt":
        prompt = request["params"]["prompt"][0]["text"]
        prompt = prompt.split("\\n\\nEnd your reply with at most 10 lines:", 1)[0]
        if prompt.startswith("timeout-descendant-"):
            subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(20)", prompt],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            time.sleep(20)
        if prompt == "usage-limit":
            send({"id": request["id"], "error": {"code": -32000, "message": "You've hit your usage limit. Try again later."}})
            continue
        assert not os.environ.get("TEST_HOST_SECRET")
        assert os.environ["INFERSPLICE_DELEGATION_DEPTH"] == "1"
        assert Path("input.txt").read_text() == "test input"
        assert not Path("../outside.txt").exists()
        try:
            Path("unexpected").touch()
        except OSError:
            pass
        else:
            raise AssertionError("workspace is writable")
        assert len(socket.if_nameindex()) == 1
        if prompt == "overflow":
            for _ in range(72):
                send({"method": "session/update", "params": {"sessionId": "fixture", "update": {
                    "sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": "x" * 32768}
                }}})
        send({"method": "session/update", "params": {"sessionId": "fixture", "update": {
            "sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "acp-ok"}
        }}})
        result = {"stopReason": prompt if prompt in ("max_tokens", "max_turn_requests", "cancelled") else "end_turn"}
    else:
        continue
    send({"id": request["id"], "result": result})
"""


@pytest.fixture
def acp_service(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Service, Path]:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "input.txt").write_text("test input")
    (tmp_path / "outside.txt").write_text("fixture only")
    agent = workspace / "agent.py"
    agent.write_text(FAKE_AGENT)
    executable = Path("/usr/bin/python3").resolve()
    if not executable.is_file():
        pytest.skip("system Python is required inside the sandbox")
    with executable.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    monkeypatch.setenv("TEST_HOST_SECRET", "synthetic")
    cfg = AppConfig.model_validate(
        {
            "providers": {"fixture": {"protocol": "cli"}},
            "models": {"fixture": {"name": "default", "provider": "fixture", "allowed_tasks": ["delegate"]}},
            "agents": {
                "fixture": {
                    "backend": "acp",
                    "locality": "local",
                    "executable": str(executable),
                    "acp_executable_sha256": digest,
                    "acp_args": ["-I", str(agent)],
                    "models": ["fixture"],
                }
            },
            "workspaces": [workspace],
            "allow_write": True,
        }
    )
    return Service(cfg, TelemetryStore(tmp_path / "telemetry.sqlite3")), workspace


def _args(workspace: Path, prompt: str = "run") -> OperationArguments:
    return {"model": "fixture", "agent": "fixture", "workspace": str(workspace), "prompt": prompt}


@pytest.mark.skipif(sys.platform != "linux" or not shutil.which("bwrap"), reason="Linux bubblewrap required")
async def test_real_acp_turn_is_isolated(acp_service: tuple[Service, Path]) -> None:
    service, workspace = acp_service
    result = await service.execute("delegate", _args(workspace))
    assert result["ok"], result["error"]
    assert result["result"] == "acp-ok"
    assert result["metrics"]["backend_roundtrip_ms"] > 0
    assert not (workspace / "unexpected").exists()


@pytest.mark.skipif(sys.platform != "linux" or not shutil.which("bwrap"), reason="Linux bubblewrap required")
async def test_acp_timeout_records_one_task_deadline(acp_service: tuple[Service, Path]) -> None:
    service, workspace = acp_service
    service = Service(service.config.model_copy(update={"timeout_seconds": 3}), service.telemetry)
    marker = f"timeout-descendant-{workspace.parent.name}"
    task = asyncio.create_task(service.execute("delegate", _args(workspace, marker)))
    async with asyncio.timeout(2.8):
        while True:
            descendants = [p for p in psutil.process_iter(["cmdline"]) if marker in (p.info["cmdline"] or [])]
            if descendants:
                break
            await asyncio.sleep(0.02)
    result = await task
    assert all(not process.is_running() for process in descendants)
    assert result["error"]["code"] == "task_timeout"
    report = service.telemetry.timeout_report(task_id=result["task_id"])
    assert report["observed_timeouts"][0]["phase"] == "task"
    assert len(report["observed_timeouts"]) == 1


@pytest.mark.skipif(sys.platform != "linux" or not shutil.which("bwrap"), reason="Linux bubblewrap required")
async def test_an_agent_that_does_not_start_says_why(acp_service: tuple[Service, Path]) -> None:
    service, workspace = acp_service
    reason = "FATAL ERROR: compiled with pclmul enabled, but this feature is not available on this processor"
    (workspace / "start-failure").write_text(reason)
    result = await service.execute("delegate", _args(workspace))
    assert result["error"]["code"] == "acp_handshake_failed"
    message = result["error"]["detail"]["message"]
    assert reason in message and "configured-acp" not in message and "\n" not in message


@pytest.mark.skipif(sys.platform != "linux" or not shutil.which("bwrap"), reason="Linux bubblewrap required")
async def test_the_reason_of_a_failed_start_is_masked_and_short(acp_service: tuple[Service, Path]) -> None:
    service, workspace = acp_service
    private = f"{Path.home()}/.config someone.else@mail.example.org api_key=synthetic0123456789"
    (workspace / "start-failure").write_text(f"cannot sign in: {private}\n" + "more " * 200)
    message = (await service.execute("delegate", _args(workspace)))["error"]["detail"]["message"]
    assert "cannot sign in: ~/.config [email] api_key=[redacted]" in message
    assert len(message) == 400 and message.endswith("…")
    # The same for words that reach us over the protocol instead of the error output.
    assert acp_runtime._start_failure("bad api_key=synthetic0123456789") == {"message": "bad api_key=[redacted]"}


async def test_acp_write_and_executable_mismatch_fail_closed(acp_service: tuple[Service, Path]) -> None:
    service, workspace = acp_service
    result = await service.execute("delegate", {**_args(workspace), "write": True})
    assert result["error"]["code"] == "acp_isolation_required"
    agent = service.config.agents["fixture"].model_copy(update={"acp_executable_sha256": "0" * 64})
    service = Service(service.config.model_copy(update={"agents": {"fixture": agent}}), service.telemetry)
    result = await service.execute("delegate", _args(workspace))
    assert result["error"]["code"] == "acp_executable_mismatch"


def test_acp_discovery_is_separate_from_configured_agents(acp_service: tuple[Service, Path]) -> None:
    service, _ = acp_service
    listing = service.list_agents()
    assert [agent["id"] for agent in listing["agents"]] == ["fixture"]
    assert service.list_models()["models"][0]["locality"] == "local"
    from frontierease.acp_runtime import discover_local_acp

    registry = discover_local_acp()
    assert any(agent["id"] == "antigravity" for agent in registry)
    # Only installed registry agents are listed; the rest are counted to keep the caller context small.
    assert listing["acp_registry"] == [agent for agent in registry if agent["executable_found"]]
    assert listing["acp_registry_not_installed"] == len(registry) - len(listing["acp_registry"])
    assert all(set(agent) == {"id", "display_name", "executable_found"} for agent in listing["acp_registry"])


@pytest.mark.skipif(sys.platform != "linux" or not shutil.which("bwrap"), reason="Linux bubblewrap required")
async def test_acp_output_budget_counts_reasoning(acp_service: tuple[Service, Path]) -> None:
    service, workspace = acp_service
    result = await service.execute("delegate", _args(workspace, "overflow"))
    assert result["error"]["code"] == "response_too_large"


@pytest.mark.skipif(sys.platform != "linux" or not shutil.which("bwrap"), reason="Linux bubblewrap required")
@pytest.mark.parametrize("reason", ["max_tokens", "max_turn_requests", "cancelled"])
async def test_acp_incomplete_turn_never_returns_partial_as_success(
    acp_service: tuple[Service, Path], reason: str
) -> None:
    service, workspace = acp_service
    result = await service.execute("delegate", _args(workspace, reason))
    assert result["error"]["code"] == "acp_incomplete_turn"
    assert "result" not in result
    assert service.telemetry.get_task(result["task_id"]).status == "failed"


@pytest.mark.skipif(sys.platform != "linux" or not shutil.which("bwrap"), reason="Linux bubblewrap required")
async def test_acp_retains_lease_through_repeated_cancellation(
    acp_service: tuple[Service, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    service, workspace = acp_service
    waiting = asyncio.Event()
    callbacks: list[Callable[[], None]] = []
    real_when_closed = ACPSession.when_closed

    def defer_closed(session: ACPSession, callback: Callable[[], None]) -> None:
        def finish() -> None:
            callbacks.append(callback)
            waiting.set()

        real_when_closed(session, finish)

    monkeypatch.setattr(ACPSession, "when_closed", defer_closed)
    task = asyncio.create_task(service.execute("delegate", _args(workspace)))
    await asyncio.wait_for(waiting.wait(), 10)
    try:
        assert not task.done()
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        rejected = await service.execute("delegate", _args(workspace))
        assert rejected["error"]["code"] == "busy"
    finally:
        callbacks[0]()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_local_acp_rejects_unenforceable_effort(acp_service: tuple[Service, Path]) -> None:
    service, workspace = acp_service
    model = service.config.models["fixture"].model_copy(update={"reasoning_effort": "high"})
    service = Service(service.config.model_copy(update={"models": {"fixture": model}}), service.telemetry)
    result = await service.execute("delegate", _args(workspace))
    assert result["error"]["code"] == "acp_effort_unsupported"


@pytest.mark.skipif(sys.platform != "linux" or not shutil.which("bwrap"), reason="Linux bubblewrap required")
async def test_acp_reports_required_official_authentication_without_agent_details(
    acp_service: tuple[Service, Path],
) -> None:
    service, workspace = acp_service
    (workspace / "require-login").touch()
    result = await service.execute("delegate", _args(workspace))
    assert result["error"] == {"code": "acp_auth_required"}
    assert "synthetic private sign-in detail" not in repr(result)


@pytest.mark.skipif(sys.platform != "linux" or not shutil.which("bwrap"), reason="Linux bubblewrap required")
async def test_acp_subscription_limit_fails_fast_with_a_specific_code(acp_service: tuple[Service, Path]) -> None:
    service, workspace = acp_service
    result = await service.execute("delegate", _args(workspace, "usage-limit"))
    assert result["error"] == {"code": "acp_usage_limited"}
