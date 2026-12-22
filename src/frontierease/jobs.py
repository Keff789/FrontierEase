"""Compact MCP projections and blocking waits over Rutherford's background-job store.

Rutherford owns scheduling, status transitions, cancellation and retention. Waiting
observes its existing tasks without cancelling them when a caller leaves or its
wait deadline expires. No timer-driven status polling or model calls are needed.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import asdict
from typing import Any

from rutherford.domain.enums import JobStatus
from rutherford.domain.error_codes import ErrorCode
from rutherford.domain.errors import RutherfordError
from rutherford.services.jobs import JobRecord, JobStore

from .errors import BackendError
from .service import OperationArguments, Service
from .telemetry import TaskMetrics
from .workspace_changes import MAX_REPORTED_FILES

Execute = Callable[[str, OperationArguments], Awaitable[dict[str, Any]]]
_RESULT_PREFIX = "infersplice_result:"
_SUMMARY_LIMIT = 480
# A read-only package's answer is its deliverable: return it whole (bounded) instead of a one-line excerpt. A review
# with 15 defects and a quote for each takes about 5500 characters.
_ANSWER_LIMIT = 6000
_MAX_WAIT_SECONDS = 86400.0
_REPORT_LINE_RE = re.compile(r"^\s*(?:[-*]\s+)?(CHANGED|CHECKS|OPEN)\s*:(.*)$")
_MAX_REPORT_BLOCK_LINES = 10
MAX_ISOLATION_PATHS = 10


def _shorten_answer(answer: str) -> str:
    """Cut an answer that is too long after a whole line, and say so: a missing finding must not go unnoticed."""
    if len(answer) <= _ANSWER_LIMIT:
        return answer
    kept = answer[:_ANSWER_LIMIT].rsplit("\n", 1)[0].rstrip()
    return f"{kept}\n[cut: {len(answer) - len(kept)} more characters, job_result with verbose: true returns them]"


def _extract_report_block(output: str) -> str | None:
    """Return the last CHANGED/CHECKS/OPEN self-report block (up to 10 lines), or None."""
    lines = output.splitlines()
    labels: dict[int, str] = {}
    changed_indices: list[int] = []
    for idx, line in enumerate(lines):
        match = _REPORT_LINE_RE.match(line)
        if match is not None:
            label = match.group(1)
            labels[idx] = label
            if label == "CHANGED":
                changed_indices.append(idx)
    for c_idx in reversed(changed_indices):
        k_idx: int | None = None
        o_idx: int | None = None
        limit = min(len(lines), c_idx + _MAX_REPORT_BLOCK_LINES)
        for idx in range(c_idx + 1, limit):
            label = labels.get(idx)
            if label == "CHANGED":
                break
            if k_idx is None:
                if label == "CHECKS":
                    k_idx = idx
            elif o_idx is None:
                if label == "CHECKS":
                    break
                if label == "OPEN":
                    o_idx = idx
                    break
        if k_idx is None or o_idx is None:
            continue
        end_idx = o_idx + 1
        while end_idx < limit:
            nxt = lines[end_idx].strip()
            if not nxt or nxt.startswith("#"):
                break
            end_idx += 1
        return "\n".join(line.strip() for line in lines[c_idx:end_idx] if line.strip())
    return None


class JobManager:
    """Adapt one bounded Rutherford store to FrontierEase's existing operation service."""

    def __init__(
        self,
        execute: Execute,
        *,
        store: JobStore | None = None,
        wait_timeout_seconds: float = 600.0,
        wait_limit_seconds: float = _MAX_WAIT_SECONDS,
        cleanup_timeout_seconds: float = 10.0,
        queue_timeout_seconds: float = 600.0,
        use_shared_scheduler: bool = False,
        max_parallel: int = 100,
    ) -> None:
        self.store = store if store is not None else JobStore()
        self._execute = execute
        self._wait_timeout = wait_timeout_seconds
        self._wait_limit = wait_limit_seconds
        self._cleanup_timeout = cleanup_timeout_seconds
        self._queue_timeout = queue_timeout_seconds
        self._use_shared_scheduler = use_shared_scheduler
        self._slots = asyncio.Semaphore(max_parallel)
        # Idempotency metadata only: lifecycle and results remain in Rutherford.
        self._requests: dict[str, tuple[str, str]] = {}
        self._submit_lock = asyncio.Lock()
        self._closed = False

    @classmethod
    def for_service(cls, service: Service) -> JobManager:
        config = service.config
        return cls(
            service.execute,
            max_parallel=config.max_parallel,
            queue_timeout_seconds=config.job_queue_timeout_seconds,
            use_shared_scheduler=config.shared_scheduling is not None,
            wait_timeout_seconds=config.job_wait_timeout_seconds,
            wait_limit_seconds=config.job_wait_limit_seconds,
            cleanup_timeout_seconds=config.job_cleanup_timeout_seconds,
        )

    async def submit(self, arguments: OperationArguments, *, request_id: str | None = None) -> dict[str, Any]:
        fingerprint = hashlib.sha256(json.dumps(arguments, sort_keys=True).encode("utf-8")).hexdigest()
        async with self._submit_lock:
            if self._closed:
                raise BackendError("server_stopping")
            records = await self.store.list()
            retained = {record.job_id for record in records}
            self._requests = {key: value for key, value in self._requests.items() if value[1] in retained}
            if request_id is not None and request_id in self._requests:
                previous_fingerprint, job_id = self._requests[request_id]
                if previous_fingerprint != fingerprint:
                    raise BackendError("duplicate_request_conflict")
                return {**self._project(await self._get(job_id)), "deduplicated": True}

            async def run(_on_activity: Any) -> str:
                try:
                    response = await self._execute_queued(arguments.copy())
                except asyncio.CancelledError:
                    raise
                except BackendError as exc:
                    response = {"ok": False, "error": {"code": exc.code}}
                    if exc.metrics is not None:
                        response["metrics"] = asdict(exc.metrics)
                except Exception:
                    response = {"ok": False, "error": {"code": "internal_error"}}
                encoded = json.dumps(response, ensure_ascii=False)
                if response.get("ok") is False:
                    # Preserve the product envelope and metrics while Rutherford owns
                    # the failed lifecycle transition. Never expose exception messages.
                    raise RutherfordError(ErrorCode.INTERNAL, _RESULT_PREFIX + encoded)
                return encoded

            try:
                job_id = await self.store.submit("delegate", run, summary="Coding delegation")
            except RutherfordError as exc:
                raise self._store_error(exc) from None
            if request_id is not None:
                self._requests[request_id] = (fingerprint, job_id)
            return {"ok": True, "job_id": job_id, "status": "pending", "deduplicated": False}

    async def _execute_queued(self, arguments: OperationArguments) -> dict[str, Any]:
        if self._use_shared_scheduler:
            return await self._execute("delegate", arguments)
        started = time.monotonic()
        try:
            async with asyncio.timeout(self._queue_timeout):
                await self._slots.acquire()
        except TimeoutError:
            raise BackendError(
                "queue_timeout", metrics=TaskMetrics(queue_ms=(time.monotonic() - started) * 1000)
            ) from None
        try:
            queue_ms = (time.monotonic() - started) * 1000
            response = await self._execute("delegate", arguments)
            response["metrics"] = {**response.get("metrics", {}), "queue_ms": queue_ms}
            return response
        finally:
            self._slots.release()

    async def result(self, job_id: str, *, verbose: bool = False) -> dict[str, Any]:
        record = await self._get(job_id)
        result = self._project(record)
        if verbose and record.is_finished:
            response = self._response(record)
            if response is not None:
                result["response"] = response
        return result

    async def wait(self, job_id: str, *, timeout_seconds: float | None = None) -> dict[str, Any]:
        results = await self.wait_many([job_id], timeout_seconds=timeout_seconds)
        return {**results["jobs"][0], "wait_timed_out": results["wait_timed_out"]}

    async def wait_many(self, job_ids: list[str], *, timeout_seconds: float | None = None) -> dict[str, Any]:
        timeout = self._wait_timeout if timeout_seconds is None else timeout_seconds
        if isinstance(timeout, bool) or not math.isfinite(timeout) or not 0 <= timeout <= _MAX_WAIT_SECONDS:
            raise BackendError("invalid_arguments")
        if not job_ids or len(job_ids) > 100 or len(set(job_ids)) != len(job_ids):
            raise BackendError("invalid_arguments")
        timeout = min(timeout, self._wait_limit)
        records = [await self._get(job_id) for job_id in job_ids]
        tasks = {record.task for record in records if record.task is not None}
        pending: set[asyncio.Task[None]] = set()
        if tasks:
            # asyncio.wait leaves the tasks alone on timeout AND caller cancellation.
            # Waiting for the task also observes cleanup after store.cancel marks the
            # record terminal; a terminal status alone does not mean cleanup finished.
            _, pending = await asyncio.wait(tasks, timeout=timeout, return_when=asyncio.ALL_COMPLETED)
        jobs = [self._project(record) for record in records]
        return {"ok": True, "jobs": jobs, "wait_timed_out": bool(pending)}

    async def cancel(self, job_id: str) -> dict[str, Any]:
        try:
            record = await self.store.cancel(job_id)
        except RutherfordError as exc:
            raise self._store_error(exc) from None
        return self._project(record)

    async def close(self) -> None:
        """Cancel retained work and give runtime cleanup a bounded shutdown window."""
        async with self._submit_lock:
            self._closed = True
            records = await self.store.list()
            for record in records:
                if not record.is_finished:
                    await self.store.cancel(record.job_id)
            tasks = {record.task for record in records if record.task is not None and not record.task.done()}
        if tasks:
            # A second cancel can interrupt subprocess cleanup. Keep waiting tasks
            # intact if the runtime exhausts the cleanup window.
            await asyncio.wait(tasks, timeout=self._cleanup_timeout)

    async def _get(self, job_id: str) -> JobRecord:
        try:
            return await self.store.get(job_id)
        except RutherfordError as exc:
            raise self._store_error(exc) from None

    @staticmethod
    def _store_error(error: RutherfordError) -> BackendError:
        return BackendError(
            {
                ErrorCode.JOB_NOT_FOUND: "job_not_found",
                ErrorCode.TOO_MANY_JOBS: "too_many_jobs",
            }.get(error.code, "internal_error")
        )

    @staticmethod
    def _response(record: JobRecord) -> dict[str, Any] | None:
        encoded = record.result
        if record.error is not None and record.error.message.startswith(_RESULT_PREFIX):
            encoded = record.error.message[len(_RESULT_PREFIX) :]
        if encoded is None:
            return None
        response: dict[str, Any] = json.loads(encoded)
        return response

    @classmethod
    def _project(cls, record: JobRecord) -> dict[str, Any]:
        response = cls._response(record) or {}
        summary = {
            JobStatus.PENDING: "Delegation accepted.",
            JobStatus.RUNNING: "Delegation running.",
            JobStatus.SUCCEEDED: "Delegation completed.",
            JobStatus.FAILED: "Delegation failed.",
            JobStatus.CANCELLED: "Delegation cancelled.",
        }[record.status]
        output = response.get("result")
        changes = response.get("changes")
        if record.status is JobStatus.SUCCEEDED and isinstance(output, str):
            report_block = _extract_report_block(output)
            if response.get("read_only") and report_block is None:
                summary = _shorten_answer(output.strip())
            else:
                # Prefer the structured self-report block when present; otherwise fall back to a compact excerpt.
                summary = report_block if report_block is not None else " ".join(output.split())
                if len(summary) > _SUMMARY_LIMIT:
                    summary = summary[: _SUMMARY_LIMIT - 1].rstrip() + "…"
        changed_files: list[dict[str, Any]] | None = None
        changed_files_truncated = False
        changed_lines: dict[str, int | None] | None = None
        changed_files_reason: str | None = None
        if isinstance(changes, dict):
            raw_files = changes.get("files")
            if isinstance(raw_files, list):
                sorted_files = sorted(raw_files, key=lambda item: item["path"])
                changed_files = sorted_files[:MAX_REPORTED_FILES]
                changed_files_truncated = bool(changes.get("truncated")) or len(sorted_files) > MAX_REPORTED_FILES
                changed_lines = {
                    "added": changes.get("lines_added"),
                    "removed": changes.get("lines_removed"),
                }
            else:
                reason = changes.get("reason")
                changed_files_reason = reason if isinstance(reason, str) else None
        result: dict[str, Any] = {
            "ok": record.status not in {JobStatus.FAILED, JobStatus.CANCELLED},
            "job_id": record.job_id,
            "status": record.status.value,
            "summary": summary,
            "changed_files": changed_files,
            "changed_files_truncated": changed_files_truncated,
            "changed_lines": changed_lines,
            "artifacts": [],
            "verification": response.get("verification", "not_performed"),
            "metrics": {key: value for key, value in response.get("metrics", {}).items() if value is not None},
        }
        if changed_files_reason is not None:
            result["changed_files_reason"] = changed_files_reason
        if isinstance(changes, dict) and isinstance(changes.get("outside_paths"), list):
            # Changes outside the declared paths, possibly made by a concurrent package.
            result["outside_paths"] = changes["outside_paths"]
            if isinstance(changes.get("outside_paths_total"), int):
                result["outside_paths_total"] = changes["outside_paths_total"]
        isolation = changes.get("isolation") if isinstance(changes, dict) else None
        if isinstance(isolation, dict):
            # Compact: how many files reached the workspace, plus anything the caller must look at.
            compact: dict[str, Any] = {"applied": len(isolation.get("applied") or [])}
            for key in ("conflicts", "skipped", "deletions_not_applied"):
                if isolation.get(key):
                    compact[key] = isolation[key][:MAX_ISOLATION_PATHS]
            if isolation.get("deletions_not_applied_total"):
                compact["deletions_not_applied_total"] = isolation["deletions_not_applied_total"]
            if isolation.get("kept"):
                compact["kept"] = isolation["kept"]
            result["isolation"] = compact
        if "peer_review" in response:
            # Peer review status and defect count, kept compact like the verification block.
            result["peer_review"] = response["peer_review"]
        if "task_id" in response:
            result["task_id"] = response["task_id"]
        if "session_handle" in response:
            result["session_handle"] = response["session_handle"]
        for key in ("routed_agent", "fallback_from", "fallback_chain"):
            if key in response:
                result[key] = response[key]
        if "error" in response:
            result["error"] = response["error"]
        elif record.status in {JobStatus.FAILED, JobStatus.CANCELLED}:
            result["error"] = {"code": "cancelled" if record.status is JobStatus.CANCELLED else "internal_error"}
        return result
