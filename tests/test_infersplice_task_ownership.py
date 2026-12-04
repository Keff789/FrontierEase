"""Shared journal writes are authorized by server-generated service ownership."""

import asyncio
import json
import sqlite3
from pathlib import Path

import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from infersplice.config import AppConfig
from infersplice.errors import BackendError
from infersplice.feedback import Feedback, Issue
from infersplice.mcp_server import make_server
from infersplice.service import Service
from infersplice.telemetry import TelemetryStore


def services(path: Path) -> tuple[Service, Service]:
    return Service(AppConfig(), TelemetryStore(path)), Service(AppConfig(), TelemetryStore(path))


def feedback(task_id: str) -> dict:
    return {"task_id": task_id, "dimension": "caller_evaluation", "value": "accepted"}


def issue(task_id: str) -> dict:
    return {"task_id": task_id, "category": "configuration", "basis": "observed_symptom"}


async def test_same_service_retains_feedback_and_issue_behavior(tmp_path: Path) -> None:
    own, other = services(tmp_path / "journal.sqlite3")
    result = await own.execute("ask", {"model": "missing", "prompt": "synthetic"})
    assert result["error"]["code"] == "unknown_model"
    task_id = result["task_id"]
    assert own.report_feedback(feedback(task_id))["ok"]
    assert own.report_issue(issue(task_id))["ok"]
    # Existing rows cannot be learned or re-accepted by another owner through duplicate handling.
    for report, payload in ((other.report_feedback, feedback(task_id)), (other.report_issue, issue(task_id))):
        with pytest.raises(BackendError, match="^unknown_task$"):
            report(payload)
    record = other.telemetry.get_task(task_id)
    assert record.task_id == task_id
    assert "owner" not in repr(result).lower() and "owner" not in repr(record.to_dict()).lower()


async def test_simultaneous_services_only_write_their_own_tasks(tmp_path: Path) -> None:
    first, second = services(tmp_path / "journal.sqlite3")
    a, b = await asyncio.gather(
        first.execute("ask", {"model": "missing", "prompt": "first synthetic"}),
        second.execute("ask", {"model": "missing", "prompt": "second synthetic"}),
    )
    assert a["task_id"] != b["task_id"]
    for service, own, foreign in ((first, a, b), (second, b, a)):
        for report, payload in ((service.report_feedback, feedback), (service.report_issue, issue)):
            with pytest.raises(BackendError, match="^unknown_task$"):
                report(payload(foreign["task_id"]))
            assert report(payload(own["task_id"]))["ok"]
    assert len(first.telemetry.list_feedback()) == 2


async def test_new_service_cannot_claim_previous_service_tasks(tmp_path: Path) -> None:
    path = tmp_path / "journal.sqlite3"
    original = Service(AppConfig(), TelemetryStore(path))
    result = await original.execute("ask", {"model": "missing", "prompt": "synthetic"})
    reopened = Service(AppConfig(), TelemetryStore(path))
    with pytest.raises(BackendError, match="^unknown_task$"):
        reopened.report_feedback(feedback(result["task_id"]))
    with pytest.raises(BackendError, match="^unknown_task$"):
        reopened.report_issue(issue(result["task_id"]))
    assert reopened.telemetry.get_task(result["task_id"]).status == "failed"


async def test_separate_mcp_connections_do_not_accept_foreign_or_spoofed_ownership(tmp_path: Path) -> None:
    first, second = services(tmp_path / "journal.sqlite3")
    async with create_connected_server_and_client_session(make_server(first)) as client_a:
        async with create_connected_server_and_client_session(make_server(second)) as client_b:
            response = await client_a.call_tool("ask", {"model": "missing", "prompt": "synthetic"})
            task_id = json.loads(response.content[0].text)["task_id"]
            for name, arguments in (("report_feedback", feedback(task_id)), ("report_issue", issue(task_id))):
                denied = await client_b.call_tool(name, arguments)
                assert denied.isError and json.loads(denied.content[0].text) == {
                    "ok": False,
                    "error": {"code": "unknown_task"},
                }
                spoofed = await client_b.call_tool(name, {**arguments, "owner_id": first._owner_id})
                assert spoofed.isError and json.loads(spoofed.content[0].text)["error"]["code"] == "invalid_arguments"
                accepted = await client_a.call_tool(name, arguments)
                assert not accepted.isError


def test_legacy_history_remains_readable_and_available_to_the_operator(tmp_path: Path) -> None:
    path = tmp_path / "journal.sqlite3"
    store = TelemetryStore(path)
    task = store.start_task(backend="synthetic")
    store.finish_task(task.task_id, status="completed")
    with sqlite3.connect(path) as connection:
        connection.execute("DROP TABLE task_owners")
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 5
    migrated = TelemetryStore(path)
    assert migrated.get_task(task.task_id).status == "completed"
    client = Service(AppConfig(), migrated)
    for report, arguments in (
        (client.report_feedback, feedback(task.task_id)),
        (client.report_issue, issue(task.task_id)),
    ):
        with pytest.raises(BackendError, match="^unknown_task$"):
            report(arguments)
    assert migrated.attach_feedback(task.task_id, Feedback("caller_evaluation", "accepted")).task_id == task.task_id
    assert migrated.attach_issue(task.task_id, Issue("configuration", "observed_symptom")).task_id == task.task_id
    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 5
        assert connection.execute("SELECT COUNT(*) FROM task_owners").fetchone()[0] == 0


@pytest.mark.parametrize("owner", ["", "a" * 63, "A" * 64, "private owner", 5])
def test_store_rejects_malformed_owner_before_creating_a_task(tmp_path: Path, owner: object) -> None:
    store = TelemetryStore(tmp_path / "journal.sqlite3")
    with pytest.raises(ValueError, match="^Invalid task owner$"):
        store.start_task(backend="synthetic", owner_id=owner)
    assert store.list_tasks() == []


def test_task_and_owner_are_created_in_one_transaction(tmp_path: Path) -> None:
    path = tmp_path / "journal.sqlite3"
    store = TelemetryStore(path)
    with sqlite3.connect(path) as connection:
        connection.execute("""CREATE TRIGGER reject_owner BEFORE INSERT ON task_owners
            BEGIN SELECT RAISE(ABORT, 'fixture insertion failure'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="fixture insertion failure"):
        store.start_task(backend="synthetic", owner_id="a" * 64)
    assert store.list_tasks() == []


def test_ownership_is_omitted_from_public_exports(tmp_path: Path) -> None:
    store = TelemetryStore(tmp_path / "journal.sqlite3")
    owner = "a" * 64
    task = store.start_task(backend="synthetic", owner_id=owner)
    store.finish_task(task.task_id, status="completed")
    exported = tmp_path / "export.jsonl"
    store.export_jsonl(exported)
    assert "owner" not in exported.read_text() and owner not in exported.read_text()
