"""Deterministic background work, caller deadlines and MCP lifecycle contracts."""

import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from mcp import types
from mcp.shared.memory import create_connected_server_and_client_session
from rutherford.domain.enums import JobStatus
from rutherford.services.jobs import JobStore

from infersplice import mcp_server
from infersplice.config import AppConfig
from infersplice.errors import BackendError
from infersplice.jobs import JobManager

ARGS = {"agent": "fixture", "workspace": "/synthetic", "prompt": "synthetic private input"}


async def test_submission_uses_rutherford_store_and_compact_result_is_bounded():
    response = {
        "ok": True,
        "result": "Finished the requested task. " + "x" * 600 + " PRIVATE_VERBOSE_OUTPUT",
        "task_id": "a" * 32,
        "metrics": {"input_tokens": 9, "output_tokens": None},
    }
    execute = AsyncMock(return_value=response)
    store = JobStore()
    jobs = JobManager(execute, store=store)
    submitted = await jobs.submit(ARGS)
    assert submitted["status"] == "pending"
    assert (await store.get(submitted["job_id"])).tool == "delegate"
    result = await jobs.wait(submitted["job_id"])
    execute.assert_awaited_once_with("delegate", ARGS)
    assert result["status"] == "succeeded" and not result["wait_timed_out"]
    assert len(result["summary"]) <= 480
    assert "PRIVATE_VERBOSE_OUTPUT" not in json.dumps(result)
    assert result["metrics"]["input_tokens"] == 9 and "output_tokens" not in result["metrics"]
    assert result["metrics"]["queue_ms"] >= 0
    assert result["changed_files"] is None and result["artifacts"] == []
    assert result["verification"] == "not_performed"
    assert result["task_id"] == "a" * 32

    assert (await jobs.result(submitted["job_id"], verbose=True))["response"] == response


async def test_wait_timeouts_and_cancelled_callers_leave_one_worker_healthy():
    started, release = asyncio.Event(), asyncio.Event()

    async def execute(*_args):
        started.set()
        await release.wait()
        return {"ok": True, "result": "completed once"}

    jobs = JobManager(execute)
    job_id = (await jobs.submit(ARGS))["job_id"]
    await started.wait()
    record = await jobs.store.get(job_id)
    for _ in range(3):
        result = await jobs.wait(job_id, timeout_seconds=0.005)
        assert result["wait_timed_out"] and result["status"] == "running"
        assert not record.task.done()
    waiter = asyncio.create_task(jobs.wait(job_id))
    await asyncio.sleep(0)
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    assert not record.task.done() and record.status is JobStatus.RUNNING
    release.set()
    assert (await jobs.wait(job_id))["status"] == "succeeded"


async def test_wait_many_blocks_for_all_and_uses_one_shared_caller_deadline():
    releases = {prompt: asyncio.Event() for prompt in ("one", "two")}

    async def execute(_operation, arguments):
        await releases[arguments["prompt"]].wait()
        return {"ok": True, "result": arguments["prompt"]}

    jobs = JobManager(execute)
    ids = [(await jobs.submit({**ARGS, "prompt": prompt}))["job_id"] for prompt in releases]
    releases["one"].set()
    timed_out = await jobs.wait_many(ids, timeout_seconds=0.01)
    assert timed_out["wait_timed_out"]
    assert [job["status"] for job in timed_out["jobs"]] == ["succeeded", "running"]
    assert not (await jobs.store.get(ids[1])).task.done()
    waiter = asyncio.create_task(jobs.wait_many(ids))
    await asyncio.sleep(0)
    assert not waiter.done()
    releases["two"].set()
    result = await waiter
    assert not result["wait_timed_out"]
    assert [job["summary"] for job in result["jobs"]] == ["one", "two"]


async def test_cancellation_waits_for_cleanup_and_repeated_cancel_does_not_interrupt_it():
    started, cleaning, release_cleanup = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def execute(*_args):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await release_cleanup.wait()

    jobs = JobManager(execute)
    job_id = (await jobs.submit(ARGS))["job_id"]
    await started.wait()
    assert (await jobs.cancel(job_id))["status"] == "cancelled"
    await cleaning.wait()
    assert (await jobs.cancel(job_id))["status"] == "cancelled"
    pending = await jobs.wait(job_id, timeout_seconds=0)
    assert pending["wait_timed_out"] and pending["status"] == "cancelled"
    release_cleanup.set()
    finished = await jobs.wait(job_id)
    assert finished["status"] == "cancelled" and not finished["wait_timed_out"]


async def test_cancel_before_worker_starts_never_runs_the_operation():
    execute = AsyncMock()
    jobs = JobManager(execute)
    job_id = (await jobs.submit(ARGS))["job_id"]
    await jobs.cancel(job_id)
    result = await jobs.wait(job_id)
    assert result["status"] == "cancelled"
    execute.assert_not_awaited()


async def test_completed_job_cancellation_is_a_noop():
    jobs = JobManager(AsyncMock(return_value={"ok": True, "result": "completed"}))
    job_id = (await jobs.submit(ARGS))["job_id"]
    await jobs.wait(job_id)
    assert (await jobs.cancel(job_id))["status"] == "succeeded"


async def test_request_id_deduplicates_concurrent_retries_and_rejects_changed_payload():
    release = asyncio.Event()

    async def execute(*_args):
        await release.wait()
        return {"ok": True, "result": "completed"}

    worker = AsyncMock(side_effect=execute)
    jobs = JobManager(worker)
    submissions = await asyncio.gather(*(jobs.submit(ARGS, request_id="same-request") for _ in range(8)))
    ids = {submission["job_id"] for submission in submissions}
    assert len(ids) == 1
    assert sum(submission["deduplicated"] for submission in submissions) == 7
    with pytest.raises(BackendError, match="duplicate_request_conflict"):
        await jobs.submit({**ARGS, "write": True}, request_id="same-request")
    release.set()
    await jobs.wait(ids.pop())
    worker.assert_awaited_once()
    repeated = await jobs.submit(ARGS, request_id="same-request")
    assert repeated["deduplicated"] and repeated["status"] == "succeeded"


async def test_store_capacity_and_retention_also_bound_idempotency_metadata():
    now = [100.0]
    release = asyncio.Event()

    async def execute(*_args):
        await release.wait()
        return {"ok": True, "result": "completed"}

    store = JobStore(max_jobs=1, job_ttl_s=1, clock=lambda: now[0])
    jobs = JobManager(execute, store=store)
    first = (await jobs.submit(ARGS, request_id="first"))["job_id"]
    with pytest.raises(BackendError, match="too_many_jobs"):
        await jobs.submit(ARGS, request_id="second")
    release.set()
    await jobs.wait(first)
    now[0] += 2
    with pytest.raises(BackendError, match="job_not_found"):
        await jobs.result(first)
    replacement = await jobs.submit(ARGS, request_id="first")
    assert replacement["job_id"] != first and not replacement["deduplicated"]
    assert len(jobs._requests) == 1
    await jobs.wait(replacement["job_id"])


async def test_queue_admits_in_submission_order_and_keeps_caller_wait_separate():
    order = []
    releases = {prompt: asyncio.Event() for prompt in ("one", "two", "three")}
    started = {prompt: asyncio.Event() for prompt in releases}

    async def execute(_operation, arguments):
        prompt = arguments["prompt"]
        order.append(prompt)
        started[prompt].set()
        await releases[prompt].wait()
        return {"ok": True, "result": prompt}

    jobs = JobManager(execute, max_parallel=1)
    ids = [(await jobs.submit({**ARGS, "prompt": prompt}))["job_id"] for prompt in releases]
    await started["one"].wait()
    assert (await jobs.wait(ids[1], timeout_seconds=0))["wait_timed_out"]
    assert order == ["one"]
    releases["one"].set()
    await started["two"].wait()
    assert order == ["one", "two"]
    releases["two"].set()
    await started["three"].wait()
    releases["three"].set()
    results = await jobs.wait_many(ids)
    assert [job["summary"] for job in results["jobs"]] == ["one", "two", "three"]
    assert all(job["metrics"]["queue_ms"] >= 0 for job in results["jobs"])


async def test_queue_timeout_never_executes_or_retries_the_waiting_operation():
    started, release = asyncio.Event(), asyncio.Event()

    async def execute(*_args):
        started.set()
        await release.wait()
        return {"ok": True, "result": "completed"}

    worker = AsyncMock(side_effect=execute)
    jobs = JobManager(worker, max_parallel=1, queue_timeout_seconds=0.01)
    first = (await jobs.submit(ARGS))["job_id"]
    await started.wait()
    queued = (await jobs.submit(ARGS))["job_id"]
    failed = await jobs.wait(queued)
    assert failed["status"] == "failed" and failed["error"] == {"code": "queue_timeout"}
    assert failed["metrics"]["queue_ms"] >= 0
    assert not (await jobs.store.get(first)).task.done()
    release.set()
    await jobs.wait(first)
    worker.assert_awaited_once()


async def test_cancelling_a_queued_job_releases_its_waiter_without_taking_a_slot():
    started, release = asyncio.Event(), asyncio.Event()

    async def execute(*_args):
        started.set()
        await release.wait()
        return {"ok": True, "result": "completed"}

    worker = AsyncMock(side_effect=execute)
    jobs = JobManager(worker, max_parallel=1)
    first = (await jobs.submit(ARGS))["job_id"]
    await started.wait()
    queued = (await jobs.submit(ARGS))["job_id"]
    await jobs.cancel(queued)
    assert (await jobs.wait(queued))["status"] == "cancelled"
    release.set()
    await jobs.wait(first)
    third = (await jobs.submit(ARGS))["job_id"]
    assert (await jobs.wait(third))["status"] == "succeeded"
    assert worker.await_count == 2


@pytest.mark.parametrize("raised", [BackendError("connect_timeout"), RuntimeError("PRIVATE_EXCEPTION")])
async def test_job_failure_keeps_actionable_codes_without_private_exception_text(raised):
    jobs = JobManager(AsyncMock(side_effect=raised))
    job_id = (await jobs.submit(ARGS))["job_id"]
    result = await jobs.wait(job_id)
    assert result["status"] == "failed" and result["ok"] is False
    assert result["error"]["code"] == ("connect_timeout" if isinstance(raised, BackendError) else "internal_error")
    assert "PRIVATE_EXCEPTION" not in json.dumps(await jobs.result(job_id, verbose=True))
    assert (await jobs.store.get(job_id)).status is JobStatus.FAILED


async def test_failed_service_envelope_preserves_task_metrics_and_product_error():
    failure = {"ok": False, "task_id": "b" * 32, "error": {"code": "task_timeout"}, "metrics": {"input_tokens": 5}}
    jobs = JobManager(AsyncMock(return_value=failure))
    result = await jobs.wait((await jobs.submit(ARGS))["job_id"])
    assert result["status"] == "failed" and result["error"] == failure["error"]
    assert result["metrics"]["input_tokens"] == 5 and result["task_id"] == failure["task_id"]


@pytest.mark.parametrize("timeout", [-1, float("nan"), float("inf"), 86401, True])
async def test_invalid_wait_deadlines_are_rejected_without_cancelling_work(timeout):
    jobs = JobManager(AsyncMock(return_value={"ok": True, "result": "completed"}))
    job_id = (await jobs.submit(ARGS))["job_id"]
    with pytest.raises(BackendError, match="invalid_arguments"):
        await jobs.wait(job_id, timeout_seconds=timeout)
    assert (await jobs.wait(job_id))["status"] == "succeeded"


@pytest.mark.parametrize("job_ids", [[], ["unknown"], ["same", "same"]])
async def test_invalid_or_unknown_jobs_fail_without_waiting(job_ids):
    jobs = JobManager(AsyncMock())
    with pytest.raises(BackendError, match="job_not_found" if job_ids == ["unknown"] else "invalid_arguments"):
        await jobs.wait_many(job_ids)


async def test_shutdown_cancels_running_jobs_drains_cleanup_and_rejects_submissions():
    started, cleaned = asyncio.Event(), asyncio.Event()

    async def execute(*_args):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0)
            cleaned.set()

    jobs = JobManager(execute)
    job_id = (await jobs.submit(ARGS))["job_id"]
    await started.wait()
    await jobs.close()
    assert cleaned.is_set() and (await jobs.store.get(job_id)).task.done()
    with pytest.raises(BackendError, match="server_stopping"):
        await jobs.submit(ARGS)


async def test_shutdown_cleanup_deadline_never_sends_a_second_cancel():
    started, cleaning, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def execute(*_args):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await release.wait()

    jobs = JobManager(execute, cleanup_timeout_seconds=0.005)
    job_id = (await jobs.submit(ARGS))["job_id"]
    await started.wait()
    await jobs.close()
    assert cleaning.is_set() and not (await jobs.store.get(job_id)).task.done()
    release.set()
    assert not (await jobs.wait(job_id))["wait_timed_out"]


def _service(execute):
    return SimpleNamespace(
        config=AppConfig(),
        execute=execute,
        list_models=lambda: {"models": []},
        list_agents=lambda: {"agents": []},
        list_providers=lambda: {"providers": []},
        health_check=lambda: {"ok": True},
    )


async def test_actual_mcp_client_blocks_once_while_other_work_can_continue():
    release, started = asyncio.Event(), asyncio.Event()

    async def execute(*_args):
        started.set()
        await release.wait()
        return {"ok": True, "result": "synthetic worker result", "metrics": {"output_tokens": 3}}

    service = _service(execute)
    jobs = JobManager(execute)
    server = mcp_server.make_server(service, jobs=jobs)
    try:
        async with create_connected_server_and_client_session(server) as client:
            ack = json.loads(
                (await client.call_tool("delegate_async", {**ARGS, "request_id": "mcp-request"})).content[0].text
            )
            await started.wait()
            waiter = asyncio.create_task(client.call_tool("wait_job", {"job_id": ack["job_id"]}))
            await asyncio.sleep(0)
            assert not waiter.done()
            assert not (await client.call_tool("health_check", {})).isError
            release.set()
            result = json.loads((await waiter).content[0].text)
            assert result["status"] == "succeeded" and result["metrics"]["output_tokens"] == 3
            assert result["summary"] == "synthetic worker result"
    finally:
        await jobs.close()


async def test_blocking_mcp_delegation_returns_compact_job_and_recovers_wait_timeout_by_request_id():
    release = asyncio.Event()

    async def execute(*_args):
        await release.wait()
        return {"ok": True, "result": "compact completed result"}

    worker = AsyncMock(side_effect=execute)
    jobs = JobManager(worker)
    server = mcp_server.make_server(_service(worker), jobs=jobs)
    try:
        async with create_connected_server_and_client_session(server) as client:
            arguments = {**ARGS, "request_id": "blocking-request", "wait_timeout_seconds": 0.005}
            timeout = json.loads((await client.call_tool("delegate_blocking", arguments)).content[0].text)
            assert timeout["wait_timed_out"] and timeout["status"] == "running"
            assert "response" not in timeout
            release.set()
            completed = json.loads((await client.call_tool("delegate_blocking", arguments)).content[0].text)
            assert completed["job_id"] == timeout["job_id"] and completed["status"] == "succeeded"
            assert completed["summary"] == "compact completed result" and "response" not in completed
            worker.assert_awaited_once()
    finally:
        await jobs.close()


@pytest.mark.parametrize(
    "name,arguments",
    [
        ("delegate_async", {**ARGS, "command": "PRIVATE_COMMAND"}),
        ("wait_job", {"job_id": "PRIVATE_ID"}),
        ("wait_job", {"job_id": "a" * 12, "timeout_seconds": True}),
        ("wait_jobs", {"job_ids": ["a" * 12, "a" * 12]}),
        ("job_result", {"job_id": "a" * 12, "verbose": "PRIVATE"}),
        ("cancel_job", {"job_id": "a" * 12, "force": True}),
    ],
)
async def test_job_mcp_schemas_reject_process_controls_and_private_invalid_values(name, arguments):
    worker = AsyncMock()
    server = mcp_server.make_server(_service(worker))
    request = types.CallToolRequest(
        method="tools/call", params=types.CallToolRequestParams(name=name, arguments=arguments)
    )
    result = (await server.request_handlers[types.CallToolRequest](request)).root
    assert result.isError
    assert json.loads(result.content[0].text) == {"ok": False, "error": {"code": "invalid_arguments"}}
    assert "PRIVATE" not in result.content[0].text
    worker.assert_not_awaited()


async def test_stdio_disconnect_cleans_background_work_even_during_repeated_server_cancellation(monkeypatch):
    started, cleaning, release_cleanup = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def execute(*_args):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await release_cleanup.wait()

    jobs = JobManager(execute)
    monkeypatch.setattr(mcp_server.JobManager, "for_service", lambda _service: jobs)

    @asynccontextmanager
    async def transport():
        yield object(), object()

    async def run(*_args):
        await jobs.submit(ARGS)
        await started.wait()
        await asyncio.Event().wait()

    server = SimpleNamespace(run=run, create_initialization_options=lambda: {})
    monkeypatch.setattr(mcp_server, "stdio_server", transport)
    monkeypatch.setattr(mcp_server, "make_server", lambda *args, **kwargs: server)
    service = _service(execute)
    service_closed = asyncio.Event()
    service.close = service_closed.set
    task = asyncio.create_task(mcp_server.serve(service))
    await started.wait()
    task.cancel()
    await cleaning.wait()
    task.cancel()
    await asyncio.sleep(0)
    assert not task.done() and not service_closed.is_set()
    release_cleanup.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert (await jobs.store.list())[0].task.done()
    assert service_closed.is_set()


async def test_job_store_does_not_evict_a_cancelled_job_while_it_cleans_up():
    started, cleaning, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def execute(*_args):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await release.wait()

    jobs = JobManager(execute, store=JobStore(max_jobs=1))
    first = (await jobs.submit(ARGS))["job_id"]
    await started.wait()
    await jobs.cancel(first)
    await cleaning.wait()
    try:
        with pytest.raises(BackendError, match="too_many_jobs"):
            await jobs.submit(ARGS)
    finally:
        release.set()
    assert (await jobs.wait(first))["status"] == "cancelled"
    second = (await jobs.submit(ARGS))["job_id"]
    assert second != first
    await jobs.close()


async def test_read_only_answer_is_returned_whole_and_bounded():
    answer = "Q1 core/config.py:27 DEFAULT_LISTEN\n" + "fact line\n" * 550
    response = {"ok": True, "read_only": True, "result": answer, "task_id": "b" * 32, "metrics": {}}
    jobs = JobManager(AsyncMock(return_value=response), store=JobStore())
    result = await jobs.wait((await jobs.submit(ARGS))["job_id"])
    assert result["summary"] == answer.strip()
    # A longer one ends with a whole line and says that something is missing, and where to find it.
    line = "a.py:70 wrong answer"  # the limit falls inside one of them
    for long in ("y" * 9000, f"{line}\n" * 900):
        jobs = JobManager(AsyncMock(return_value={**response, "result": long}), store=JobStore())
        job = (await jobs.submit(ARGS))["job_id"]
        kept, note = (await jobs.wait(job))["summary"].rsplit("\n", 1)
        assert long.startswith(kept) and set(kept.splitlines()) in ({line}, {kept})
        missing = len(long.strip()) - len(kept)
        assert note == f"[cut: {missing} more characters, job_result with verbose: true returns them]"
        assert (await jobs.result(job, verbose=True))["response"]["result"] == long


async def test_a_long_wait_shows_signs_of_life_until_the_answer(monkeypatch):
    release = asyncio.Event()

    async def execute(*_args):
        await release.wait()
        return {"ok": True, "result": "done"}

    assert mcp_server.PROGRESS_SECONDS < 60  # the shortest limit clients have
    monkeypatch.setattr(mcp_server, "PROGRESS_SECONDS", 0.01)
    jobs = JobManager(execute)
    server = mcp_server.make_server(_service(execute), jobs=jobs)
    signs = []

    async def progress(passed, total, message):
        signs.append((passed, total, message))
        if len(signs) == 3:
            release.set()

    try:
        async with create_connected_server_and_client_session(server) as client:
            async with asyncio.timeout(5):
                answer = await client.call_tool("delegate_blocking", ARGS, progress_callback=progress)
            assert json.loads(answer.content[0].text)["status"] == "succeeded"
            assert len(signs) >= 3 and [item[0] for item in signs] == sorted({item[0] for item in signs})
            assert signs[0][1:] == (None, "still working (0 min)")
            count = len(signs)
            await asyncio.sleep(0.05)
            assert len(signs) == count
    finally:
        await jobs.close()


async def test_signs_of_life_only_for_clients_that_ask_and_without_harm_if_they_cannot_be_sent(monkeypatch):
    sent = []

    async def refuse(_session, token, *_args, **_kwargs):
        sent.append(token)
        raise ConnectionError

    async def execute(*_args):
        await asyncio.sleep(0.05)
        return {"ok": True, "result": "done"}

    async def ignore(*_args):
        pass

    monkeypatch.setattr(mcp_server, "PROGRESS_SECONDS", 0.01)
    monkeypatch.setattr("mcp.server.session.ServerSession.send_progress_notification", refuse)
    jobs = JobManager(execute)
    server = mcp_server.make_server(_service(execute), jobs=jobs)
    try:
        async with create_connected_server_and_client_session(server) as client:
            assert not (await client.call_tool("delegate_blocking", ARGS)).isError and sent == []
            assert not (await client.call_tool("delegate_blocking", ARGS, progress_callback=ignore)).isError
            assert len(sent) == 1
    finally:
        await jobs.close()


async def test_the_operator_limits_how_long_one_call_waits():
    release = asyncio.Event()

    async def execute(*_args):
        await release.wait()
        return {"ok": True, "result": "done"}

    service = _service(execute)
    service.config = AppConfig(job_wait_timeout_seconds=30, job_wait_limit_seconds=0.02)
    jobs = JobManager.for_service(service)
    server = mcp_server.make_server(service, jobs=jobs)
    try:
        async with create_connected_server_and_client_session(server) as client:
            job_id = json.loads((await client.call_tool("delegate_async", ARGS)).content[0].text)["job_id"]
            for wait in ({}, {"timeout_seconds": 3600}):
                async with asyncio.timeout(5):
                    answer = await client.call_tool("wait_jobs", {"job_ids": [job_id], **wait})
                assert json.loads(answer.content[0].text)["wait_timed_out"] and not answer.isError
            tools = {tool.name: tool.inputSchema["properties"] for tool in (await client.list_tools()).tools}
        assert tools["wait_job"]["timeout_seconds"]["default"] == 0.02
        assert tools["wait_jobs"]["timeout_seconds"] == tools["delegate_blocking"]["wait_timeout_seconds"]
    finally:
        await jobs.close()

