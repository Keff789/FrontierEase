"""Exercise the shared queue without a model provider or wall-clock workload."""

import asyncio
import sys
import textwrap

import pytest

from frontierease.errors import BackendError
from frontierease.scheduler import SharedScheduler


async def enqueue(scheduler, resources, **kwargs):
    task = asyncio.create_task(scheduler.acquire(resources, **kwargs))
    # The first synchronous part of acquire enters the shared catalogue before yielding.
    await asyncio.sleep(0)
    return task


async def test_conflicting_fifo_and_disjoint_admission(tmp_path):
    left = SharedScheduler(tmp_path / "state")
    right = SharedScheduler(tmp_path / "state")
    try:
        held = await left.acquire({"endpoint:qwen": 1})
        older = await enqueue(right, {"endpoint:qwen": 1, "hardware:shared": 1})
        younger = await enqueue(left, {"hardware:shared": 1})
        assert left.diagnostics() == {"queued": 2, "running": 1, "quarantined": 0}
        separate = await asyncio.wait_for(right.acquire({"endpoint:deepseek": 1}), 1)
        separate.release(cleanup_confirmed=True)
        held.release(cleanup_confirmed=True)
        winner = await asyncio.wait_for(older, 1)
        assert not younger.done()
        winner.release(cleanup_confirmed=True)
        (await asyncio.wait_for(younger, 1)).release(cleanup_confirmed=True)
        assert left.diagnostics() == {"queued": 0, "running": 0, "quarantined": 0}
    finally:
        left.close()
        right.close()


async def test_write_waits_for_nested_read_and_queued_cancellation_releases_priority(tmp_path):
    state = tmp_path / "state"
    parent = tmp_path / "repo"
    child = parent / "module"
    child.mkdir(parents=True)
    first, second = SharedScheduler(state), SharedScheduler(state)
    try:
        read = await first.acquire({}, workspace=parent)
        write = await enqueue(second, {}, workspace=child, write=True)
        later_read = await enqueue(first, {}, workspace=child)
        assert not write.done() and not later_read.done()
        write.cancel()
        with pytest.raises(asyncio.CancelledError):
            await write
        (await asyncio.wait_for(later_read, 1)).release(cleanup_confirmed=True)
        read.release(cleanup_confirmed=True)
    finally:
        first.close()
        second.close()


async def test_queue_deadline_and_capacity_mismatch_preserve_existing_lease(tmp_path):
    state = tmp_path / "state"
    owner, peer = SharedScheduler(state), SharedScheduler(state)
    try:
        held = await owner.acquire({"endpoint": 1})
        with pytest.raises(BackendError, match="queue_timeout"):
            await peer.acquire({"endpoint": 1}, queue_timeout_seconds=0.01)
        with pytest.raises(BackendError, match="scheduler_capacity_mismatch"):
            await peer.acquire({"endpoint": 2})
        with pytest.raises(BackendError, match="scheduler_cleanup_required"):
            held.release()
        assert owner.diagnostics()["running"] == 1
        held.release(cleanup_confirmed=True)
        (await peer.acquire({"endpoint": 1})).release(cleanup_confirmed=True)
    finally:
        owner.close()
        peer.close()


async def test_released_capacity_can_be_raised_and_two_grants_held(tmp_path):
    owner, peer = SharedScheduler(tmp_path / "state"), SharedScheduler(tmp_path / "state")
    try:
        (await owner.acquire({"endpoint": 1})).release(cleanup_confirmed=True)
        first = await peer.acquire({"endpoint": 2})
        second = await asyncio.wait_for(owner.acquire({"endpoint": 2}), 1)
        assert first.ticket_id != second.ticket_id
        first.release(cleanup_confirmed=True)
        second.release(cleanup_confirmed=True)
        assert owner.diagnostics() == {"queued": 0, "running": 0, "quarantined": 0}
    finally:
        owner.close()
        peer.close()


async def test_capacity_mismatch_while_grant_held_is_unaffected(tmp_path):
    owner, peer = SharedScheduler(tmp_path / "state"), SharedScheduler(tmp_path / "state")
    try:
        held = await owner.acquire({"endpoint": 1})
        with pytest.raises(BackendError, match="scheduler_capacity_mismatch"):
            await peer.acquire({"endpoint": 2})
        assert owner.diagnostics() == {"queued": 0, "running": 1, "quarantined": 0}
        held.release(cleanup_confirmed=True)
        (await peer.acquire({"endpoint": 1})).release(cleanup_confirmed=True)
    finally:
        owner.close()
        peer.close()


@pytest.mark.parametrize("temporary_resources", [{"busy": 1}, {"pool": 2}])
async def test_partial_quarantine_preserves_waiting_capacity_and_fifo(tmp_path, temporary_resources):
    owner, peer = SharedScheduler(tmp_path / "state"), SharedScheduler(tmp_path / "state")
    pending = []
    try:
        uncertain = await owner.acquire({"pool": 2})
        uncertain.quarantine()
        held = await owner.acquire(temporary_resources)
        older = await enqueue(peer, {"pool": 2, **temporary_resources})
        younger = await enqueue(owner, {"pool": 2})
        pending.extend((older, younger))
        assert not older.done() and not younger.done()
        held.release(cleanup_confirmed=True)
        winner = await asyncio.wait_for(older, 1)
        assert not younger.done()
        winner.release(cleanup_confirmed=True)
        (await asyncio.wait_for(younger, 1)).release(cleanup_confirmed=True)
        assert owner.diagnostics() == {"queued": 0, "running": 0, "quarantined": 1}
        owner.clear_quarantine(uncertain.ticket_id, cleanup_confirmed=True)
    finally:
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        owner.close()
        peer.close()


async def test_quarantine_that_consumes_all_capacity_still_fails_closed(tmp_path):
    owner, peer = SharedScheduler(tmp_path / "state"), SharedScheduler(tmp_path / "state")
    try:
        for _ in range(2):
            (await owner.acquire({"pool": 2})).quarantine()
        with pytest.raises(BackendError, match="scheduler_quarantined"):
            await peer.acquire({"pool": 2})
        (await peer.acquire({"separate": 1})).release(cleanup_confirmed=True)
        assert owner.diagnostics() == {"queued": 0, "running": 0, "quarantined": 2}
    finally:
        owner.close()
        peer.close()


async def test_quarantined_workspace_still_blocks_with_spare_resource_capacity(tmp_path):
    workspace = tmp_path / "repo"
    child = workspace / "module"
    child.mkdir(parents=True)
    owner, peer = SharedScheduler(tmp_path / "state"), SharedScheduler(tmp_path / "state")
    try:
        (await owner.acquire({"pool": 2}, workspace=workspace, write=True)).quarantine()
        with pytest.raises(BackendError, match="scheduler_quarantined"):
            await peer.acquire({"pool": 2}, workspace=child)
        (await peer.acquire({"pool": 2})).release(cleanup_confirmed=True)
        assert owner.diagnostics() == {"queued": 0, "running": 0, "quarantined": 1}
    finally:
        owner.close()
        peer.close()


async def test_cancellation_when_queue_signal_completes_does_not_hand_out_grant(tmp_path, monkeypatch):
    owner, peer = SharedScheduler(tmp_path / "state"), SharedScheduler(tmp_path / "state")
    signal = asyncio.get_running_loop().create_future()
    queued = None
    try:
        held = await owner.acquire({"pool": 1})
        peer._ensure_loop()
        monkeypatch.setattr(peer._event, "wait", lambda: signal)
        queued = await enqueue(peer, {"pool": 1})
        assert not queued.done()
        held.release(cleanup_confirmed=True)
        # Finish the signal and cancel its caller in the same loop turn. Python
        # 3.11 wait_for can swallow cancellation when its wrapped future is done.
        signal.set_result(True)
        queued.cancel()
        with pytest.raises(asyncio.CancelledError):
            await queued
        assert owner.diagnostics() == {"queued": 0, "running": 0, "quarantined": 0}
        (await peer.acquire({"pool": 1})).release(cleanup_confirmed=True)
    finally:
        if queued is not None:
            queued.cancel()
            await asyncio.gather(queued, return_exceptions=True)
        owner.close()
        peer.close()


@pytest.mark.parametrize("pidfd_available", [True, False])
async def test_crashed_process_quarantines_only_its_grant(tmp_path, monkeypatch, pidfd_available):
    state = tmp_path / "state"
    child_code = textwrap.dedent("""
        import asyncio, sys
        from pathlib import Path
        from frontierease.scheduler import SharedScheduler
        async def hold():
            scheduler = SharedScheduler(Path(sys.argv[1]))
            grant = await scheduler.acquire({'qwen': 1})
            print(grant.ticket_id, flush=True)
            await asyncio.Event().wait()
        asyncio.run(hold())
    """)
    worker = await asyncio.create_subprocess_exec(
        sys.executable, "-c", child_code, str(state), stdout=asyncio.subprocess.PIPE
    )
    if not pidfd_available:

        def deny_pidfd(_pid, _flags):
            raise PermissionError("synthetic pidfd restriction")

        monkeypatch.setattr("frontierease.scheduler.os.pidfd_open", deny_pidfd, raising=False)
    scheduler = SharedScheduler(state)
    try:
        ticket = (await asyncio.wait_for(worker.stdout.readline(), 4)).decode().strip()
        assert len(ticket) == 32
        request = await enqueue(scheduler, {"qwen": 1}, queue_timeout_seconds=4)
        assert not request.done()
        worker.kill()
        await worker.wait()
        with pytest.raises(BackendError, match="scheduler_quarantined"):
            await asyncio.wait_for(request, 3)
        assert scheduler.quarantine_ids() == (ticket,)
        (await scheduler.acquire({"deepseek": 1})).release(cleanup_confirmed=True)
        with pytest.raises(BackendError, match="scheduler_cleanup_required"):
            scheduler.clear_quarantine(ticket)
        scheduler.clear_quarantine(ticket, cleanup_confirmed=True)
        (await scheduler.acquire({"qwen": 1})).release(cleanup_confirmed=True)
    finally:
        if worker.returncode is None:
            worker.kill()
            await worker.wait()
        scheduler.close()
