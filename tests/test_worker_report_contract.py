"""Deterministic tests for the worker report contract (prompt suffix and summary extraction)."""

from __future__ import annotations

from pathlib import Path

import pytest

from frontierease import cli
from frontierease.cli import AgentResult
from frontierease.config import AppConfig
from frontierease.jobs import JobManager
from frontierease.service import WORKER_REPORT_CONTRACT_SUFFIX, Service
from frontierease.telemetry import TelemetryStore


def _make_service(tmp_path: Path, *, app_contract: bool = True, agent_contract: bool | None = None) -> Service:
    agent: dict[str, object] = {
        "backend": "opencode",
        "locality": "local",
        "models": ["qwen"],
        "opencode_session_continuation": True,
    }
    if agent_contract is not None:
        agent["worker_report_contract"] = agent_contract
    data = {
        "workspaces": [str(tmp_path)],
        "allow_write": True,
        "worker_report_contract": app_contract,
        "providers": {"local": {"protocol": "openai-compatible"}},
        "endpoints": {"loopback": {"provider": "local", "base_url": "http://127.0.0.1:8000/v1"}},
        "models": {"qwen": {"name": "qwen-model", "provider": "local", "endpoint": "loopback"}},
        "agents": {"coder": agent},
    }
    return Service(AppConfig.model_validate(data), TelemetryStore(tmp_path / "telemetry.sqlite3"))


@pytest.mark.asyncio
async def test_contract_suffix_appended_once_and_on_continuations(tmp_path: Path, monkeypatch) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    service = _make_service(tmp_path)
    seen_prompts: list[str] = []

    async def runner(agent, prompt, *args, **kwargs):
        seen_prompts.append(prompt)
        return AgentResult(
            "CHANGED: a.py\nCHECKS: none (no shell)\nOPEN: none",
            "1.2.21",
            {},
            session_id="ses_ABCDEFGHIJKLMNOPQRSTUVWXYZ",
        )

    monkeypatch.setattr("frontierease.cli.run_agent", runner)
    first = await service.execute("delegate", {"agent": "coder", "workspace": str(workspace), "prompt": "Task 1"})
    assert first["ok"] is True
    assert seen_prompts[0].count("CHANGED: files") == 1
    assert seen_prompts[0].endswith(WORKER_REPORT_CONTRACT_SUFFIX)

    second = await service.execute(
        "delegate",
        {
            "agent": "coder",
            "workspace": str(workspace),
            "prompt": "Task 2" + WORKER_REPORT_CONTRACT_SUFFIX,
            "session_handle": first["session_handle"],
        },
    )
    assert second["ok"] is True
    assert seen_prompts[1].count("CHANGED: files") == 1


@pytest.mark.asyncio
async def test_contract_suffix_disabled_and_agent_override(tmp_path: Path, monkeypatch) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    seen_prompts: list[str] = []

    async def runner(agent, prompt, *args, **kwargs):
        seen_prompts.append(prompt)
        return AgentResult("done", "1.2.21", {})

    monkeypatch.setattr("frontierease.cli.run_agent", runner)

    svc_off = _make_service(tmp_path, app_contract=False)
    await svc_off.execute("delegate", {"agent": "coder", "workspace": str(workspace), "prompt": "plain"})
    assert seen_prompts[-1] == "plain"

    svc_agent_on = _make_service(tmp_path, app_contract=False, agent_contract=True)
    await svc_agent_on.execute("delegate", {"agent": "coder", "workspace": str(workspace), "prompt": "plain"})
    assert seen_prompts[-1].endswith(WORKER_REPORT_CONTRACT_SUFFIX)

    svc_agent_off = _make_service(tmp_path, app_contract=True, agent_contract=False)
    await svc_agent_off.execute("delegate", {"agent": "coder", "workspace": str(workspace), "prompt": "plain"})
    assert seen_prompts[-1] == "plain"


@pytest.mark.asyncio
async def test_prompt_length_limit_applies_to_combined_prompt_and_suffix(tmp_path: Path, monkeypatch) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    service = _make_service(tmp_path, app_contract=True)
    called = False

    async def runner(*args, **kwargs):
        nonlocal called
        called = True
        return AgentResult("done", "1.2.21", {})

    monkeypatch.setattr("frontierease.cli.run_agent", runner)
    near_limit = "x" * (cli.MAX_PROMPT_BYTES - 10)
    res = await service.execute("delegate", {"agent": "coder", "workspace": str(workspace), "prompt": near_limit})
    assert res["ok"] is False
    assert res["error"]["code"] == "prompt_too_large"
    assert called is False


@pytest.mark.asyncio
async def test_jobs_project_extracts_report_block_mid_text_and_falls_back(tmp_path: Path, monkeypatch) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    service = _make_service(tmp_path)
    manager = JobManager.for_service(service)

    async def mid_block_runner(*args, **kwargs):
        return AgentResult(
            "I updated the parser and added unit tests.\n\n"
            "CHANGED: src/parser.py, tests/test_parser.py\n"
            "CHECKS: pytest -q -> 4 passed\n"
            "OPEN: none\n\n"
            "Let me know if you need more details.",
            "1.2.21",
            {},
            session_id="ses_ABCDEFGHIJKLMNOPQRSTUVWXYZ",
        )

    monkeypatch.setattr("frontierease.cli.run_agent", mid_block_runner)
    job = await manager.submit({"agent": "coder", "workspace": str(workspace), "prompt": "work", "write": False})
    res = await manager.wait(job["job_id"], timeout_seconds=5)
    assert res["ok"] is True, res
    assert res["summary"] == (
        "CHANGED: src/parser.py, tests/test_parser.py\n"
        "CHECKS: pytest -q -> 4 passed\n"
        "OPEN: none"
    )
    assert res["changed_files"] is None
    assert res["verification"] == "not_performed"

    async def long_block_runner(*args, **kwargs):
        return AgentResult(
            "CHANGED: " + ", ".join(f"file_{i}.py" for i in range(60)) + "\n"
            "CHECKS: none (no shell)\n"
            "OPEN: none",
            "1.2.21",
            {},
            session_id="ses_ABCDEFGHIJKLMNOPQRSTUVWXYZ",
        )

    monkeypatch.setattr("frontierease.cli.run_agent", long_block_runner)
    long_job = await manager.submit({"agent": "coder", "workspace": str(workspace), "prompt": "work", "write": False})
    long_res = await manager.wait(long_job["job_id"], timeout_seconds=5)
    assert len(long_res["summary"]) <= 480
    assert long_res["summary"].endswith("…")

    async def fallback_runner(*args, **kwargs):
        return AgentResult(
            "Simple   prose   without   contract\nlines.", "1.2.21", {}, session_id="ses_ABCDEFGHIJKLMNOPQRSTUVWXYZ"
        )

    monkeypatch.setattr("frontierease.cli.run_agent", fallback_runner)
    fb_job = await manager.submit({"agent": "coder", "workspace": str(workspace), "prompt": "work", "write": False})
    fb_res = await manager.wait(fb_job["job_id"], timeout_seconds=5)
    # A read-only answer without a report block is the deliverable: kept verbatim (bounded), not collapsed.
    assert fb_res["summary"] == "Simple   prose   without   contract\nlines."
