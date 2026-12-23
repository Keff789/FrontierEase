"""Automatic routing (agent="auto"), fallback to a strong worker and output-limit continuation."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from frontierease import cli
from frontierease.cli import AgentResult
from frontierease.config import AppConfig
from frontierease.errors import BackendError
from frontierease.jobs import JobManager
from frontierease.service import Service
from frontierease.telemetry import TaskMetrics, TelemetryStore

SESSION = "ses_" + "a" * 26


def _service(tmp_path: Path, *, fast_slots: int = 2, continuation: bool = False) -> Service:
    data = {
        "workspaces": [str(tmp_path)],
        "allow_write": True,
        "max_parallel": 8,
        "providers": {"local": {"protocol": "openai-compatible"}},
        "endpoints": {"loopback": {"provider": "local", "base_url": "http://127.0.0.1:8000/v1", "max_parallel": 8}},
        "models": {"m": {"name": "m", "provider": "local", "endpoint": "loopback"}},
        "agents": {
            "fast": {
                "backend": "opencode",
                "locality": "local",
                "models": ["m"],
                "routing": "standard",
                "max_parallel": fast_slots,
                "opencode_session_continuation": continuation,
            },
            "strong": {
                "backend": "opencode",
                "locality": "local",
                "models": ["m"],
                "routing": "strong",
                "max_parallel": 1,
                "opencode_session_continuation": continuation,
            },
            "manual": {"backend": "opencode", "locality": "local", "models": ["m"]},
        },
    }
    return Service(AppConfig.model_validate(data), TelemetryStore(tmp_path / "telemetry.sqlite3"))


def test_parse_marks_cut_session_resumable() -> None:
    stdout = "\n".join(
        json.dumps(event)
        for event in (
            {"type": "step_start", "sessionID": SESSION},
            {"type": "step_finish", "sessionID": SESSION,
             "part": {"type": "step-finish", "reason": "length", "sessionID": SESSION, "tokens": {"output": 5}}},
        )
    )
    with pytest.raises(BackendError) as raised:
        cli._parse_cli_output(stdout, "opencode", 0, capture_session=True)
    assert raised.value.code == "output_limit"
    assert raised.value.session_id == SESSION
    with pytest.raises(BackendError) as plain:
        cli._parse_cli_output(stdout, "opencode", 0)
    assert plain.value.code == "output_limit" and plain.value.session_id is None


def test_routing_pool_respects_difficulty_and_policy(tmp_path: Path) -> None:
    service = _service(tmp_path)
    assert service.routing_pool() == ["fast", "strong"]
    assert service.routing_pool("hard") == ["strong"]
    assert service.routing_pool(exclude=("fast",)) == ["strong"]


async def test_auto_spreads_packages_over_free_slots(tmp_path: Path, monkeypatch) -> None:
    service = _service(tmp_path)
    manager = JobManager.for_service(service)
    running: list[str] = []
    peak: dict[str, int] = {}
    release = asyncio.Event()

    async def runner(agent, prompt, workspace, write, model, timeout, **kwargs):
        name = next(key for key, value in service.config.agents.items() if value is agent)
        running.append(name)
        peak[name] = max(peak.get(name, 0), running.count(name))
        await release.wait()
        running.remove(name)
        return AgentResult("done", "1.2.21", {"input_tokens": 1})

    monkeypatch.setattr("frontierease.cli.run_agent", runner)
    jobs = [
        await manager.submit({"agent": "auto", "workspace": str(tmp_path), "prompt": f"p{i}"}) for i in range(5)
    ]
    for _ in range(50):
        await asyncio.sleep(0.01)
        if len(running) == 3:
            break
    # Two standard slots and the strong slot run at once; the other two packages wait for the next free slot.
    assert sorted(running) == ["fast", "fast", "strong"]
    release.set()
    results = [await manager.wait(job["job_id"], timeout_seconds=5) for job in jobs]
    assert all(result["ok"] for result in results)
    assert {result["routed_agent"] for result in results} <= {"fast", "strong"}
    assert peak == {"fast": 2, "strong": 1}


async def test_hard_package_only_uses_strong_worker(tmp_path: Path, monkeypatch) -> None:
    service = _service(tmp_path)
    used: list[str] = []

    async def runner(agent, *args, **kwargs):
        used.append(next(key for key, value in service.config.agents.items() if value is agent))
        return AgentResult("done", "1.2.21", {})

    monkeypatch.setattr("frontierease.cli.run_agent", runner)
    result = await service.execute(
        "delegate", {"agent": "auto", "difficulty": "hard", "workspace": str(tmp_path), "prompt": "p"}
    )
    assert result["ok"] and result["routed_agent"] == "strong" and used == ["strong"]


async def test_failed_standard_package_falls_back_to_strong(tmp_path: Path, monkeypatch) -> None:
    service = _service(tmp_path)
    prompts: list[tuple[str, str]] = []

    async def runner(agent, prompt, *args, **kwargs):
        name = next(key for key, value in service.config.agents.items() if value is agent)
        prompts.append((name, prompt))
        if name == "fast":
            raise BackendError("cli_failed", failure_source="exit_status")
        return AgentResult("done", "1.2.21", {})

    monkeypatch.setattr("frontierease.cli.run_agent", runner)
    result = await service.execute("delegate", {"agent": "auto", "workspace": str(tmp_path), "prompt": "build x"})
    assert result["ok"] and result["routed_agent"] == "strong"
    assert result["fallback_from"]["agent"] == "fast" and result["fallback_from"]["error"] == "cli_failed"
    assert [name for name, _ in prompts] == ["fast", "strong"]
    assert "previous worker" in prompts[1][1] and "build x" in prompts[1][1]
    assert service._route_load == {"fast": 0, "strong": 0}


async def test_explicit_fallback_agent_and_policy_refusals(tmp_path: Path, monkeypatch) -> None:
    service = _service(tmp_path)
    calls: list[str] = []

    async def runner(agent, *args, **kwargs):
        name = next(key for key, value in service.config.agents.items() if value is agent)
        calls.append(name)
        if name == "manual":
            raise BackendError("cli_failed", failure_source="exit_status")
        return AgentResult("done", "1.2.21", {})

    monkeypatch.setattr("frontierease.cli.run_agent", runner)
    result = await service.execute(
        "delegate", {"agent": "manual", "fallback_agent": "fast", "workspace": str(tmp_path), "prompt": "p"}
    )
    assert result["ok"] and calls == ["manual", "fast"] and result["routed_agent"] == "fast"
    # A refusal before any worker ran is not retried elsewhere.
    calls.clear()
    refused = await service.execute(
        "delegate",
        {"agent": "manual", "fallback_agent": "fast", "workspace": str(tmp_path), "prompt": "p", "paths": ["a"]},
    )
    assert refused["error"]["code"] == "invalid_paths" and calls == []


async def test_auto_without_pool_is_unavailable(tmp_path: Path) -> None:
    service = _service(tmp_path)
    result = await service.execute(
        "delegate", {"agent": "auto", "difficulty": "hard", "workspace": str(tmp_path), "prompt": "p",
                     "paths": ["x"], "write": True, "fallback_agent": "manual"}
    )
    assert result["ok"] is False or result["routed_agent"] == "strong"
    empty = Service(
        AppConfig.model_validate({**service.config.model_dump(mode="json"), "agents": {
            "manual": {"backend": "opencode", "locality": "local", "models": ["m"]}}}),
        TelemetryStore(tmp_path / "other.sqlite3"),
    )
    refused = await empty.execute("delegate", {"agent": "auto", "workspace": str(tmp_path), "prompt": "p"})
    assert refused["ok"] is False and refused["error"]["code"] == "agent_unavailable"


async def test_output_limit_is_continued_once_in_the_same_session(tmp_path: Path, monkeypatch) -> None:
    service = _service(tmp_path, continuation=True)
    calls: list[tuple[str, str | None]] = []

    async def runner(agent, prompt, workspace, write, model, timeout, **kwargs):
        calls.append((prompt, kwargs.get("resume_session_id")))
        if len(calls) == 1:
            raise BackendError(
                "output_limit",
                failure_source="protocol",
                metrics=TaskMetrics(output_tokens=100),
                session_id=SESSION,
            )
        return AgentResult("finished", "1.2.21", {"output_tokens": 20}, session_id=SESSION)

    monkeypatch.setattr("frontierease.cli.run_agent", runner)
    result = await service.execute("delegate", {"agent": "strong", "workspace": str(tmp_path), "prompt": "big"})
    assert result["ok"] and result["result"] == "finished"
    assert calls[1][1] == SESSION and "output limit" in calls[1][0]
    assert result["metrics"]["output_tokens"] == 120


def _cut_replies(monkeypatch: pytest.MonkeyPatch, seconds: float, *endings: AgentResult | BackendError) -> list[float]:
    """Every turn takes so many seconds and ends as given; returns the time limits the turns got."""
    clock, limits = [0.0], []

    async def runner(agent, prompt, workspace, write, model, timeout, **kwargs):
        limits.append(timeout)
        clock[0] += seconds
        ending = endings[len(limits) - 1]
        if isinstance(ending, BackendError):
            raise ending
        return ending

    monkeypatch.setattr("frontierease.cli.run_agent", runner)
    monkeypatch.setattr("frontierease.service.time.perf_counter", lambda: clock[0])
    return limits


def _cut(output_tokens: int) -> BackendError:
    return BackendError("output_limit", metrics=TaskMetrics(output_tokens=output_tokens), session_id=SESSION)


@pytest.mark.parametrize(
    ("last", "code", "tokens"),
    [
        (AgentResult("finished", "1.2.21", {"output_tokens": 20}, session_id=SESSION), None, 120),
        (_cut(20), "output_limit", 120),
        (BackendError("timeout"), "task_timeout", 100),
    ],
)
async def test_both_parts_of_a_cut_reply_share_the_time_and_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, last: AgentResult | BackendError, code: str | None, tokens: int
) -> None:
    service = _service(tmp_path, continuation=True)
    limits = _cut_replies(monkeypatch, 50, _cut(100), last)
    result = await service.execute("delegate", {"agent": "strong", "workspace": str(tmp_path), "prompt": "big"})
    assert limits == [120, 70] and (result.get("error") or {}).get("code") == code
    assert result["metrics"]["output_tokens"] == tokens


async def test_no_continuation_without_time_left(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    service = _service(tmp_path, continuation=True)
    limits = _cut_replies(monkeypatch, 120, _cut(100))
    result = await service.execute("delegate", {"agent": "strong", "workspace": str(tmp_path), "prompt": "big"})
    assert limits == [120] and result["error"]["code"] == "output_limit"


def test_tool_schema_offers_auto_only_with_a_pool() -> None:
    from frontierease.mcp_server import _make_tools

    def delegate_props(**kwargs):
        tools = {tool.name: tool for tool in _make_tools(["fast", "strong"], ["pytest"], **kwargs)}
        return tools["delegate_async"].inputSchema["properties"]

    routed = delegate_props(routing=True)
    assert routed["agent"]["enum"] == ["fast", "strong", "auto"]
    assert routed["difficulty"]["enum"] == ["normal", "hard"]
    assert routed["fallback_agent"]["enum"] == ["fast", "strong"]
    plain = delegate_props()
    assert "auto" not in plain["agent"]["enum"] and "difficulty" not in plain
