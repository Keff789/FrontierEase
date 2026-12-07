"""Automatic bridge from local TelemetryStore records to EvaluationStore.

Derives workflow, timing, disposition and intervention records from finished FrontierEase tasks and from structured
caller feedback. Feedback rows are final per (task, dimension), so derived records use task-stable keys and a later
report supersedes an earlier one instead of adding to it. No LLM call, no network access; unknown stays unknown.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone

from frontierease.feedback import FeedbackRecord
from frontierease.telemetry import TaskRecord, TelemetryStore
from frontierease.usage.evalstore import EvaluationStore, derive_first_pass
from frontierease.usage.evaluation import (
    Disposition,
    Intervention,
    InterventionKind,
    QualityObservation,
    ResultDisposition,
    TimeSpan,
    WorkerConfigKey,
    WorkflowRecord,
)

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_MILLIS_PER_SECOND = 1000.0

_CALLER_EVAL_TO_DISPOSITION: dict[str, Disposition] = {
    "accepted": "accepted",
    "partially_accepted": "partially_accepted",
    "rejected": "rejected",
    "not_evaluated": "not_evaluated",
}

_CORRECTIVE_KIND: dict[str, InterventionKind] = {
    "original_worker": "worker_self_correction",
    "other_worker": "other_worker_correction",
    "primary_agent": "primary_correction",
    "human": "human_intervention",
}
_LEVEL = {
    "complete": 1.0, "partial": 0.5, "incomplete": 0.0,
    "accepted": 1.0, "partially_accepted": 0.5, "rejected": 0.0,
}
_TESTS = {"passed": 1.0, "failed": 0.0}


def _caller_quality(task_id: str, workflow_id: str, by_dimension: dict[str, FeedbackRecord]) -> list[QualityObservation]:
    """Caller-reported quality: initial completeness, independent tests and final delivered quality (subjective)."""
    out: list[QualityObservation] = []
    spec = (
        ("requirement_completeness", "worker_result", "requirement_completeness", _LEVEL, "subjective"),
        ("independent_tests", "final_result", "acceptance_tests", _TESTS, "measured"),
        ("final_quality", "final_result", "final_disposition", _LEVEL, "subjective"),
    )
    for feedback_dimension, subject, dimension, scale, basis in spec:
        fb = by_dimension.get(feedback_dimension)
        if fb is None or str(fb.value) not in scale:
            continue
        out.append(QualityObservation(
            subject=subject,  # type: ignore[arg-type]
            dimension=dimension, workflow_id=workflow_id, task_id=task_id, value=scale[str(fb.value)],
            basis=basis,  # type: ignore[arg-type]
            evidence_source="primary_review", evaluator="caller", scope="report_feedback",
            recorded_at=fb.recorded_at,
        ))
    return out


def _iso_to_epoch_ms(timestamp: str) -> float:
    """Parse an ISO-8601 timestamp string into epoch milliseconds."""
    text = timestamp.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return (dt - _EPOCH).total_seconds() * _MILLIS_PER_SECOND


def _build_spans(task: TaskRecord, workflow_id: str) -> list[TimeSpan]:
    """Derive server-side TimeSpan records from a finished TaskRecord."""
    if task.ended_at is None:
        raise ValueError("Finished task is missing ended_at")
    started_ms = _iso_to_epoch_ms(task.started_at)
    ended_ms = _iso_to_epoch_ms(task.ended_at)
    worker = task.model or task.backend
    candidates: list[TimeSpan] = []

    # The task record starts at admission; a measured queue wait (workspace or resource lease) is not execution,
    # so execution starts after it. Otherwise serialized jobs would look parallel.
    exec_start = started_ms + float(task.metrics.queue_ms or 0.0)
    if ended_ms > exec_start:
        candidates.append(
            TimeSpan(
                kind="worker_execution",
                start_ms=exec_start,
                end_ms=ended_ms,
                side="server",
                workflow_id=workflow_id,
                task_id=task.task_id,
                worker=worker,
                basis="measured",
            )
        )

    metrics = task.metrics
    queue_offset = 0.0
    if metrics.queue_ms is not None:
        queue_end = started_ms + float(metrics.queue_ms)
        if queue_end > started_ms:
            candidates.append(
                TimeSpan(
                    kind="queue",
                    start_ms=started_ms,
                    end_ms=queue_end,
                    side="server",
                    workflow_id=workflow_id,
                    task_id=task.task_id,
                    worker=worker,
                    basis="measured",
                )
            )
            queue_offset = float(metrics.queue_ms)

    if metrics.cli_start_ms is not None:
        startup_start = started_ms + queue_offset
        startup_end = startup_start + float(metrics.cli_start_ms)
        if startup_end > startup_start:
            candidates.append(
                TimeSpan(
                    kind="worker_startup",
                    start_ms=startup_start,
                    end_ms=startup_end,
                    side="server",
                    workflow_id=workflow_id,
                    task_id=task.task_id,
                    worker=worker,
                    basis="estimated",
                )
            )

    if metrics.inference_ms is not None:
        inf_start = ended_ms - float(metrics.inference_ms)
        if ended_ms > inf_start and inf_start >= 0.0:
            candidates.append(
                TimeSpan(
                    kind="inference",
                    start_ms=inf_start,
                    end_ms=ended_ms,
                    side="server",
                    workflow_id=workflow_id,
                    task_id=task.task_id,
                    worker=worker,
                    basis="estimated",
                )
            )

    return candidates


def _retry_interventions(
    count: int,
    *,
    task_id: str,
    workflow_id: str,
    stamp: str,
) -> list[Intervention]:
    """Build distinct, idempotent worker_retry Intervention records for a task."""
    return [
        Intervention(
            kind="worker_retry",
            task_id=task_id,
            workflow_id=workflow_id,
            actor=None,
            attribution="unattributed",
            recorded_at=f"{stamp}#retry-{idx}",
        )
        for idx in range(count)
    ]


def _rework_interventions(
    count: int,
    *,
    task_id: str,
    workflow_id: str,
    stamp: str,
    kind: InterventionKind = "primary_correction",
) -> list[Intervention]:
    """Build distinct, idempotent correction Intervention records for a task."""
    return [
        Intervention(
            kind=kind,
            task_id=task_id,
            workflow_id=workflow_id,
            actor=None,
            attribution="primary_correction" if kind == "primary_correction" else "unattributed",
            recorded_at=f"{stamp}#rework-{idx}",
        )
        for idx in range(count)
    ]


def _workflow_record(
    task: TaskRecord,
    workflow_id: str,
    *,
    caller: str | None,
    project_id: str | None,
) -> WorkflowRecord:
    """Build a WorkflowRecord from a representative task."""
    return WorkflowRecord(
        workflow_id=workflow_id,
        caller=caller,
        project_id=project_id,
        worker_config=WorkerConfigKey(
            model=task.model,
            model_version=task.model_version,
            runtime=task.backend,
            runtime_version=task.agent_version,
        ),
        arm=None,  # everyday (production) observation; benchmark arms are recorded by the bench runner
        recorded_at=task.ended_at,
    )


def _sync_single_task(
    task: TaskRecord,
    workflow_id: str,
    task_feedback: list[FeedbackRecord],
    store: EvaluationStore,
    counts: dict[str, int],
) -> None:
    """Sync one finished TaskRecord and its associated feedback into EvaluationStore."""
    spans = _build_spans(task, workflow_id)
    if spans:
        inserted_spans, _ = store.add_spans(spans)
        counts["spans"] += inserted_spans

    interventions: list[Intervention] = []
    if task.metrics.retries is not None and task.metrics.retries > 0:
        stamp = task.ended_at or task.started_at
        interventions.extend(
            _retry_interventions(
                task.metrics.retries,
                task_id=task.task_id,
                workflow_id=workflow_id,
                stamp=stamp,
            )
        )

    if task.metrics.repair_attempts is not None and task.metrics.repair_attempts > 0:
        stamp = task.ended_at or task.started_at
        for idx in range(task.metrics.repair_attempts):
            interventions.append(
                Intervention(
                    kind="worker_self_correction",
                    task_id=task.task_id,
                    workflow_id=workflow_id,
                    actor=task.model or task.backend,
                    attribution="worker_defect",
                    recorded_at=f"{stamp}#verify-repair-{idx}",
                )
            )

    existing_dispositions = store.dispositions(task_id=task.task_id)
    if not existing_dispositions:
        current_disp = ResultDisposition(
            task_id=task.task_id,
            disposition="not_evaluated",
            technical_success=(task.status == "completed"),
            artifact_correct=None,
            first_pass=None,
            workflow_id=workflow_id,
            recorded_at=task.ended_at,
        )
        inserted_disp, _ = store.add_disposition(current_disp)
        counts["dispositions"] += inserted_disp
    else:
        current_disp = existing_dispositions[0]

    by_dimension: dict[str, FeedbackRecord] = {str(fb.dimension): fb for fb in task_feedback}
    stable = f"feedback:{task.task_id}"  # task-stable: a superseding report never duplicates corrections
    actor = by_dimension.get("corrective_actor")
    corrective_kind = _CORRECTIVE_KIND.get(str(actor.value)) if actor is not None else None
    disposition: Disposition = current_disp.disposition
    artifact_correct: bool | None = current_disp.artifact_correct
    latest_fb_at: str | None = current_disp.recorded_at

    if task.metrics.verification_status == "passed":
        artifact_correct = True
    elif task.metrics.verification_status in ("failed", "timed_out"):
        artifact_correct = False

    for fb in task_feedback:
        if fb.dimension == "caller_evaluation":
            mapped = _CALLER_EVAL_TO_DISPOSITION.get(str(fb.value))
            if mapped is not None:
                disposition = mapped
                latest_fb_at = fb.recorded_at
        elif fb.dimension == "independent_tests" and "verifier_verdict" not in by_dimension:
            # Caller-run independent tests are verification evidence unless an operator verdict exists.
            if fb.value in ("passed", "failed"):
                artifact_correct = fb.value == "passed"
                latest_fb_at = fb.recorded_at
        elif fb.dimension == "verifier_verdict":
            if fb.value == "passed":
                artifact_correct = True
                latest_fb_at = fb.recorded_at
            elif fb.value == "failed":
                artifact_correct = False
                latest_fb_at = fb.recorded_at
        elif fb.dimension == "rework":
            if isinstance(fb.value, int) and not isinstance(fb.value, bool) and fb.value > 0:
                interventions.extend(
                    _rework_interventions(
                        fb.value,
                        task_id=task.task_id,
                        workflow_id=workflow_id,
                        stamp=stable,
                        kind=corrective_kind or "primary_correction",
                    )
                )
                latest_fb_at = fb.recorded_at
        elif fb.dimension == "retries":
            if (
                task.metrics.retries is None
                and isinstance(fb.value, int)
                and not isinstance(fb.value, bool)
                and fb.value > 0
            ):
                interventions.extend(
                    _retry_interventions(
                        fb.value,
                        task_id=task.task_id,
                        workflow_id=workflow_id,
                        stamp=stable,
                    )
                )
                latest_fb_at = fb.recorded_at

    rework = by_dimension.get("rework")
    if corrective_kind is not None and (rework is None or rework.value == 0):
        # A named corrective actor without a count is one correction of that kind.
        interventions.extend(
            _rework_interventions(1, task_id=task.task_id, workflow_id=workflow_id, stamp=stable, kind=corrective_kind)
        )
    quality = _caller_quality(task.task_id, workflow_id, by_dimension)
    if task.metrics.files_changed is not None:
        quality.append(
            QualityObservation(
                subject="worker_result",
                dimension="change_size",
                workflow_id=workflow_id,
                task_id=task.task_id,
                value=float(task.metrics.files_changed),
                basis="measured",
                evidence_source="other",
                evaluator="frontierease",
                recorded_at=task.ended_at,
            )
        )
    if task.metrics.verification_status is not None:
        ver_status = task.metrics.verification_status
        ver_cmd = task.metrics.verification_command or "unknown"
        gate_passed: bool | None = None
        ver_value: float | None = None
        if ver_status == "passed":
            gate_passed = True
            ver_value = 1.0
        elif ver_status in ("failed", "timed_out"):
            gate_passed = False
            ver_value = 0.0
        quality.append(
            QualityObservation(
                subject="worker_result",
                dimension="acceptance_tests",
                workflow_id=workflow_id,
                task_id=task.task_id,
                value=ver_value,
                mandatory=True,
                gate_passed=gate_passed,
                basis="measured",
                evidence_source="other",
                evaluator=f"frontierease-verify:{ver_cmd}",
                recorded_at=task.ended_at,
            )
        )
    if quality:
        store.replace_quality(quality)
    if interventions:
        inserted_iv, _ = store.add_interventions(interventions)
        counts["interventions"] += inserted_iv

    intermediate_disp = ResultDisposition(
        task_id=current_disp.task_id,
        disposition=disposition,
        technical_success=current_disp.technical_success,
        artifact_correct=artifact_correct,
        first_pass=current_disp.first_pass,
        workflow_id=current_disp.workflow_id,
        recorded_at=latest_fb_at,
    )
    if intermediate_disp != current_disp:
        store.replace_disposition(intermediate_disp)

    derived_fp = derive_first_pass(task.task_id, store)
    final_disp = ResultDisposition(
        task_id=intermediate_disp.task_id,
        disposition=intermediate_disp.disposition,
        technical_success=intermediate_disp.technical_success,
        artifact_correct=intermediate_disp.artifact_correct,
        first_pass=derived_fp,
        workflow_id=intermediate_disp.workflow_id,
        recorded_at=intermediate_disp.recorded_at,
    )
    if final_disp != intermediate_disp:
        store.replace_disposition(final_disp)


def sync_telemetry(
    telemetry: TelemetryStore,
    store: EvaluationStore,
    *,
    caller: str | None = None,
    project_id: str | None = None,
    workflow_overrides: Mapping[str, str] | None = None,
    root_task_id: str | None = None,
) -> dict[str, int]:
    """Deterministically sync finished telemetry tasks and feedback into EvaluationStore."""
    counts: dict[str, int] = {
        "tasks": 0,
        "spans": 0,
        "interventions": 0,
        "dispositions": 0,
        "skipped_running": 0,
        "errors": 0,
    }
    overrides = workflow_overrides or {}
    tasks = telemetry.list_tasks(root_task_id=root_task_id)
    feedback_by_root: dict[str, list[FeedbackRecord]] = {}

    workflow_tasks: dict[str, list[TaskRecord]] = {}
    for task in tasks:
        if task.status == "running":
            counts["skipped_running"] += 1
            continue
        # A workflow assigned earlier (e.g. a session continuation recorded by the live hook) is persistent in the
        # store, so a later full sync without overrides never re-attributes the task to another workflow.
        known = store.dispositions(task_id=task.task_id)
        wf_id = overrides.get(task.task_id) or (known[0].workflow_id if known else None) or task.root_task_id
        workflow_tasks.setdefault(wf_id, []).append(task)

    for wf_id, wf_group in workflow_tasks.items():
        representative = next((t for t in wf_group if t.task_id == wf_id or t.task_id == t.root_task_id), wf_group[0])
        wf_added = False
        for task in wf_group:
            try:
                if not wf_added:
                    store.add_workflow(_workflow_record(representative, wf_id, caller=caller, project_id=project_id))
                    wf_added = True
                if task.root_task_id not in feedback_by_root:
                    feedback_by_root[task.root_task_id] = telemetry.list_feedback(root_task_id=task.root_task_id)
                task_fb = [fb for fb in feedback_by_root[task.root_task_id] if fb.task_id == task.task_id]
                _sync_single_task(task, wf_id, task_fb, store, counts)
                counts["tasks"] += 1
            except Exception:
                counts["errors"] += 1

    return counts
