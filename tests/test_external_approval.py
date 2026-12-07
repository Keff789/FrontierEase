"""Operator approval of an external agent replaces per-call consent, but never overrides confidential requests."""

import pytest

from frontierease.cli import AgentResult
from frontierease.config import AppConfig
from frontierease.mcp_server import _delegate_description
from frontierease.service import Service
from frontierease.telemetry import TelemetryStore


def make_service(tmp_path, *, approved):
    data = {
        "workspaces": [str(tmp_path)],
        "allow_write": True,
        "providers": {"official": {"protocol": "cli"}},
        "agents": {"worker": {"backend": "codex", "models": ["test"], "external_approved": approved}},
        "models": {"test": {"name": "default", "provider": "official"}},
    }
    return Service(AppConfig.model_validate(data), TelemetryStore(tmp_path / "telemetry.sqlite3"))


@pytest.fixture
def runner(monkeypatch):
    async def run(*_args, **_kwargs):
        return AgentResult("ok", "1.0", {})

    monkeypatch.setattr("frontierease.cli.run_agent", run)


def request(tmp_path, **extra):
    return {"agent": "worker", "prompt": "p", "workspace": str(tmp_path), **extra}


@pytest.mark.asyncio
async def test_approved_agent_needs_no_allow_external(tmp_path, runner):
    svc = make_service(tmp_path, approved=True)
    assert (await svc.execute("delegate", request(tmp_path)))["ok"] is True


@pytest.mark.asyncio
async def test_confidential_request_still_blocks_an_approved_agent(tmp_path, runner):
    svc = make_service(tmp_path, approved=True)
    result = await svc.execute("delegate", request(tmp_path, confidential=True, allow_external=True))
    assert result["ok"] is False and result["error"]["code"] == "external_denied"


@pytest.mark.asyncio
async def test_unapproved_external_agent_still_requires_consent(tmp_path, runner):
    svc = make_service(tmp_path, approved=False)
    denied = await svc.execute("delegate", request(tmp_path))
    assert denied["ok"] is False and denied["error"]["code"] == "external_denied"
    assert (await svc.execute("delegate", request(tmp_path, allow_external=True)))["ok"] is True


def test_description_marks_approved_agents(tmp_path):
    agents = make_service(tmp_path, approved=True).config.agents
    assert "no allow_external needed" in _delegate_description("Run.", agents, {})
    assert "allow_external" not in _delegate_description(
        "Run.", make_service(tmp_path, approved=False).config.agents, {}
    )
