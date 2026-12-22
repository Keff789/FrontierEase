"""Reserve agents never take a package first; they receive packages that failed on a strong worker."""

from __future__ import annotations

from pathlib import Path

import pytest

from frontierease.cli import AgentResult
from frontierease.config import AppConfig
from frontierease.errors import BackendError
from frontierease.service import Service
from frontierease.telemetry import TelemetryStore


def _service(tmp_path: Path, *, standard: bool = True) -> Service:
    def agent(routing: str) -> dict:
        return {"backend": "opencode", "locality": "local", "models": ["m"], "routing": routing}

    agents = {"strong": agent("strong"), "reserve_a": agent("reserve"), "reserve_b": agent("reserve")}
    if standard:
        agents["fast"] = agent("standard")
    data = {
        "workspaces": [str(tmp_path)],
        "allow_write": True,
        "max_parallel": 8,
        "providers": {"local": {"protocol": "openai-compatible"}},
        "endpoints": {"loopback": {"provider": "local", "base_url": "http://127.0.0.1:8000/v1", "max_parallel": 8}},
        "models": {"m": {"name": "m", "provider": "local", "endpoint": "loopback"}},
        "agents": agents,
    }
    return Service(AppConfig.model_validate(data), TelemetryStore(tmp_path / "telemetry.sqlite3"))


def _runner(service: Service, outcomes: dict[str, Exception | None], calls: list[tuple[str, str]]):
    async def runner(agent, prompt, *args, **kwargs):
        name = next(key for key, value in service.config.agents.items() if value is agent)
        calls.append((name, prompt))
        error = outcomes.get(name)
        if error is not None:
            raise error
        return AgentResult(f"done by {name}", "1.2.21", {})

    return runner


def test_reserve_agents_are_not_in_the_first_choice_pools(tmp_path: Path) -> None:
    service = _service(tmp_path)
    assert service.routing_pool() == ["strong", "fast"]
    assert service.routing_pool("hard") == ["strong"]
    assert service.routing_pool("reserve") == ["reserve_a", "reserve_b"]


async def test_package_escalates_standard_strong_reserve(tmp_path: Path, monkeypatch) -> None:
    service = _service(tmp_path)
    calls: list[tuple[str, str]] = []
    failed = BackendError("cli_failed", failure_source="exit_status")
    monkeypatch.setattr(
        "frontierease.cli.run_agent",
        _runner(service, {"fast": failed, "strong": failed, "reserve_b": failed}, calls),
    )
    result = await service.execute("delegate", {"agent": "auto", "workspace": str(tmp_path), "prompt": "build x"})
    assert result["ok"] and result["routed_agent"] == "reserve_a"
    assert [name for name, _ in calls] == ["fast", "strong", "reserve_a"]
    assert [step["agent"] for step in result["fallback_chain"]] == ["fast", "strong"]
    assert result["fallback_from"]["agent"] == "strong"
    assert all("previous worker" in prompt and "build x" in prompt for _, prompt in calls[1:])
    assert all(load == 0 for load in service._route_load.values())


async def test_escalation_stops_after_two_fallbacks(tmp_path: Path, monkeypatch) -> None:
    service = _service(tmp_path)
    calls: list[tuple[str, str]] = []
    failed = BackendError("cli_failed", failure_source="exit_status")
    monkeypatch.setattr(
        "frontierease.cli.run_agent",
        _runner(service, {name: failed for name in ("fast", "strong", "reserve_a", "reserve_b")}, calls),
    )
    result = await service.execute("delegate", {"agent": "auto", "workspace": str(tmp_path), "prompt": "p"})
    assert result["ok"] is False and len(calls) == 3
    assert len(result["fallback_chain"]) == 2


async def test_quota_limited_reserve_hands_on_without_counting(tmp_path: Path, monkeypatch) -> None:
    service = _service(tmp_path)
    calls: list[tuple[str, str]] = []
    failed = BackendError("cli_failed", failure_source="exit_status")
    limited = BackendError("acp_usage_limited", failure_source="protocol")
    monkeypatch.setattr(
        "frontierease.cli.run_agent",
        _runner(service, {"fast": failed, "strong": failed, "reserve_a": limited}, calls),
    )
    result = await service.execute(
        "delegate", {"agent": "auto", "workspace": str(tmp_path), "prompt": "build x"}
    )
    assert result["ok"] and result["routed_agent"] == "reserve_b"
    assert [name for name, _ in calls] == ["fast", "strong", "reserve_a", "reserve_b"]
    # The last worker learns what the strong worker did, not that the quota-limited one did nothing.
    assert "cli_failed" in calls[3][1] and "acp_usage_limited" not in calls[3][1]


async def test_hard_package_falls_back_from_strong_to_reserve(tmp_path: Path, monkeypatch) -> None:
    service = _service(tmp_path, standard=False)
    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(
        "frontierease.cli.run_agent",
        _runner(service, {"strong": BackendError("cli_failed", failure_source="exit_status")}, calls),
    )
    result = await service.execute(
        "delegate", {"agent": "auto", "difficulty": "hard", "workspace": str(tmp_path), "prompt": "p"}
    )
    assert result["ok"] and result["routed_agent"] in {"reserve_a", "reserve_b"}
    assert [name for name, _ in calls][0] == "strong" and len(calls) == 2


def test_reserve_only_configuration_offers_no_auto(tmp_path: Path) -> None:
    from frontierease.mcp_server import _make_tools

    service = _service(tmp_path)
    assert any(agent.routing == "reserve" for agent in service.config.agents.values())
    tools = {tool.name: tool for tool in _make_tools(["reserve_a"], [], routing=False)}
    assert "auto" not in tools["delegate_async"].inputSchema["properties"]["agent"]["enum"]


@pytest.mark.parametrize(
    "code",
    ["acp_usage_limited", "acp_auth_required", "acp_handshake_failed", "acp_profile_busy", "initialization_timeout"],
)
async def test_a_worker_that_never_started_does_not_use_up_an_attempt(tmp_path: Path, monkeypatch, code: str) -> None:
    service = _service(tmp_path)
    calls: list[tuple[str, str]] = []
    failed = BackendError("cli_failed", failure_source="exit_status")
    not_started = BackendError(code, detail={"message": "too old a processor"})
    monkeypatch.setattr(
        "frontierease.cli.run_agent",
        _runner(service, {"fast": failed, "strong": failed, "reserve_a": not_started}, calls),
    )
    result = await service.execute("delegate", {"agent": "auto", "workspace": str(tmp_path), "prompt": "p"})
    assert result["ok"] and result["routed_agent"] == "reserve_b"
    assert calls[-1][1] == calls[-2][1]  # what the worker before that one left is still what counts
    assert [step.get("detail") for step in result["fallback_chain"]] == [None, None, {"message": "too old a processor"}]

