"""Contract checks for the disabled template and explicitly scoped MCP operations."""

import json
import sqlite3
from pathlib import Path

import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from infersplice.config import AppConfig, load_config
from infersplice.mcp_server import make_server
from infersplice.service import Service
from infersplice.telemetry import TaskMetrics, TelemetryStore


async def test_disabled_self_hosted_profile_loads_without_endpoint_or_credentials(tmp_path, monkeypatch):
    monkeypatch.delenv("FRONTIEREASE_DEEPSEEK_URL", raising=False)
    monkeypatch.delenv("FRONTIEREASE_DEEPSEEK_MODEL_ID", raising=False)
    sample = Path(__file__).resolve().parents[1] / "examples/self-hosted-deepseek.yaml"
    service = Service(load_config(sample), TelemetryStore(tmp_path / "telemetry.db"))
    assert service.list_models()["models"][0]["ask"] is False
    async with create_connected_server_and_client_session(make_server(service)) as client:
        for tool, args in (
            ("probe_endpoint", {"endpoint": "deepseek-local"}),
            ("ask", {"model": "deepseek-flash", "prompt": "Synthetic", "stream": True}),
        ):
            result = await client.call_tool(tool, args)
            assert result.isError
            assert json.loads(result.content[0].text)["error"] == {"code": "endpoint_disabled"}


async def test_stream_flag_is_opt_in_and_throughput_is_derived_from_saved_metrics(tmp_path, monkeypatch):
    cfg = AppConfig.model_validate(
        {
            "providers": {"fixture": {}},
            "endpoints": {"fixture": {"provider": "fixture", "base_url": "http://127.0.0.1:8080/v1"}},
            "models": {"fixture": {"provider": "fixture", "endpoint": "fixture", "name": "synthetic"}},
        }
    )
    observed = []

    async def ask(_config, _model, _prompt, *, allow_external, stream=False):
        assert not allow_external
        observed.append(stream)
        return {"result": "synthetic answer", "metrics": {"output_tokens": 25, "backend_roundtrip_ms": 500.0}}

    monkeypatch.setattr("infersplice.api.ask", ask)
    telemetry = TelemetryStore(tmp_path / "telemetry.db")
    async with create_connected_server_and_client_session(make_server(Service(cfg, telemetry))) as client:
        for kwargs in ({}, {"stream": True}):
            result = await client.call_tool("ask", {"model": "fixture", "prompt": "Synthetic", **kwargs})
            data = json.loads(result.content[0].text)
            assert not result.isError
            assert data["metrics"]["output_tokens_per_second"] == pytest.approx(50.0)
    assert observed == [False, True]
    assert telemetry.get_task(data["task_id"]).metrics.output_tokens_per_second == pytest.approx(50.0)
    with sqlite3.connect(tmp_path / "telemetry.db") as connection:
        saved_metrics = connection.execute("SELECT metrics_json FROM tasks").fetchall()
    assert all("output_tokens_per_second" not in json.loads(row[0]) for row in saved_metrics)
    assert TaskMetrics(output_tokens=0, backend_roundtrip_ms=500.0).output_tokens_per_second == 0
    assert TaskMetrics(backend_roundtrip_ms=500.0).output_tokens_per_second is None
