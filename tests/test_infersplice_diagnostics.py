import asyncio
import json

import pytest

from infersplice.diagnostics import TimeoutObservation, capture_timeouts, record_timeout
from infersplice.telemetry import TelemetryStore, main


@pytest.mark.asyncio
async def test_progress_events_survive_recovery_with_task_isolation(tmp_path, capsys):
    store = TelemetryStore(tmp_path / "store")
    historical = store.start_task(backend="example")
    store.finish_task(historical.task_id, status="timed_out", error_class="timeout")

    async def finish(recovered):
        task = store.start_task(backend="example")
        with capture_timeouts() as trace:
            if recovered:
                for _ in range(2):
                    await asyncio.sleep(0)
                    record_timeout("opencode_relay", "read", 30.0)
            else:
                await asyncio.sleep(0)
            store.finish_task(task.task_id, status="completed", diagnostics=trace)
        return task.task_id

    recovered, quiet = await asyncio.gather(finish(True), finish(False))
    report = store.timeout_report()
    assert report["tasks"] == 3
    assert report["instrumented_tasks"] == 2
    assert report["tasks_without_diagnostics"] == 1
    assert report["tasks_with_timeout_events"] == 1
    assert report["statuses"] == {"completed": 2, "timed_out": 1}
    assert report["signatures"] == [{"source": "opencode_relay", "phase": "read", "limit_seconds": 30, "events": 2}]
    assert store.timeout_report(task_id=historical.task_id)["observed_timeouts"] is None
    assert store.timeout_report(task_id=quiet)["observed_timeouts"] == []
    assert main(["diagnostics", "--database", str(store.path), "--task-id", recovered]) == 0
    events = json.loads(capsys.readouterr().out)["observed_timeouts"]
    assert 0 <= events[0]["elapsed_ms"] <= events[1]["elapsed_ms"]


def test_bounded_timeout_capture_and_validation(tmp_path):
    store = TelemetryStore(tmp_path / "store")
    task = store.start_task(backend="example")
    record_timeout("api", "read", 30)
    with capture_timeouts() as trace:
        for _ in range(132):
            record_timeout("api", "inactivity", 3)
        store.finish_task(task.task_id, status="cancelled", diagnostics=trace)
    report = store.timeout_report()
    assert report["omitted_events"] == 4
    assert report["signatures"][0]["events"] == 128
    for args in [
        ("raw payload", "read", 1, 0),
        ("task", "private", 1, 0),
        ("api", "read", float("nan"), 0),
        ("api", "read", 3, float("inf")),
    ]:
        with pytest.raises(ValueError):
            TimeoutObservation(*args)
    with pytest.raises(ValueError):
        store.timeout_report(task_id="private identifier")
    with pytest.raises(KeyError):
        store.timeout_report(task_id="f" * 32)


def test_first_token_phase_is_accepted_in_timeout_observation():
    observation = TimeoutObservation("opencode_relay", "first_token", 600, 12.5)
    assert observation.phase == "first_token"
