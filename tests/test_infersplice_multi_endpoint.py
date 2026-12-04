"""Independent endpoint budgets across direct inference and native-agent scheduling."""

import asyncio
import json
from collections import Counter

import httpx
import pytest

from infersplice import api, cli
from infersplice.config import AppConfig
from infersplice.jobs import JobManager
from infersplice.service import Service
from infersplice.telemetry import TelemetryStore

_ASYNC_CLIENT = httpx.AsyncClient


class HeldCompletions:
    """Two distinct loopback routes whose response timing is controlled by events."""

    def __init__(self):
        self.arrivals = asyncio.Queue()
        self.release = {name: asyncio.Event() for name in ("qwen", "deepseek")}
        self.requests = []
        self.active = Counter()
        self.peak = Counter()

    async def handle(self, request):
        assert request.url.path == "/v1/chat/completions"
        name = {19101: "qwen", 19102: "deepseek"}[request.url.port]
        payload = json.loads(request.content)
        assert payload["model"] == f"synthetic-{name}-served-model"
        assert request.headers["authorization"] == f"Bearer synthetic-{name}-key"
        self.requests.append((name, payload))
        self.active[name] += 1
        self.peak[name] = max(self.peak[name], self.active[name])
        await self.arrivals.put(name)
        try:
            await self.release[name].wait()
            output_tokens = 2 if name == "qwen" else 3
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": f"{name} answer"}, "finish_reason": "stop"}],
                    "usage": {
                        "prompt_tokens": 5,
                        "completion_tokens": output_tokens,
                        "total_tokens": 5 + output_tokens,
                    },
                },
            )
        finally:
            self.active[name] -= 1

    async def next_arrival(self, name):
        assert await asyncio.wait_for(self.arrivals.get(), 2) == name


@pytest.fixture
def endpoints(tmp_path, monkeypatch):
    controller = HeldCompletions()

    def factory(**options):
        assert options["trust_env"] is False
        assert options["follow_redirects"] is False
        return _ASYNC_CLIENT(transport=httpx.MockTransport(controller.handle), **options)

    monkeypatch.setattr(api.httpx, "AsyncClient", factory)
    for name in ("qwen", "deepseek"):
        monkeypatch.setenv(f"SYNTHETIC_{name.upper()}_KEY", f"synthetic-{name}-key")
    config = AppConfig.model_validate(
        {
            "max_parallel": 4,
            "workspaces": [str(tmp_path)],
            "providers": {name: {"protocol": "openai-compatible"} for name in ("qwen", "deepseek")},
            "endpoints": {
                name: {
                    "provider": name,
                    "base_url": f"http://127.0.0.1:{port}/v1",
                    "locality": "local",
                    "api_key_env": f"SYNTHETIC_{name.upper()}_KEY",
                    "max_parallel": limit,
                }
                for name, port, limit in (("qwen", 19101, 1), ("deepseek", 19102, 2))
            },
            "models": {
                alias: {"provider": name, "endpoint": name, "name": f"synthetic-{name}-served-model"}
                for alias, name in (("qwen", "qwen"), ("qwen-alias", "qwen"), ("deepseek", "deepseek"))
            },
            "agents": {
                name: {"backend": "opencode", "locality": "local", "models": [name], "max_parallel": 3}
                for name in ("qwen", "deepseek")
            },
        }
    )
    service = Service(config, TelemetryStore(tmp_path / "telemetry.sqlite3"))
    return service, controller


def _arguments(name, workspace=None):
    arguments = {"model": name, "prompt": "synthetic non-sensitive task"}
    if workspace is not None:
        arguments.update(agent=name, workspace=str(workspace))
    return arguments


def _native_api_fixture(monkeypatch, service):
    calls = []

    async def run_agent(agent, prompt, workspace, write, model, timeout, endpoint=None):
        assert agent.backend == "opencode" and endpoint is not None
        assert endpoint.provider_id == model.provider
        assert endpoint.base_url.endswith("/v1")
        assert workspace.is_dir() and write is False
        calls.append(model.provider)
        result = await api.ask(service.config, model.provider, prompt)
        return cli.AgentResult(result["result"], "fixture-version", result["metrics"])

    monkeypatch.setattr(cli, "run_agent", run_agent)
    return calls


async def test_two_self_hosted_endpoints_apply_distinct_limits_and_keep_routes_separate(endpoints):
    service, controller = endpoints
    pending = []
    try:
        pending.append(asyncio.create_task(service.execute("ask", _arguments("qwen"))))
        await controller.next_arrival("qwen")
        duplicate = await service.execute("ask", _arguments("qwen-alias"))
        assert duplicate["error"]["code"] == "busy"
        for _ in range(2):
            pending.append(asyncio.create_task(service.execute("ask", _arguments("deepseek"))))
            await controller.next_arrival("deepseek")
        assert service.health_check()["active"] == 3
        assert (await service.execute("ask", _arguments("deepseek")))["error"]["code"] == "busy"
        assert len(controller.requests) == 3
        controller.release["deepseek"].set()
        second_results = await asyncio.gather(*pending[1:])
        assert all(result["ok"] and result["metrics"]["output_tokens"] == 3 for result in second_results)
        assert not pending[0].done()
        controller.release["qwen"].set()
        first = await pending[0]
        assert first["ok"] and first["metrics"]["output_tokens"] == 2
        assert controller.peak == {"qwen": 1, "deepseek": 2}
        assert service.health_check()["active"] == 0
    finally:
        for event in controller.release.values():
            event.set()
        await asyncio.gather(*pending, return_exceptions=True)


@pytest.mark.parametrize("first_operation", ["ask", "delegate"])
async def test_consultation_and_opencode_share_only_the_selected_endpoint_budget(
    endpoints, tmp_path, monkeypatch, first_operation
):
    service, controller = endpoints
    native_calls = _native_api_fixture(monkeypatch, service)
    other_operation = "delegate" if first_operation == "ask" else "ask"
    first_workspace = tmp_path if first_operation == "delegate" else None
    other_workspace = tmp_path if other_operation == "delegate" else None
    pending = []
    try:
        pending.append(asyncio.create_task(service.execute(first_operation, _arguments("qwen", first_workspace))))
        await controller.next_arrival("qwen")
        blocked = await service.execute(other_operation, _arguments("qwen", other_workspace))
        assert blocked["error"]["code"] == "busy"
        pending.append(asyncio.create_task(service.execute(other_operation, _arguments("deepseek", other_workspace))))
        await controller.next_arrival("deepseek")
        assert service.health_check()["active"] == 2
        for event in controller.release.values():
            event.set()
        results = await asyncio.gather(*pending)
        assert [result["result"] for result in results] == ["qwen answer", "deepseek answer"]
        assert all(result["ok"] for result in results)
        assert native_calls == ["qwen" if first_operation == "delegate" else "deepseek"]
        assert controller.peak == {"qwen": 1, "deepseek": 1}
        assert service.health_check()["active"] == 0
    finally:
        for event in controller.release.values():
            event.set()
        await asyncio.gather(*pending, return_exceptions=True)


async def test_cancelled_endpoint_request_releases_its_budget_without_interrupting_the_other_endpoint(endpoints):
    service, controller = endpoints
    pending = []
    try:
        qwen = asyncio.create_task(service.execute("ask", _arguments("qwen")))
        pending.append(qwen)
        await controller.next_arrival("qwen")
        other = asyncio.create_task(service.execute("ask", _arguments("deepseek")))
        pending.append(other)
        await controller.next_arrival("deepseek")
        qwen.cancel()
        with pytest.raises(asyncio.CancelledError):
            await qwen
        assert controller.active == {"qwen": 0, "deepseek": 1}
        replacement = asyncio.create_task(service.execute("ask", _arguments("qwen-alias")))
        pending.append(replacement)
        await controller.next_arrival("qwen")
        assert not other.done()
        for event in controller.release.values():
            event.set()
        assert (await replacement)["ok"] and (await other)["ok"]
        assert service.health_check()["active"] == 0
    finally:
        for event in controller.release.values():
            event.set()
        await asyncio.gather(*pending, return_exceptions=True)


async def test_async_jobs_run_independent_endpoint_agents_and_wait_once_for_both(endpoints, tmp_path, monkeypatch):
    service, controller = endpoints
    calls = _native_api_fixture(monkeypatch, service)
    jobs = JobManager.for_service(service)
    try:
        first = await jobs.submit(_arguments("qwen", tmp_path), request_id="qwen-fixture")
        await controller.next_arrival("qwen")
        second = await jobs.submit(_arguments("deepseek", tmp_path), request_id="deepseek-fixture")
        await controller.next_arrival("deepseek")
        saturated = await jobs.submit(_arguments("qwen", tmp_path), request_id="qwen-saturated")
        rejected = await jobs.wait(saturated["job_id"], timeout_seconds=2)
        assert rejected["status"] == "failed" and rejected["error"]["code"] == "busy"
        assert calls == ["qwen", "deepseek"]
        controller.release["qwen"].set()
        controller.release["deepseek"].set()
        result = await jobs.wait_many([first["job_id"], second["job_id"]], timeout_seconds=2)
        assert result["wait_timed_out"] is False
        assert [record["status"] for record in result["jobs"]] == ["succeeded", "succeeded"]
        assert [record["metrics"]["output_tokens"] for record in result["jobs"]] == [2, 3]
        assert controller.peak == {"qwen": 1, "deepseek": 1}
        assert service.health_check()["active"] == 0
    finally:
        for event in controller.release.values():
            event.set()
        await jobs.close()
