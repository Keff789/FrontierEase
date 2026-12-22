"""Batch delegation: start several packages of one template with a single MCP tool call."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator
from mcp.shared.memory import create_connected_server_and_client_session

from frontierease import mcp_server
from frontierease.cli import AgentResult
from frontierease.config import AppConfig
from frontierease.jobs import JobManager
from frontierease.mcp_server import MAX_BATCH, _make_tools
from frontierease.service import Service
from frontierease.telemetry import TelemetryStore
from frontierease.templates import resolve_templates


def _service(tmp_path: Path, **extra: Any) -> tuple[Service, Path]:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    data: dict[str, Any] = {
        "workspaces": [str(workspace)],
        "allow_write": True,
        "max_parallel": 4,
        "providers": {"local": {"protocol": "openai-compatible"}},
        "endpoints": {"loopback": {"provider": "local", "base_url": "http://127.0.0.1:8000/v1", "max_parallel": 4}},
        "models": {"m": {"name": "m", "provider": "local", "endpoint": "loopback"}},
        "agents": {
            "coder": {"backend": "opencode", "locality": "local", "models": ["m"]},
            "second": {"backend": "opencode", "locality": "local", "models": ["m"]},
        },
        **extra,
    }
    return Service(AppConfig.model_validate(data), TelemetryStore(tmp_path / "telemetry.sqlite3")), workspace


def _item(name: str) -> dict[str, str]:
    return {"module": f"pkg/{name}.py", "tests": f"tests/test_{name}.py", "spec": f"SPEC.md#{name}"}


def _capturing(service: Service, monkeypatch: pytest.MonkeyPatch, expected: int) -> tuple[list[dict[str, Any]], JobManager]:
    """Replace service.execute with a recorder and rebuild the job manager around it."""
    calls: list[dict[str, Any]] = []
    done = asyncio.Event()

    async def fake_execute(_operation: str, arguments: dict[str, Any]) -> dict[str, Any]:
        calls.append(dict(arguments))
        if len(calls) == expected:
            done.set()
        return {"ok": True, "result": "done"}

    monkeypatch.setattr(service, "execute", fake_execute)
    jobs = JobManager.for_service(service)
    return calls, jobs


async def _call(server, name: str, arguments: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
    async with create_connected_server_and_client_session(server) as client:
        result = await client.call_tool(name, arguments)
    return result.isError, json.loads(result.content[0].text)


async def test_three_items_submit_three_jobs_with_their_own_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, workspace = _service(tmp_path)
    calls, jobs = _capturing(service, monkeypatch, 3)
    server = mcp_server.make_server(service, jobs=jobs)
    try:
        isError, payload = await _call(
            server,
            "delegate_async",
            {
                "agent": "coder",
                "workspace": str(workspace),
                "template": "module",
                "batch": [_item("a"), _item("b"), _item("c")],
            },
        )
        assert not isError
        assert payload["ok"] is True
        assert len(payload["jobs"]) == 3 and len(payload["job_ids"]) == 3
        assert [job["job_id"] for job in payload["jobs"]] == payload["job_ids"]
        assert all(job["ok"] and job["status"] == "pending" for job in payload["jobs"])
        await asyncio.wait_for(done_of(calls, 3), 5)
    finally:
        await jobs.close()
    # Each package derives its own paths from its own vars through the template.
    assert [call["paths"] for call in calls] == [
        ["pkg/a.py", "tests/test_a.py"],
        ["pkg/b.py", "tests/test_b.py"],
        ["pkg/c.py", "tests/test_c.py"],
    ]
    assert all(call["template"] == "module" and call["write"] is True for call in calls)


async def done_of(calls: list[dict[str, Any]], count: int) -> None:
    while len(calls) < count:
        await asyncio.sleep(0.01)


async def test_item_vars_override_top_level_vars(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    service, workspace = _service(tmp_path)
    calls, jobs = _capturing(service, monkeypatch, 2)
    server = mcp_server.make_server(service, jobs=jobs)
    try:
        isError, payload = await _call(
            server,
            "delegate_async",
            {
                "agent": "coder",
                "workspace": str(workspace),
                "template": "module",
                "vars": {"notes": "shared note", "spec": "SPEC.md#shared"},
                "batch": [
                    {"module": "pkg/one.py", "tests": "tests/test_one.py", "notes": "item note"},
                    {"module": "pkg/two.py", "tests": "tests/test_two.py", "spec": "SPEC.md#two"},
                ],
            },
        )
        assert not isError and len(payload["jobs"]) == 2
        await done_of(calls, 2)
    finally:
        await jobs.close()
    first, second = calls
    # The item wins over top-level vars; a shared top-level value survives when the item omits it.
    assert first["vars"]["notes"] == "item note" and first["vars"]["spec"] == "SPEC.md#shared"
    assert second["vars"]["notes"] == "shared note" and second["vars"]["spec"] == "SPEC.md#two"
    assert first["paths"] == ["pkg/one.py", "tests/test_one.py"]
    assert second["paths"] == ["pkg/two.py", "tests/test_two.py"]


@pytest.mark.parametrize(
    ("broken", "code"),
    [
        ({"module": "pkg/x.py", "spec": "SPEC.md#x"}, "invalid_template"),  # missing required "tests"
        ({"module": "../x.py", "tests": "tests/test_x.py", "spec": "SPEC.md#x"}, "invalid_paths"),
    ],
)
async def test_invalid_item_reports_its_index_and_submits_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, broken: dict[str, str], code: str
) -> None:
    service, workspace = _service(tmp_path)
    calls, jobs = _capturing(service, monkeypatch, 3)
    server = mcp_server.make_server(service, jobs=jobs)
    try:
        isError, payload = await _call(
            server,
            "delegate_async",
            {
                "agent": "coder",
                "workspace": str(workspace),
                "template": "module",
                "batch": [_item("a"), broken, _item("c")],
            },
        )
        await asyncio.sleep(0.05)
    finally:
        await jobs.close()
    assert isError
    assert payload["error"]["code"] == code
    assert payload["error"]["detail"]["item"] == 1
    assert ("required" in payload["error"]["detail"]) == (code == "invalid_template")
    assert calls == []  # all-or-nothing: nothing was submitted


async def test_paths_with_batch_is_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    service, workspace = _service(tmp_path)
    calls, jobs = _capturing(service, monkeypatch, 1)
    server = mcp_server.make_server(service, jobs=jobs)
    try:
        isError, payload = await _call(
            server,
            "delegate_async",
            {
                "agent": "coder",
                "workspace": str(workspace),
                "template": "module",
                "paths": ["pkg/a.py"],
                "batch": [_item("a")],
            },
        )
    finally:
        await jobs.close()
    assert isError and payload["error"]["code"] == "invalid_arguments"
    assert calls == []


async def test_batch_without_template_is_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    service, workspace = _service(tmp_path)
    calls, jobs = _capturing(service, monkeypatch, 1)
    server = mcp_server.make_server(service, jobs=jobs)
    try:
        isError, payload = await _call(
            server,
            "delegate_async",
            {"agent": "coder", "workspace": str(workspace), "batch": [{"notes": "x"}]},
        )
    finally:
        await jobs.close()
    assert isError and payload["error"]["code"] == "invalid_arguments"
    assert calls == []


def test_schema_bounds_batch_size() -> None:
    templates = resolve_templates()
    tools = {tool.name: tool for tool in _make_tools(["worker"], ["pytest"], templates=templates)}
    validator = Draft202012Validator(tools["delegate_async"].inputSchema)
    batch = tools["delegate_async"].inputSchema["properties"]["batch"]
    assert batch["maxItems"] == MAX_BATCH == 10 and batch["minItems"] == 1
    base = {"agent": "worker", "workspace": "/w"}
    assert validator.is_valid({**base, "template": "module", "batch": [_item("a")]})
    assert not validator.is_valid({**base, "template": "module", "batch": []})
    assert not validator.is_valid({**base, "template": "module", "batch": [_item(f"i{n}") for n in range(11)]})
    assert not validator.is_valid({**base, "batch": [_item("a")]})  # batch without template
    # A single delegation still works unchanged.
    assert validator.is_valid({**base, "template": "module", "vars": _item("a")})


async def test_blocking_batch_waits_for_all_jobs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # coder runs up to three packages at once so a three-item batch does not hit the agent's own parallel limit.
    service, workspace = _service(
        tmp_path,
        agents={"coder": {"backend": "opencode", "locality": "local", "models": ["m"], "max_parallel": 3}},
    )

    async def runner(_agent: Any, _prompt: str, *_args: Any, **_kwargs: Any) -> AgentResult:
        return AgentResult("done", "1.0", {})

    monkeypatch.setattr("frontierease.cli.run_agent", runner)
    jobs = JobManager.for_service(service)
    server = mcp_server.make_server(service, jobs=jobs)
    try:
        isError, payload = await _call(
            server,
            "delegate_blocking",
            {
                "agent": "coder",
                "workspace": str(workspace),
                "template": "module",
                "batch": [_item("a"), _item("b"), _item("c")],
                "wait_timeout_seconds": 20,
            },
        )
    finally:
        await jobs.close()
    assert not isError
    assert payload["ok"] is True and payload["wait_timed_out"] is False
    assert len(payload["jobs"]) == 3
    assert {job["status"] for job in payload["jobs"]} == {"succeeded"}


async def test_request_id_is_suffixed_per_package(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    service, workspace = _service(tmp_path)
    _calls, jobs = _capturing(service, monkeypatch, 3)
    server = mcp_server.make_server(service, jobs=jobs)
    try:
        isError, payload = await _call(
            server,
            "delegate_async",
            {
                "agent": "coder",
                "workspace": str(workspace),
                "template": "module",
                "request_id": "wave",
                "batch": [_item("a"), _item("b"), _item("c")],
            },
        )
        assert not isError and len(payload["jobs"]) == 3
    finally:
        await jobs.close()
    assert {"wave:0", "wave:1", "wave:2"} <= set(jobs._requests)
