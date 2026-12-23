"""Transport-independent operations. All routing choices come from the operator configuration."""

import asyncio
import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import tempfile
import time
import uuid
from collections import Counter, OrderedDict
from collections.abc import AsyncIterator, Iterator, Mapping
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any, Required, TypedDict, cast

from pydantic import ValidationError

from . import api, cli
from .acceptance import Acceptance, GivenTests, given_tests, one_package
from .adapters import AGENT_ROUTES
from .agent_observations import AgentObservations
from .capabilities import (
    Capability,
    Layer,
    RequirementInput,
    Requirements,
    describe_capabilities,
    match_capabilities,
    operation_layer,
)
from .config import AgentConfig, AppConfig, ModelConfig, ResolvedEndpoint, resolve_endpoint, resolve_model_name
from .debug_trace import capture_tool_trace
from .diagnostics import TimeoutCapture, capture_timeouts, record_timeout
from .endpoint_probes import probe_endpoint
from .errors import BackendError
from .feedback import (
    Feedback,
    FeedbackDimension,
    FeedbackEnumValue,
    Issue,
    IssueBasis,
    IssueCategory,
    IssueComponent,
    IssueState,
)
from .scheduler import SharedScheduler
from .telemetry import TaskMetrics, TaskMetricsValues, TelemetryStore
from .isolation import (
    ISOLATION_DIR,
    EarlierWork,
    IsolatedCopy,
    IsolationError,
    apply_changes,
    continue_copy,
    create_copy,
    in_scope,
    may_delete,
    remove_copy,
)
from .templates import ACCEPT, apply_template, render_template, resolve_templates, split_values
from .verification import (
    VerifyRequest,
    build_repair_prompt,
    names_tests,
    supports_session_continuation,
    validate_verification,
)
from .worker_cleanup import Cleanup, current_cleanup, watch_workers
from .workspace_changes import diff as diff_workspace_changes
from .workspace_changes import snapshot as snapshot_workspace


class OperationArguments(TypedDict, total=False):
    """Client arguments after MCP schema validation."""

    model: str
    agent: str
    prompt: Required[str]
    workspace: str
    write: bool
    allow_external: bool
    confidential: bool
    required_capabilities: dict[str, RequirementInput]
    optional_capabilities: dict[str, RequirementInput]
    session_handle: str
    stream: bool
    verify: dict[str, Any]
    paths: list[str]
    isolate: bool
    peer_review: bool
    template: str
    vars: dict[str, str]
    difficulty: str
    fallback_agent: str


AUTO_AGENT = "auto"
OUTPUT_LIMIT_CONTINUATION = (
    "Your previous reply stopped at the output limit, and its unfinished part is lost, thoughts included. Continue the "
    "same task from where you stopped: do not repeat finished work, think in shorter steps, and write remaining or long "
    "files in several smaller parts with separate edit or write calls."
)
# Same form as a worker's own report, so callers read it the same way.
_STOPPED_REPORT = (
    "CHANGED: see the changed files\n"
    "CHECKS: the acceptance check passes, although the worker was stopped ({code}) before it reported\n"
    "OPEN: look for unfinished parts the check does not cover"
)
_LOST_NOTE = (
    "These files changed since the previous turn, and its version of them is gone: {names}. Read them before you edit."
)
_FALLBACK_PREFIX = (
    "A previous worker attempted this task in this workspace and {outcome}. Files may already be partly written. "
    "Inspect the current state first, then complete and fix the task.\n\n"
)
# Refusals before a worker ran say nothing about the worker; another worker would be refused the same way.
_MAX_ESCALATIONS = 2
# Such a worker never touched the package, so it does not use up an attempt.
_NEVER_STARTED = frozenset(
    {"acp_usage_limited", "acp_auth_required", "acp_handshake_failed", "acp_profile_busy", "initialization_timeout"}
)
_NO_FALLBACK = frozenset(
    {
        "external_denied", "workspace_denied", "permission_denied", "model_not_allowed", "agent_unavailable",
        "invalid_verification", "invalid_paths", "invalid_template", "prompt_too_large", "recursive_delegation", "service_closed",
        "task_not_allowed", "model_required", "unknown_session_handle",
    }
)


MAX_DECLARED_PATHS = 64
# Peer review bounds: how much of the diff the reviewer sees and how many defect lines may go back to the worker.
MAX_REVIEW_FILES = 20
MAX_REVIEW_DEFECTS = 15
# The reviewer already knows the check passed; anything else is noise in a review of a passing package.
_PEER_REVIEW_NOTES = "The acceptance check already passed; report only defects against the spec or clear bugs."
_MORE_DEFECTS = re.compile(r"(\d{1,4}) more\b", re.IGNORECASE)
_PEER_REVIEW_FIX = (
    "A reviewer found these possible defects. Fix the real ones, ignore false alarms, keep the tests passing."
)
# Changes outside a package's paths are named only so the caller notices concurrent work; a short sample suffices.
MAX_OUTSIDE_PATHS = 10
# Unapplied deletions named in an isolation report; the total still tells the caller the real count.
MAX_UNAPPLIED_DELETIONS = 10
_DEADLINE_ERRORS = frozenset({"timeout", "timed_out", "backend_timeout"})
# A limit stopped the worker, which may have been finished: its work counts if the acceptance check passes.
_STOPPED_EARLY = frozenset({"task_timeout", "inactivity_timeout", "worker_stalled", "output_limit"})
# Results of a check that does not speak against the work, although it may say nothing about it.
_GOOD_ENOUGH = frozenset({"passed", "inconclusive"})
# Results that do. Code that hangs does not fail, it runs into the time limit of the check.
_REJECTED = frozenset({"failed", "timed_out"})
# Failures after which the files are not worth checking: nothing ran.
_NO_VERIFY_AFTER_FAILURE = frozenset(
    {"queue_timeout", "service_closed", "sandbox_unavailable", "backend_unavailable", "backend_unreachable",
     "acp_usage_limited", "prompt_too_large"}
)


def resolve_declared_paths(raw: Any, workspace: Path, write: bool) -> tuple[Path, ...] | None:
    """Workspace-relative files or directories a write package may change; ``None`` means the whole workspace."""
    if raw is None:
        return None
    if not write or not isinstance(raw, list) or not 1 <= len(raw) <= MAX_DECLARED_PATHS:
        raise BackendError("invalid_paths")
    resolved: list[Path] = []
    for item in raw:
        if not isinstance(item, str) or not item.strip() or "\0" in item:
            raise BackendError("invalid_paths")
        relative = Path(item)
        if relative.is_absolute() or ".." in relative.parts:
            raise BackendError("invalid_paths")
        target = (workspace / relative).resolve(strict=False)
        if target == workspace or not target.is_relative_to(workspace):
            raise BackendError("invalid_paths")
        resolved.append(target)
    return tuple(sorted(set(resolved)))


def _worker_can_fix(check: Mapping[str, Any]) -> bool:
    """Whether the check speaks against the work itself.

    Work that passes only with changes outside the package does not get better by another turn or another worker: it is
    up to the caller to allow them.
    """
    return check.get("status") in _REJECTED and "passes_only_with" not in check


class FeedbackArguments(TypedDict, total=False):
    task_id: Required[str]
    dimension: Required[FeedbackDimension]
    value: FeedbackEnumValue
    count: int


class ReviewArguments(TypedDict, total=False):
    task_id: Required[str]
    caller_evaluation: FeedbackEnumValue
    requirement_completeness: FeedbackEnumValue
    independent_tests: FeedbackEnumValue
    corrective_actor: FeedbackEnumValue
    final_quality: FeedbackEnumValue
    retries: int
    rework: int


_REVIEW_DIMENSIONS: tuple[FeedbackDimension, ...] = (
    "caller_evaluation",
    "requirement_completeness",
    "independent_tests",
    "corrective_actor",
    "final_quality",
    "retries",
    "rework",
)


class IssueArguments(TypedDict, total=False):
    task_id: Required[str]
    category: Required[IssueCategory]
    basis: Required[IssueBasis]
    state: IssueState
    component: IssueComponent


def _known_capabilities(capabilities: dict[str, Any]) -> dict[str, Any]:
    known = {name: value for name, value in capabilities.items() if value.get("status") != "unknown"}
    return {"capabilities": known, "unknown_capabilities": len(capabilities) - len(known)}


@dataclass(frozen=True)
class _Continuation:
    session_id: str
    scope: str
    expires_at: float
    data_directory: Path | None = None
    # Where the session worked, and what it left there because its check failed.
    earlier: EarlierWork | None = None


# The same for a worker that takes over a routed package from another one.
_left_behind: ContextVar[list[EarlierWork] | None] = ContextVar("left_behind", default=None)
_SESSION_LIMIT = 100
_SESSION_TTL_SECONDS = 3600.0
_SESSION_HANDLE = re.compile(r"[0-9a-f]{48}")
_WORKER_REPORT_CONTRACT_BODY = (
    "End your reply with at most 10 lines:\n"
    "CHANGED: files\n"
    "CHECKS: commands run and results, or none (no shell)\n"
    "OPEN: open issues or none\n"
    "Do not repeat code. Change existing files with small targeted edits instead of rewriting them, and write "
    "large new files in several parts, so no single reply exceeds your output limit."
)
WORKER_REPORT_CONTRACT_SUFFIX = "\n\n" + _WORKER_REPORT_CONTRACT_BODY


def _with_report_contract(prompt: str, *, enabled: bool) -> str:
    if not enabled or prompt.rstrip().endswith(_WORKER_REPORT_CONTRACT_BODY):
        return prompt
    return prompt + WORKER_REPORT_CONTRACT_SUFFIX


def _merge_agent_metrics(first: TaskMetricsValues, second: TaskMetricsValues) -> TaskMetricsValues:
    """Sum numeric usage and timing fields across an initial run and a repair turn."""
    merged: dict[str, Any] = dict(first)
    for key, value in second.items():
        if value is None or isinstance(value, bool):
            continue
        prev = merged.get(key)
        if isinstance(prev, (int, float)) and not isinstance(prev, bool) and isinstance(value, (int, float)):
            merged[key] = prev + value
        else:
            merged[key] = value
    return merged  # type: ignore[return-value]


def _known_metrics(metrics: TaskMetrics | None) -> TaskMetricsValues:
    """The measured fields of a failed run, in the form a result carries them."""
    values = {name: value for name, value in asdict(metrics).items() if value is not None} if metrics else {}
    return cast(TaskMetricsValues, values)


def _failure_code(failure: BackendError) -> str:
    """The code callers see: whatever timer ended the turn, the worker ran out of time."""
    return "task_timeout" if failure.code in _DEADLINE_ERRORS else failure.code


def _failed_turn(
    exc: TimeoutError | BackendError, seconds: float, earlier: TaskMetricsValues | None = None
) -> BackendError:
    """The error of a turn with all that was measured, including the turn before it."""
    failure = exc if isinstance(exc, BackendError) else BackendError("timeout")
    measured = _known_metrics(failure.metrics)
    if not measured and _failure_code(failure) in _STOPPED_EARLY:
        measured = {"backend_roundtrip_ms": seconds * 1000}
    if earlier is not None:
        measured = _merge_agent_metrics(earlier, measured)
    if measured:
        failure.metrics = TaskMetrics(**measured)
    return failure


def _missing_files(workspace: Path, work_dir: Path, paths: tuple[Path, ...] | None, before: Any) -> list[str]:
    """Declared files that neither existed before nor were written: the worker was stopped too early."""
    names = [path.relative_to(workspace).as_posix() for path in paths or ()]
    known = before.files if before is not None and before.files is not None else {}
    return [name for name in names if name not in known and not (work_dir / name).exists()]


def _review_defects(reply: str) -> tuple[list[str], int]:
    """Defect lines (``path:line problem``) of a peer review and how many more there are; prose counts as none."""
    lines = [line.strip() for line in reply.splitlines()]
    more = [int(match.group(1)) for match in map(_MORE_DEFECTS.match, lines) if match is not None]
    named = [line for line in lines if ":" in line and not _MORE_DEFECTS.match(line)]
    return named[:MAX_REVIEW_DEFECTS], sum(more) + max(0, len(named) - MAX_REVIEW_DEFECTS)


def _make_group_writable(workspace: Path, files: Any) -> None:
    """Add group write to added or modified files and their parent directories inside the workspace that this process
    owns; best effort, never follows symbolic links."""
    root = workspace.resolve()
    seen: set[Path] = set()
    for item in files:
        if item.status == "deleted":
            continue
        target = root / item.path
        for path in (target, *target.parents):
            if path == root or root not in path.parents or path in seen:
                break
            seen.add(path)
            try:
                info = os.lstat(path)
                if info.st_uid != os.getuid() or stat.S_ISLNK(info.st_mode):
                    continue
                extra = stat.S_IWGRP | (stat.S_IXGRP if stat.S_ISDIR(info.st_mode) else 0)
                if info.st_mode & extra != extra:
                    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0))
                    try:
                        os.fchmod(fd, stat.S_IMODE(os.fstat(fd).st_mode) | extra)
                    finally:
                        os.close(fd)
            except OSError:
                continue


_STALE_COPY_SECONDS = 24 * 3600


def _discard_stale_copies(workspace: Path) -> None:
    """Remove kept job copies older than a day; best effort."""
    root = workspace / ISOLATION_DIR
    try:
        entries = list(os.scandir(root))
    except OSError:
        return
    cutoff = time.time() - _STALE_COPY_SECONDS
    for entry in entries:
        try:
            if entry.is_dir(follow_symlinks=False) and entry.stat(follow_symlinks=False).st_mtime < cutoff:
                remove_copy(IsolatedCopy(workspace=workspace.resolve(), path=Path(entry.path).resolve()))
        except OSError:
            continue


def _lost_note(files: tuple[str, ...]) -> str:
    """Tell a worker which files are no longer as it, or the worker before it, left them."""
    if not files:
        return ""
    names = ", ".join(files[:MAX_OUTSIDE_PATHS])
    if len(files) > MAX_OUTSIDE_PATHS:
        names += f" and {len(files) - MAX_OUTSIDE_PATHS} more"
    return _LOST_NOTE.format(names=names)


async def _safe_snapshot(workspace: Path) -> Any:
    """Inventory off the event loop; an inventory failure leaves changes unknown and never fails the task."""
    try:
        return await asyncio.shield(asyncio.to_thread(snapshot_workspace, workspace))
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - observational only
        return None


_queue_observations: ContextVar[list[float] | None] = ContextVar("queue_observations", default=None)


class Service:
    def __init__(self, config: AppConfig, telemetry: TelemetryStore) -> None:
        self.config = config
        self._scheduler = (
            SharedScheduler(config.shared_scheduling.state_directory) if config.shared_scheduling else None
        )
        self.telemetry = telemetry
        self.templates = resolve_templates(config.prompt_templates)
        self.agent_observations = AgentObservations(telemetry.path)
        self._owner_id = secrets.token_hex(32)
        self._active: Counter[str | tuple[str, str]] = Counter()
        self._workspaces: list[tuple[tuple[Path, ...], bool]] = []
        # Delegations running in this process per agent; agent="auto" routes to a free pool member.
        self._route_load: Counter[str] = Counter()
        self._route_changed: asyncio.Condition | None = None
        self._sessions: OrderedDict[str, _Continuation] = OrderedDict()
        self._native_states: dict[Path, Cleanup] = {}
        self._native_inflight: set[Path] = set()
        self._session_timer: asyncio.TimerHandle | None = None
        self._closed = False
        self.caller: str | None = None  # MCP client name, set by the transport when known
        # Session continuations stay in the workflow of their first task (bounded like the session table).
        self._handle_workflow: OrderedDict[str, str] = OrderedDict()
        self._workflow_overrides: OrderedDict[str, str] = OrderedDict()

    def _auto_evaluate(self, root_task_id: str) -> None:
        """Mirror finished tasks and caller feedback into the evaluation store next to the telemetry database.

        Best effort and local only: it never fails or delays a task by more than one SQLite write, makes no model
        call, and can be disabled with FRONTIEREASE_AUTO_EVALUATION=0.
        """
        if os.environ.get("FRONTIEREASE_AUTO_EVALUATION", "1") == "0":
            return
        try:
            from .usage.autoeval import sync_telemetry
            from .usage.evalstore import EvaluationStore

            store = EvaluationStore(self.telemetry.path.parent / "usage.sqlite3")
            sync_telemetry(self.telemetry, store, caller=self.caller, root_task_id=root_task_id,
                           workflow_overrides=self._workflow_overrides)
        except Exception:  # noqa: BLE001 - evaluation is observational and must never break delegation
            return

    def record_blocking_wait(self, task_ids: list[str], start_ms: float, end_ms: float) -> None:
        """Record one caller blocking wait (delegate_blocking, wait_job, wait_jobs) per affected workflow.

        The wait is measured at the server; overlapping waits of one workflow are merged by the timing report, never
        summed. Unfinished jobs have no task yet and contribute nothing.
        """
        if os.environ.get("FRONTIEREASE_AUTO_EVALUATION", "1") == "0" or end_ms <= start_ms:
            return
        try:
            from .usage.evalstore import EvaluationStore
            from .usage.evaluation import TimeSpan

            store = EvaluationStore(self.telemetry.path.parent / "usage.sqlite3")
            spans = []
            for workflow in sorted({self._workflow_of(task_id) for task_id in task_ids}):
                spans.append(TimeSpan(kind="primary_blocking_wait", start_ms=start_ms, end_ms=end_ms, side="server",
                                      workflow_id=workflow, basis="measured"))
            store.add_spans(spans)
        except Exception:  # noqa: BLE001 - observational only
            return

    def _workflow_of(self, task_id: str) -> str:
        if task_id in self._workflow_overrides:
            return self._workflow_overrides[task_id]
        return self.telemetry.get_task(task_id).root_task_id

    def report_feedback(self, arguments: FeedbackArguments) -> dict[str, Any]:
        if arguments["dimension"] == "verifier_verdict":
            raise BackendError("trusted_verifier_required")
        if ("count" in arguments) == ("value" in arguments):
            raise BackendError("invalid_feedback")
        try:
            value = arguments["count"] if "count" in arguments else arguments["value"]
            record = self.telemetry.attach_feedback(
                arguments["task_id"], Feedback(arguments["dimension"], value), owner_id=self._owner_id
            )
        except KeyError:
            raise BackendError("unknown_task") from None
        except (ValueError, TypeError):
            raise BackendError("feedback_rejected") from None
        self._auto_evaluate(record.root_task_id)
        return {"ok": True, "authority": "caller_reported", "feedback": record.to_dict()}

    def review_task(self, arguments: ReviewArguments) -> dict[str, Any]:
        if not isinstance(arguments, Mapping) or "task_id" not in arguments:
            raise BackendError("invalid_arguments")
        args: Mapping[str, Any] = arguments
        if set(args) - {"task_id", *_REVIEW_DIMENSIONS} or not any(
            dimension in args for dimension in _REVIEW_DIMENSIONS
        ):
            raise BackendError("invalid_arguments")
        try:
            observations = [
                Feedback(dimension, args[dimension]) for dimension in _REVIEW_DIMENSIONS if dimension in args
            ]
            records = self.telemetry.attach_feedback_batch(args["task_id"], observations, owner_id=self._owner_id)
        except KeyError:
            raise BackendError("unknown_task") from None
        except (ValueError, TypeError):
            raise BackendError("feedback_rejected") from None
        if records:
            self._auto_evaluate(records[0].root_task_id)
        return {"ok": True, "authority": "caller_reported", "recorded": [record.to_dict() for record in records]}

    def report_issue(self, arguments: IssueArguments) -> dict[str, Any]:
        try:
            issue = Issue(
                arguments["category"],
                arguments["basis"],
                arguments.get("state", "unresolved"),
                arguments.get("component", "unknown"),
            )
            record = self.telemetry.attach_issue(arguments["task_id"], issue, owner_id=self._owner_id)
        except KeyError:
            raise BackendError("unknown_task") from None
        except (ValueError, TypeError):
            raise BackendError("issue_rejected") from None
        return {"ok": True, "authority": "caller_reported", "issue": record.to_dict()}

    def _model_layers(self, model: ModelConfig) -> list[Layer]:
        claims = dict(model.capabilities)
        for name, field in (("tool_calling", "tool_calling"), ("vision", "multimodal")):
            if field in model.model_fields_set and name not in claims:
                enabled = model.tool_calling if field == "tool_calling" else model.multimodal
                claims[name] = Capability(status="supported" if enabled else "unsupported", evidence="configured")
        layers = [Layer("provider", self.config.providers[model.provider].capabilities)]
        if model.endpoint is not None:
            layers.append(Layer("endpoint", self.config.endpoints[model.endpoint].capabilities))
        layers.append(Layer("model", claims))
        return layers

    def _check_capabilities(
        self,
        args: OperationArguments,
        operation: str,
        model: ModelConfig,
        report: dict[str, Any],
        agent: AgentConfig | None = None,
    ) -> None:
        if "required_capabilities" not in args and "optional_capabilities" not in args:
            return
        try:
            requirements = Requirements.model_validate(
                {"required": args.get("required_capabilities", {}), "optional": args.get("optional_capabilities", {})}
            )
        except ValidationError:
            raise BackendError("invalid_arguments") from None
        layers = self._model_layers(model)
        if agent is not None:
            layers.append(Layer("agent", agent.capabilities))
        layers.append(
            operation_layer(
                operation, write=args.get("write", False) and self.config.allow_write, stream=args.get("stream", False)
            )
        )
        report.update(match_capabilities(layers, requirements))
        if not report["eligible"]:
            raise BackendError("capability_unavailable")

    def list_models(self) -> dict[str, Any]:
        models = []
        for key, model in self.config.models.items():
            agents = {name: agent for name, agent in self.config.agents.items() if key in agent.models}
            if model.endpoint is not None:
                locality = self.config.endpoints[model.endpoint].locality
            else:
                locality = (
                    "local" if agents and all(agent.locality == "local" for agent in agents.values()) else "external"
                )
            models.append(
                {
                    "id": key,
                    "model": model.name,
                    "version": model.version,
                    "provider": model.provider,
                    "reasoning_effort": model.reasoning_effort,
                    "locality": locality,
                    "endpoint": model.endpoint,
                    "agents": list(agents),
                    "ask": model.endpoint is not None
                    and self.config.endpoints[model.endpoint].enabled
                    and "ask" in model.allowed_tasks,
                    "capabilities": describe_capabilities(self._model_layers(model)),
                }
            )
        return {"models": models}

    def precheck_verification(self, args: dict[str, Any]) -> None:
        """Reject an invalid verify request at submission, before a job is queued or a worker starts."""
        workspace = cli.validate_workspace(str(args.get("workspace")), tuple(Path(p) for p in self.config.workspaces))
        if args.get("verify") is None:
            self._given_tests(args, None, workspace)
            return
        keys = [str(args.get("agent"))]
        if keys[0] == AUTO_AGENT:
            keys = self.routing_pool(
                str(args.get("difficulty", "normal")),
                confidential=bool(args.get("confidential", False)),
                allow_external=bool(args.get("allow_external", False)),
            )
        if isinstance(args.get("fallback_agent"), str):
            keys.append(args["fallback_agent"])
        if not keys or any(key not in self.config.agents or not self.config.agents[key].enabled for key in keys):
            raise BackendError("agent_unavailable")
        self._given_tests(args, validate_verification(args["verify"], self.config, workspace), workspace)

    def _package_tests(self, args: Mapping[str, Any], variable: str) -> str | None:
        """Value of a template variable that names tests; None if this package has none."""
        template = self.templates.get(str(args.get("template")))
        value = (args.get("vars") or {}).get(variable) if template and variable in template.variables else None
        return value if isinstance(value, str) else None

    def _package_files(self, args: Mapping[str, Any], workspace: Path, write: bool) -> tuple[Path, ...] | None:
        """What this package may change; with declared files also the tests it has to make pass, unless they exist."""
        paths = resolve_declared_paths(args.get("paths"), workspace, write)
        if paths is None:
            return None
        names = filter(names_tests, split_values(self._package_tests(args, "tests") or ""))
        tests = {(workspace / name.split("::", 1)[0]).resolve(strict=False) for name in names}
        new = {path for path in tests if path.is_relative_to(workspace) and not path.exists()}
        return tuple(sorted({*paths, *new}))

    def _given_tests(
        self, args: Mapping[str, Any], request: VerifyRequest | None, workspace: Path
    ) -> GivenTests | None:
        """The tests the caller wrote for this package, read before a worker can change them."""
        names = self._package_tests(args, ACCEPT)
        return given_tests(names, request, workspace) if names is not None else None


    def apply_template(self, args: dict[str, Any]) -> dict[str, Any]:
        """Validate a templated delegation at submission and fill in what its template implies."""
        return apply_template(args, self.templates)

    def precheck_paths(self, args: dict[str, Any]) -> None:
        """Reject invalid declared paths at submission, before a job is queued."""
        if args.get("paths") is None:
            return
        workspace = cli.validate_workspace(str(args.get("workspace")), tuple(Path(p) for p in self.config.workspaces))
        resolve_declared_paths(args["paths"], workspace, bool(args.get("write", False)))

    def verification_rules(self) -> dict[str, Any]:
        """What callers may pass per configured check; argv and paths stay private."""
        return {
            key: {"allow_args": command.allow_args, "allowed_flags": list(command.allowed_flags)}
            for key, command in sorted(self.config.verification_commands.items())
        }

    def list_agents(self) -> dict[str, Any]:
        from .acp_runtime import discover_local_acp

        # Uninstalled ACP registry agents are counted rather than listed.
        registry = discover_local_acp()
        installed = [entry for entry in registry if entry.get("executable_found")]
        observed = self.agent_observations.get() if self.config.agents else {}
        return {
            "acp_registry": installed,
            "acp_registry_not_installed": len(registry) - len(installed),
            "agents": [
                {
                    "id": key,
                    "backend": agent.backend,
                    "locality": agent.locality,
                    "enabled": agent.enabled,
                    "models": agent.models,
                    "hint": agent.hint,
                    "observed": observed[key].copy() if key in observed else None,
                    **_known_capabilities(describe_capabilities([Layer("agent", agent.capabilities)])),
                    "executable_found": shutil.which(str(agent.executable or agent.backend), path=cli.SAFE_PATH)
                    is not None,
                }
                for key, agent in self.config.agents.items()
            ],
        }

    def list_providers(self) -> dict[str, Any]:
        return {
            "providers": [
                {
                    "id": key,
                    "protocol": provider.protocol,
                    "capabilities": describe_capabilities([Layer("provider", provider.capabilities)]),
                }
                for key, provider in self.config.providers.items()
            ]
        }

    def health_check(self) -> dict[str, Any]:
        return {
            "ok": True,
            "transport": "stdio",
            "models": len(self.config.models),
            "agents": self.list_agents()["agents"],
            "active": self._active["total"],
            "max_parallel": self.config.max_parallel,
            "backend_probe": "configuration_only",
        }

    def close(self) -> None:
        self._closed = True
        if self._session_timer is not None:
            self._session_timer.cancel()
            self._session_timer = None
        self._sessions.clear()
        for directory in list(self._native_states):
            self._discard_native_state(directory)
        if self._scheduler is not None:
            self._scheduler.close()

    async def probe_endpoint(self, endpoint_id: str, *, allow_external: bool = False) -> dict[str, Any]:
        """Run explicit model discovery under the same execution and egress limits as inference."""
        if any(
            os.environ.get(key, "0") != "0" for key in ("FRONTIEREASE_DELEGATION_DEPTH", "INFERSPLICE_DELEGATION_DEPTH")
        ):
            raise BackendError("recursive_delegation")
        endpoint = self.config.endpoints.get(endpoint_id)
        if endpoint is None:
            raise BackendError("unknown_endpoint")
        if not endpoint.enabled:
            raise BackendError("endpoint_disabled")
        if endpoint.locality != "local" and not allow_external:
            raise BackendError("external_denied")
        async with self._admit({("endpoint", endpoint_id): endpoint.max_parallel}, provider=endpoint.provider):
            return await probe_endpoint(self.config, endpoint_id, allow_external=allow_external)

    @contextmanager
    def _slot(
        self,
        limits: dict[str | tuple[str, str], int],
        workspace: Path | None = None,
        write: bool = False,
        paths: tuple[Path, ...] | None = None,
    ) -> Iterator[None]:
        # No await between checking a lease and taking it on this event loop.
        limits = {"total": self.config.max_parallel, **limits}
        if any(self._active[key] >= limit for key, limit in limits.items()):
            raise BackendError("busy")
        scope = (paths or (workspace,)) if workspace is not None else ()
        if any(
            (write or other_write) and (mine.is_relative_to(other) or other.is_relative_to(mine))
            for other_scope, other_write in self._workspaces
            for other in other_scope
            for mine in scope
        ):
            raise BackendError("workspace_busy")
        self._active.update(limits.keys())
        entry = (scope, write)
        if scope:
            self._workspaces.append(entry)
        try:
            yield
        finally:
            self._active.subtract(limits.keys())
            if scope:
                self._workspaces.remove(entry)

    @asynccontextmanager
    async def _admit(
        self,
        limits: dict[str | tuple[str, str], int],
        workspace: Path | None = None,
        write: bool = False,
        *,
        provider: str,
        paths: tuple[Path, ...] | None = None,
    ) -> AsyncIterator[None]:
        shared, scheduler = self.config.shared_scheduling, self._scheduler
        if shared is None or scheduler is None:
            with self._slot(limits, workspace, write, paths), watch_workers():
                yield
            return
        resources = {":".join(key) if isinstance(key, tuple) else key: limit for key, limit in limits.items()}
        groups = set(shared.providers.get(provider, ()))
        for key in limits:
            if isinstance(key, tuple):
                kind, identifier = key
                groups.update((shared.agents if kind == "agent" else shared.endpoints).get(identifier, ()))
        if workspace is not None:
            for key in limits:
                if isinstance(key, tuple) and key[0] == "agent":
                    profile = self.config.agents[key[1]].acp_profile
                    if profile is not None:
                        identity = hashlib.sha256(os.fsencode(Path(profile.home).resolve())).hexdigest()
                        resources[f"profile:{identity}"] = 1
        resources.update({f"group:{name}": shared.group_limits[name] for name in groups})
        started = time.monotonic()
        try:
            grant = await scheduler.acquire(
                resources,
                workspace=workspace,
                write=write,
                paths=paths,
                queue_timeout_seconds=self.config.job_queue_timeout_seconds,
            )
        finally:
            observations = _queue_observations.get()
            if observations is not None:
                observations.append((time.monotonic() - started) * 1000)
        self._active["total"] += 1
        with watch_workers() as cleanup:
            try:
                yield
            finally:
                self._active["total"] -= 1
                if cleanup.pending:
                    grant.quarantine()
                else:
                    grant.release(cleanup_confirmed=True)

    async def execute(self, operation: str, arguments: OperationArguments) -> dict[str, Any]:
        """Record attempts, including denied requests, without persisting user-supplied payloads."""
        if operation not in {"ask", "delegate"}:
            raise BackendError("unknown_operation")
        if self._closed:
            raise BackendError("service_closed")
        if operation == "delegate":
            return await self._execute_routed(cast(OperationArguments, apply_template(arguments, self.templates)))
        return await self._execute_once(operation, arguments)

    async def _execute_once(self, operation: str, arguments: OperationArguments) -> dict[str, Any]:
        token = _queue_observations.set([] if self._scheduler is not None else None)
        try:
            with capture_timeouts() as diagnostics:
                return await self._execute(operation, arguments, diagnostics)
        finally:
            _queue_observations.reset(token)

    def routing_pool(self, difficulty: str = "normal", *, confidential: bool = False, allow_external: bool = False,
                     exclude: tuple[str, ...] = ()) -> list[str]:
        """Agents that agent="auto" may use for a package of this difficulty ("reserve": only reserve agents)."""
        tiers = {"normal": ("standard", "strong"), "hard": ("strong",), "reserve": ("reserve",)}[difficulty]
        return [
            key
            for key, agent in self.config.agents.items()
            if agent.enabled
            and agent.routing in tiers
            and "delegate" in agent.allowed_tasks
            and (agent.locality == "local" or (not confidential and (allow_external or agent.external_approved)))
            and key not in exclude
        ]

    def _route_score(self, key: str, difficulty: str) -> tuple[int, float]:
        agent = self.config.agents[key]
        observed = self.agent_observations.get().get(key) if self.config.agents else None
        rate = observed.get("median_lines_per_min") if observed else None
        # Normal packages go to standard workers first so strong workers stay free for hard ones and fallbacks.
        tier = 1 if difficulty == "hard" or agent.routing == "standard" else 0
        return (tier, float(rate or 0.0))

    def _condition(self) -> asyncio.Condition:
        if self._route_changed is None:
            self._route_changed = asyncio.Condition()
        return self._route_changed

    async def _claim_route(self, candidates: list[str], difficulty: str) -> str:
        """Wait for the first free slot among candidates; the fastest free worker wins (work stealing)."""
        condition = self._condition()
        async with condition:
            while True:
                free = [key for key in candidates if self._route_load[key] < self.config.agents[key].max_parallel]
                if free:
                    choice = max(free, key=lambda key: self._route_score(key, difficulty))
                    self._route_load[choice] += 1
                    return choice
                await condition.wait()

    async def _release_route(self, key: str) -> None:
        condition = self._condition()
        async with condition:
            self._route_load[key] -= 1
            condition.notify_all()

    async def _run_tracked(self, key: str, args: OperationArguments, claimed: bool) -> dict[str, Any]:
        if not claimed:
            condition = self._condition()
            async with condition:
                self._route_load[key] += 1
        try:
            return await self._execute_once("delegate", {**args, "agent": key})
        finally:
            await self._release_route(key)

    async def _execute_routed(self, arguments: OperationArguments) -> dict[str, Any]:
        token = _left_behind.set([])
        try:
            with one_package():
                return await self._route(arguments)
        finally:
            _left_behind.reset(token)

    async def _route(self, arguments: OperationArguments) -> dict[str, Any]:
        args = cast(OperationArguments, {k: v for k, v in arguments.items() if k not in {"difficulty", "fallback_agent"}})
        difficulty = str(arguments.get("difficulty", "normal"))
        fallback = arguments.get("fallback_agent")
        requested = args.get("agent")
        confidential = bool(args.get("confidential", False))
        allow_external = bool(args.get("allow_external", False))
        auto = requested == AUTO_AGENT
        if auto:
            if args.get("session_handle") is not None or args.get("model") is not None:
                return await self._execute_once("delegate", args)  # recorded as agent_unavailable
            candidates = self.routing_pool(difficulty, confidential=confidential, allow_external=allow_external)
            if not candidates:
                return await self._execute_once("delegate", args)  # recorded as agent_unavailable
            key = await self._claim_route(candidates, difficulty)
            first = await self._run_tracked(key, args, claimed=True)
        elif isinstance(requested, str) and requested in self.config.agents:
            key = requested
            first = await self._run_tracked(key, args, claimed=False)
        else:
            return await self._execute_once("delegate", args)
        if auto:
            first["routed_agent"] = key
        result = first
        tried = [key]
        claimed = False
        escalations = 0
        next_args = args
        # Escalate a failed package at most twice: standard -> strong -> reserve (or to an explicit fallback_agent).
        while True:
            error = result.get("error", {}).get("code") if not result.get("ok") else None
            verification = result.get("verification")
            check: dict[str, Any] = verification if isinstance(verification, dict) else {}
            failed_check = _worker_can_fix(check)
            if (result.get("ok") and not failed_check) or error in _NO_FALLBACK:
                return result
            if error not in _NEVER_STARTED and escalations >= _MAX_ESCALATIONS:
                return result
            target: str | None = None
            if len(tried) == 1 and isinstance(fallback, str) and fallback in self.config.agents and fallback != key:
                target, claimed = fallback, False
            elif auto:
                tier = {"standard": "hard", "strong": "reserve", "reserve": "reserve"}.get(
                    self.config.agents[tried[-1]].routing
                )
                pool = self.routing_pool(
                    tier, confidential=confidential, allow_external=allow_external, exclude=tuple(tried)
                ) if tier else []
                if not pool and tier == "hard":
                    tier = "reserve"
                    pool = self.routing_pool(
                        tier, confidential=confidential, allow_external=allow_external, exclude=tuple(tried)
                    )
                if pool:
                    target, claimed = await self._claim_route(pool, "hard"), True
            if target is None:
                return result
            # A worker that never started did no work: pass on the previous outcome, and do not count the attempt
            # as an escalation.
            if error not in _NEVER_STARTED:
                escalations += 1
                hangs = check.get("status") == "timed_out"
                outcome = "its acceptance check " + ("never finished" if hangs else "failed")
                if error:
                    outcome = f"failed with {error}"
                if failed_check and check.get("output_tail"):
                    outcome += "; the check printed this until it was stopped:\n" if hangs else " with this output:\n"
                    outcome += str(check["output_tail"])[-1500:]
                next_args = cast(
                    OperationArguments,
                    {**args, "prompt": _FALLBACK_PREFIX.format(outcome=outcome) + args.get("prompt", "")},
                )
                next_args.pop("session_handle", None)
                next_args.pop("model", None)
            previous = {"agent": tried[-1], "task_id": result.get("task_id"), "error": error,
                        "verification": verification.get("status") if isinstance(verification, dict) else None}
            if error and result["error"].get("detail"):
                previous["detail"] = result["error"]["detail"]
            chain = [*result.get("fallback_chain", []), previous]
            result = await self._run_tracked(target, next_args, claimed=claimed)
            result["fallback_from"] = previous
            result["fallback_chain"] = chain
            # Name the worker that produced this result, also when the caller chose the first agent explicitly.
            result["routed_agent"] = target
            tried.append(target)

    async def _execute(
        self, operation: str, arguments: OperationArguments, diagnostics: TimeoutCapture
    ) -> dict[str, Any]:
        args = arguments.copy()
        model_key = args.get("model")
        agent_key = args.get("agent")
        agent = self.config.agents.get(agent_key) if agent_key is not None else None
        if operation == "delegate" and model_key is None and agent and len(agent.models) == 1:
            model_key = agent.models[0]
            args["model"] = model_key
        model = self.config.models.get(model_key) if model_key is not None else None
        backend: str = agent.backend if operation == "delegate" and agent else "unresolved"
        if operation == "ask" and model:
            backend = self.config.providers[model.provider].protocol
        record = self.telemetry.start_task(
            backend=backend,
            model=model_key if model else None,
            model_version=model.version if model else None,
            owner_id=self._owner_id,
            agent_id=agent_key if operation == "delegate" and agent and agent.enabled else None,
        )
        handle_in = args.get("session_handle")
        workflow_id = self._handle_workflow.get(handle_in, record.task_id) if isinstance(handle_in, str) else None
        if workflow_id is not None and workflow_id != record.task_id:
            self._workflow_overrides[record.task_id] = workflow_id
            while len(self._workflow_overrides) > 4 * _SESSION_LIMIT:
                self._workflow_overrides.popitem(last=False)
        metrics = None
        agent_version = None
        status = "failed"
        error = None
        error_class = None
        capability_match: dict[str, Any] = {}
        changes_out: dict[str, Any] = {}
        verification_out: dict[str, Any] = {}
        verification_metrics: dict[str, Any] = {}
        peer_review_out: dict[str, Any] = {}
        session_handle = None
        try:
            if any(
                os.environ.get(key, "0") != "0"
                for key in ("FRONTIEREASE_DELEGATION_DEPTH", "INFERSPLICE_DELEGATION_DEPTH")
            ):
                raise BackendError("recursive_delegation")
            confidential = bool(args.pop("confidential", False))
            if confidential:
                args["allow_external"] = False
            if operation == "ask":
                if model is None or model.endpoint is None or model_key is None:
                    raise BackendError("unknown_model" if model is None else "unsupported_protocol")
                if "ask" not in model.allowed_tasks:
                    raise BackendError("task_not_allowed")
                endpoint = self.config.endpoints[model.endpoint]
                if not endpoint.enabled:
                    raise BackendError("endpoint_disabled")
                if endpoint.locality != "local" and not args.get("allow_external", False):
                    raise BackendError("external_denied")
                self._check_capabilities(args, operation, model, capability_match)
                async with self._admit({("endpoint", model.endpoint): endpoint.max_parallel}, provider=model.provider):
                    streaming = {"stream": True} if args.get("stream", False) else {}
                    ask_result = await api.ask(
                        self.config,
                        model_key,
                        args["prompt"],
                        allow_external=args.get("allow_external", False),
                        **streaming,
                    )
                metrics = TaskMetrics(**ask_result.get("metrics", {}))
                output = ask_result["result"]
            else:
                with capture_tool_trace(record.task_id):
                    result, session_handle = await self._delegate(
                        args,
                        agent,
                        model,
                        capability_match,
                        changes_out=changes_out,
                        verification_out=verification_out,
                        verification_metrics=verification_metrics,
                        peer_review_out=peer_review_out,
                        confidential=confidential,
                    )
                output = result.text
                agent_version = result.agent_version
                metrics = TaskMetrics(**result.metrics)
            status = "completed"
            response: dict[str, Any] = {"ok": True, "result": output}
        except asyncio.CancelledError:
            status, error = "cancelled", "cancelled"
            raise
        except (BackendError, TimeoutError) as exc:
            error = exc.code if isinstance(exc, BackendError) else "task_timeout"
            if isinstance(exc, BackendError) and exc.metrics is not None:
                metrics = exc.metrics
            if isinstance(exc, BackendError):
                agent_version = exc.agent_version
                if exc.failure_source is not None:
                    error_class = {
                        "tool_event": "cli_tool_error",
                        "error_event": "cli_error_event",
                        "exit_status": "cli_exit_error",
                        "protocol": "cli_protocol_error",
                    }[exc.failure_source]
            if error in {
                "timeout",
                "timed_out",
                "backend_timeout",
                "connect_timeout",
                "read_timeout",
                "inactivity_timeout",
                "initialization_timeout",
                "task_timeout",
                "queue_timeout",
            }:
                status = "timed_out"
            response = {"ok": False, "error": {"code": error}}
            if isinstance(exc, BackendError) and exc.failure_source is not None:
                response["error"]["source"] = exc.failure_source
            if isinstance(exc, BackendError) and exc.detail:
                response["error"]["detail"] = exc.detail
        except Exception:
            error = "internal_error"
            response = {"ok": False, "error": {"code": error}}
        finally:
            observations = _queue_observations.get()
            if observations:
                metrics = replace(metrics or TaskMetrics(), queue_ms=sum(observations))
            if changes_out and changes_out.get("files") is not None:
                files_changed = changes_out.get("total_files")
                lines_added = changes_out.get("lines_added")
                lines_removed = changes_out.get("lines_removed")
                if files_changed is not None or lines_added is not None or lines_removed is not None:
                    metrics = replace(
                        metrics or TaskMetrics(),
                        files_changed=files_changed,
                        lines_added=lines_added,
                        lines_removed=lines_removed,
                    )
            if verification_out:
                metrics = replace(
                    metrics or TaskMetrics(),
                    verification_status=verification_out.get("status"),
                    verification_command=verification_out.get("command"),
                    verification_ms=verification_metrics.get("verification_ms"),
                    repair_attempts=verification_metrics.get("repair_attempts"),
                )
            final = self.telemetry.finish_task(
                record.task_id,
                status=status,
                error_class=error_class or error,
                metrics=metrics,
                agent_version=agent_version,
                diagnostics=diagnostics,
            )
            if status == "cancelled":  # the normal path below is skipped while cancellation propagates
                self._auto_evaluate(final.root_task_id)
        if capability_match:
            response["capability_match"] = capability_match
        if changes_out:
            response["changes"] = changes_out
        if operation == "delegate" and not arguments.get("write", False):
            response["read_only"] = True
        if verification_out:
            response["verification"] = verification_out
        if peer_review_out:
            response["peer_review"] = peer_review_out
        if session_handle is not None:
            response["session_handle"] = session_handle
            self._handle_workflow[session_handle] = workflow_id or record.task_id
            while len(self._handle_workflow) > _SESSION_LIMIT:
                self._handle_workflow.popitem(last=False)
        self._auto_evaluate(final.root_task_id)
        return {
            **response,
            "task_id": record.task_id,
            "backend": final.backend,
            "agent_version": final.agent_version,
            "delegation_depth": final.delegation_depth,
            "metrics": final.to_dict()["metrics"],
        }

    async def _delegate(
        self,
        args: OperationArguments,
        agent: AgentConfig | None,
        model: ModelConfig | None,
        capability_match: dict[str, Any],
        *,
        changes_out: dict[str, Any] | None = None,
        verification_out: dict[str, Any] | None = None,
        verification_metrics: dict[str, Any] | None = None,
        peer_review_out: dict[str, Any] | None = None,
        confidential: bool = False,
    ) -> tuple[cli.AgentResult, str | None]:
        if not agent or not agent.enabled:
            raise BackendError("agent_unavailable")
        workspace = cli.validate_workspace(args["workspace"], tuple(Path(p) for p in self.config.workspaces))
        args["workspace"] = str(workspace)
        write = args.get("write", False)
        if write and not self.config.allow_write:
            raise BackendError("permission_denied")
        allow_external = args.get("allow_external", False) or (agent.external_approved and not confidential)
        if agent.locality != "local" and not allow_external:
            raise BackendError("external_denied")
        if args.get("model") is not None and (not model or args["model"] not in agent.models):
            raise BackendError("model_not_allowed")
        if model is None:
            raise BackendError("model_required")
        if "delegate" not in model.allowed_tasks or "delegate" not in agent.allowed_tasks:
            raise BackendError("task_not_allowed")
        limits: dict[str | tuple[str, str], int] = {("agent", args["agent"]): agent.max_parallel}
        timeout = min(self.config.timeout_seconds, agent.timeout_seconds)
        endpoint = None
        if AGENT_ROUTES[agent.backend].uses_model_endpoint:
            if model.endpoint is None:
                raise BackendError("model_required")
            limits[("endpoint", model.endpoint)] = self.config.endpoints[model.endpoint].max_parallel
            endpoint = resolve_endpoint(self.config, args["model"], allow_external=allow_external)
            timeout = min(timeout, endpoint.timeout_seconds)
        self._check_capabilities(args, "delegate", model, capability_match, agent)
        contract_enabled = (
            self.config.worker_report_contract
            if agent.worker_report_contract is None
            else agent.worker_report_contract
        )
        if args.get("template") is not None and not write:
            # A read-only template's answer is the deliverable; a CHANGED/CHECKS block would replace it.
            contract_enabled = False
        if args.get("template") is not None:
            prompt = render_template(
                args, self.templates, contract=_WORKER_REPORT_CONTRACT_BODY if contract_enabled else None
            )
        else:
            prompt = _with_report_contract(args["prompt"], enabled=contract_enabled)
        if len(prompt.encode("utf-8")) > cli.MAX_PROMPT_BYTES:
            raise BackendError("prompt_too_large")
        verify_req = (
            validate_verification(args["verify"], self.config, workspace)
            if args.get("verify") is not None
            else None
        )
        paths = self._package_files(args, workspace, write)
        # A call's peer_review overrides the agent profile; the profile turns it on for every write package.
        peer_review_enabled = bool(args["peer_review"]) if "peer_review" in args else agent.peer_review
        async with self._admit(limits, workspace, write, provider=model.provider, paths=paths):
            # Not before the queue: the caller may still work on its tests while the package waits.
            given = self._given_tests(args, verify_req, workspace)
            native = agent.native_continuation
            scope = self._session_scope(args, agent, model, endpoint)
            continuation = self._claim_session(args, agent, model, scope=scope)
            resume_session_id = continuation.session_id if continuation is not None else None
            data_directory = None
            if native:
                data_directory = continuation.data_directory if continuation is not None else self._new_native_state()
                if data_directory is None or data_directory not in self._native_states:
                    raise BackendError("unknown_session_handle")
                tracking = current_cleanup()
                assert tracking is not None
                self._native_states[data_directory] = tracking
                self._native_inflight.add(data_directory)
            started = time.perf_counter()
            # Report of the last acceptance check, as the caller will see it.
            checked: dict[str, Any] = verification_out if verification_out is not None else {}
            before_snapshot = await _safe_snapshot(workspace) if write else None
            earlier = continuation.earlier if continuation is not None else next(iter(_left_behind.get() or ()), None)
            # A pi worker with a shell can modify or delete any file through bash, so it always writes in a
            # private copy: neither the profile default nor isolate: false may share the real workspace.
            # Unfinished work stays in a private copy as well.
            isolate = (
                (
                    bool(args.get("isolate", self.config.workspace_isolation == "copy"))
                    or agent.pi_shell
                    or (earlier is not None and bool(earlier.changes))
                )
                and write
                and changes_out is not None
            )
            copy: IsolatedCopy | None = None
            lost: tuple[str, ...] = ()
            if isolate:
                if before_snapshot is None or before_snapshot.files is None:
                    raise BackendError("isolation_failed")
                await asyncio.to_thread(_discard_stale_copies, workspace)
                try:
                    if earlier is None:
                        copy = await asyncio.to_thread(create_copy, workspace, uuid.uuid4().hex)
                    else:
                        copy, lost = await asyncio.to_thread(continue_copy, workspace, uuid.uuid4().hex, earlier)
                except IsolationError as exc:
                    raise BackendError(exc.code) from None
            work_dir = copy.path if copy is not None else workspace
            # More than the workspace if this worker takes over unfinished work.
            at_start = await _safe_snapshot(work_dir) if earlier is not None and copy is not None else before_snapshot
            succeeded = False
            handle: str | None = None
            acceptance = (
                Acceptance(
                    verify_req,
                    workspace,
                    work_dir,
                    before_snapshot,
                    own=tuple(split_values(self._package_tests(args, "tests") or "")),
                    given=given,
                    paths=paths,
                )
                if verify_req is not None
                else None
            )

            async def _invoke_worker(
                worker_prompt: str, resume_id: str | None, worker_write: bool = write, limit: float = timeout
            ) -> cli.AgentResult:
                options: dict[str, Any] = {}
                if data_directory is not None:
                    options["opencode_data_directory"] = data_directory
                if resume_id is not None or data_directory is not None:
                    options["resume_session_id"] = resume_id
                if agent.backend == "pi" and acceptance is not None and acceptance.baseline.excused:
                    options["known_failures"] = acceptance.baseline.excused
                run = cli.run_agent(
                    agent, worker_prompt, work_dir, worker_write, model, limit, endpoint=endpoint, **options
                )
                if agent.backend == "acp":
                    worker_result = await run
                else:
                    async with asyncio.timeout(limit):
                        worker_result = await run
                if data_directory is not None:
                    if self._native_states[data_directory].pending:
                        raise BackendError("cli_cleanup_timeout")
                    if self._closed:
                        raise BackendError("service_closed")
                return worker_result

            async def _turn(text: str, session: str | None, limit: float) -> cli.AgentResult:
                """One turn of the worker, continued once if a reply was cut at the output limit.

                The session keeps the work done so far, so the worker writes the rest in smaller parts. The limit is
                for both, and the usage of the first part counts whatever becomes of the second.
                """
                began = time.perf_counter()
                try:
                    return await _invoke_worker(text, session, limit=limit)
                except BackendError as exc:
                    left = limit - (time.perf_counter() - began)
                    resumable = exc.session_id is not None and supports_session_continuation(agent)
                    if exc.code != "output_limit" or not resumable or left <= 0:
                        raise
                    cut = exc
                used = _known_metrics(cut.metrics)
                again = _with_report_contract(OUTPUT_LIMIT_CONTINUATION, enabled=contract_enabled)
                began = time.perf_counter()
                try:
                    rest = await _invoke_worker(again, cut.session_id, limit=left)
                except (TimeoutError, BackendError) as exc:
                    raise _failed_turn(exc, time.perf_counter() - began, used) from None
                return replace(rest, metrics=_merge_agent_metrics(used, rest.metrics))

            async def _check() -> None:
                """Run the acceptance check. The caller sees the last report and the time of all of them."""
                assert acceptance is not None
                report = await acceptance.run()
                checked.clear()
                checked.update(report)
                if verification_metrics is not None:
                    spent = verification_metrics.get("verification_ms", 0.0) + report["duration_ms"]
                    verification_metrics["verification_ms"] = round(spent, 3)
                    verification_metrics.setdefault("repair_attempts", 0)

            async def _finished_anyway(failure: BackendError) -> cli.AgentResult | None:
                """The result of a worker that was stopped before it could report, if the check proves its work.

                The check runs after most other failures as well: the caller and the next worker should know whether
                the files left behind already pass.
                """
                code = _failure_code(failure)
                if acceptance is None or not write or code in _NO_VERIFY_AFTER_FAILURE:
                    return None
                left_behind = await _safe_snapshot(work_dir)
                if at_start is not None and left_behind is not None:
                    if diff_workspace_changes(at_start, left_behind).files == ():
                        return None  # nothing changed, nothing to check
                await _check()
                if code not in _STOPPED_EARLY or checked["status"] != "passed":
                    return None
                missing = _missing_files(workspace, work_dir, paths, before_snapshot)
                if missing:
                    checked["missing_files"] = missing
                    return None
                if not await acceptance.shows_work():
                    checked["status"] = "inconclusive"
                    return None
                # The worker did not get to report, but its work meets the caller's criterion: deliver it and say so.
                if code == "task_timeout":
                    record_timeout("task", "task", timeout)
                checked["worker_stopped"] = code
                if peer_review_enabled and peer_review_out is not None:
                    peer_review_out["status"] = "skipped"  # no session is left that could fix anything
                return cli.AgentResult(
                    _STOPPED_REPORT.format(code=code), failure.agent_version, _known_metrics(failure.metrics)
                )

            try:
                notes = [_lost_note(lost)]
                if acceptance is not None and write:
                    await acceptance.prepare(
                        continued=continuation is not None,
                        failed_before=earlier.failed_before if earlier is not None else frozenset(),
                    )
                    notes.append(acceptance.note)
                    started = time.perf_counter()
                noted = "\n\n".join([prompt, *filter(None, notes)])
                if len(noted.encode("utf-8")) <= cli.MAX_PROMPT_BYTES:
                    prompt = noted
                try:
                    result = await _turn(prompt, resume_session_id, timeout)
                except (TimeoutError, BackendError) as exc:
                    failure = _failed_turn(exc, time.perf_counter() - started)
                    finished = await _finished_anyway(failure)
                    if finished is None:
                        raise failure from None
                    succeeded = True
                    return finished, None
                time_left = timeout - (time.perf_counter() - started)
                handle = self._remember_session(
                    result.session_id, args, agent, model, data_directory=data_directory, scope=scope
                )
                if verify_req is not None and acceptance is not None:
                    await _check()
                    if (
                        _worker_can_fix(checked)
                        and write
                        and verify_req.repair_attempts
                        and handle is not None  # the worker can continue its session
                        and time_left > 0
                    ):
                        # The worker still knows its work; anybody else would have to read all of it first. A failed
                        # turn can change the conversation, so there is only a new handle after a good one.
                        self._sessions.pop(handle, None)
                        handle = None
                        if verification_metrics is not None:
                            verification_metrics["repair_attempts"] = 1
                        repair_prompt = build_repair_prompt(verify_req, checked)
                        if acceptance.note:
                            repair_prompt += "\n" + acceptance.note
                        repair_prompt = _with_report_contract(repair_prompt, enabled=contract_enabled)
                        repair_started = time.perf_counter()
                        try:
                            repaired = await _turn(repair_prompt, result.session_id, time_left)
                        except (TimeoutError, BackendError) as exc:
                            failure = _failed_turn(exc, time.perf_counter() - repair_started, result.metrics)
                            finished = await _finished_anyway(failure)
                            if finished is not None:
                                succeeded = True
                                return finished, None
                            if failure.code == "service_closed" or checked["status"] not in _REJECTED:
                                raise failure from None
                            # Only the extra turn went wrong: the first one stands, with its failed check.
                            checked["repair_error"] = _failure_code(failure)
                            if checked["repair_error"] == "task_timeout":
                                record_timeout("task", "task", timeout)
                            result = replace(result, metrics=_known_metrics(failure.metrics))
                        else:
                            result = replace(repaired, metrics=_merge_agent_metrics(result.metrics, repaired.metrics))
                            handle = self._remember_session(
                                result.session_id, args, agent, model, data_directory=data_directory, scope=scope
                            )
                            await _check()
                if peer_review_enabled and (
                    verify_req is None or checked.get("status") in _GOOD_ENOUGH
                ):
                    # A fresh read-only session of the same agent reviews the changes against the spec once
                    # before the package returns; only counts reach the caller, never the review transcript.
                    peer: dict[str, Any] = {}
                    review_files: list[str] = []
                    if write and supports_session_continuation(agent) and result.session_id is not None:
                        after_review = await _safe_snapshot(work_dir)
                        if (
                            before_snapshot is not None
                            and after_review is not None
                            and after_review.files is not None
                        ):
                            reviewed = diff_workspace_changes(before_snapshot, after_review)
                            if reviewed.files is not None:
                                review_files = [
                                    item.path
                                    for item in reviewed.files
                                    if in_scope(workspace, item.path, paths)
                                ][:MAX_REVIEW_FILES]
                    if not review_files:
                        peer["status"] = "skipped"
                    else:
                        review_vars: dict[str, str] = {"files": ",".join(review_files), "notes": _PEER_REVIEW_NOTES}
                        used_template = self.templates.get(args["template"]) if "template" in args else None
                        if used_template is not None and "spec" in used_template.variables:
                            spec_value = (args.get("vars") or {}).get("spec")
                            if isinstance(spec_value, str) and spec_value.strip():
                                review_vars["spec"] = spec_value
                        review_prompt = render_template(
                            {"template": "review", "vars": review_vars}, self.templates
                        )
                        try:
                            review = await _invoke_worker(review_prompt, None, False)
                        except (BackendError, TimeoutError):
                            # A failing review run must not fail the package: keep the original result.
                            peer["status"] = "review_failed"
                        else:
                            result = replace(result, metrics=_merge_agent_metrics(result.metrics, review.metrics))
                            defects, left_out = _review_defects(review.text)
                            if defects:
                                fix_prompt = _with_report_contract(
                                    "\n".join(defects) + "\n\n" + _PEER_REVIEW_FIX, enabled=contract_enabled
                                )
                                peer.update(status="fixed", defects=len(defects))
                                if left_out:
                                    peer["defects_left_out"] = left_out  # the worker did not hear of them
                                fix_started = time.perf_counter()
                                try:
                                    fix = await _invoke_worker(fix_prompt, result.session_id, write)
                                except (TimeoutError, BackendError) as exc:
                                    failure = _failed_turn(exc, time.perf_counter() - fix_started, result.metrics)
                                    if failure.code == "service_closed":
                                        raise failure from None
                                    # The package was finished before this turn; the check says whether it still is.
                                    peer["status"] = "fix_failed"
                                    result = replace(result, metrics=_known_metrics(failure.metrics))
                                    if handle is not None:
                                        self._sessions.pop(handle, None)
                                        handle = None
                                else:
                                    result = replace(
                                        result, metrics=_merge_agent_metrics(result.metrics, fix.metrics)
                                    )
                                if acceptance is not None:
                                    # The fix turn may have broken the accepted work: check it again, like the
                                    # repair path does, and let a failed re-check mark the fix as failed.
                                    await _check()
                                    if checked["status"] not in _GOOD_ENOUGH:
                                        peer["status"] = "fix_failed"
                            else:
                                peer.update(status="clean", defects=0)
                    if peer_review_out is not None:
                        peer_review_out.update(peer)
                succeeded = verify_req is None or (
                    checked["status"] in _GOOD_ENOUGH and checked.get("accept", "passed") in _GOOD_ENOUGH
                )
                return result, handle
            except (TimeoutError, BackendError) as exc:
                if isinstance(exc, BackendError) and exc.code not in _DEADLINE_ERRORS:
                    raise
                record_timeout("task", "task", timeout)
                raise BackendError(
                    "task_timeout",
                    metrics=(
                        exc.metrics
                        if isinstance(exc, BackendError) and exc.metrics is not None
                        else TaskMetrics(backend_roundtrip_ms=(time.perf_counter() - started) * 1000)
                    ),
                ) from None
            finally:
                if given is not None:
                    given.restore(work_dir)  # also after a run without a check: the workspace may be shared
                if before_snapshot is not None and changes_out is not None:
                    after_snapshot = await _safe_snapshot(work_dir)
                    if after_snapshot is not None:
                        change_set = diff_workspace_changes(before_snapshot, after_snapshot)
                        if copy is not None and change_set.files is not None:
                            isolation = await self._finish_copy(
                                copy, before_snapshot, change_set.files, paths, apply=succeeded
                            )
                            changes_out["isolation"] = isolation
                            self._remember_work(
                                handle,
                                copy,
                                before_snapshot,
                                change_set.files if "kept" in isolation else (),
                                failed_before=acceptance.baseline.failed if acceptance is not None else frozenset(),
                            )
                        elif self.config.workspace_group_writable and change_set.files:
                            await asyncio.to_thread(_make_group_writable, workspace, change_set.files)
                        outside: list[str] = []
                        if paths is not None and change_set.files is not None:
                            # Concurrent packages share the workspace: report only this package's paths
                            # as its changes, and name the rest without attributing them.
                            inside = tuple(item for item in change_set.files if in_scope(workspace, item.path, paths))
                            outside = sorted(item.path for item in change_set.files if item not in inside)
                            change_set = replace(change_set, files=inside, total_files=len(inside))
                        changes_out.update(change_set.to_dict())
                        if outside:
                            changes_out["outside_paths"] = outside[:MAX_OUTSIDE_PATHS]
                            if len(outside) > MAX_OUTSIDE_PATHS:
                                changes_out["outside_paths_total"] = len(outside)
                if copy is not None and "isolation" not in (changes_out or {}):
                    # No usable change listing: keep nothing half-applied, drop the copy.
                    await asyncio.to_thread(remove_copy, copy)
                if data_directory is not None:
                    self._native_inflight.discard(data_directory)
                    if not any(item.data_directory == data_directory for item in self._sessions.values()):
                        self._discard_native_state(data_directory)

    def _remember_work(
        self,
        handle: str | None,
        copy: IsolatedCopy,
        before: Any,
        left: tuple[Any, ...],
        *,
        failed_before: frozenset[str],
    ) -> None:
        """Keep what stayed in a private copy at hand for the next turn of the session or the next worker."""
        base = {item.path: before.files[item.path].sha256 for item in left if item.path in before.files}
        work = EarlierWork(copy, left, base, failed_before)
        if handle is not None and handle in self._sessions:
            self._sessions[handle] = replace(self._sessions[handle], earlier=work)
        next_worker = _left_behind.get()
        if next_worker is not None:
            next_worker[:] = [work]

    async def _finish_copy(
        self,
        copy: IsolatedCopy,
        before: Any,
        files: tuple[Any, ...],
        paths: tuple[Path, ...] | None,
        *,
        apply: bool,
    ) -> dict[str, Any]:
        """Apply a finished isolated job to the workspace, or keep its copy for inspection."""
        relative = copy.path.relative_to(copy.workspace).as_posix()
        if not apply:
            # Failed or unchecked work stays out of the shared workspace; the copy remains for the caller.
            return {"mode": "copy", "applied": [], "conflicts": [], "skipped": [], "kept": relative}
        workspace = copy.workspace
        base = {path: entry.sha256 for path, entry in (before.files or {}).items()}
        result = await asyncio.to_thread(
            apply_changes,
            copy,
            files,
            base,
            allowed=lambda path: in_scope(workspace, path, paths),
            deletion_allowed=lambda path: may_delete(workspace, path, paths),
        )
        report: dict[str, Any] = {"mode": "copy", **result.to_dict()}
        if result.deletions_not_applied:
            report["deletions_not_applied"] = list(result.deletions_not_applied[:MAX_UNAPPLIED_DELETIONS])
            if len(result.deletions_not_applied) > MAX_UNAPPLIED_DELETIONS:
                report["deletions_not_applied_total"] = len(result.deletions_not_applied)
        if self.config.workspace_group_writable and result.applied:
            applied = set(result.applied)
            await asyncio.to_thread(
                _make_group_writable, workspace, [item for item in files if item.path in applied]
            )
        if result.conflicts:
            report["kept"] = relative
        else:
            await asyncio.to_thread(remove_copy, copy)
        return report

    def _session_scope(
        self, args: OperationArguments, agent: AgentConfig, model: ModelConfig, endpoint: ResolvedEndpoint | None = None
    ) -> str:
        data = {
            "agent_id": args["agent"],
            "model_id": args["model"],
            "workspace": args["workspace"],
            "write": args.get("write", False),
            "agent": agent.model_dump(mode="json"),
            "model": model.model_dump(mode="json"),
            "provider": self.config.providers[model.provider].model_dump(mode="json"),
        }
        if agent.native_continuation:
            data["endpoint"] = self.config.endpoints[model.endpoint].model_dump(mode="json") if model.endpoint else None
            data["resolved_endpoint"] = asdict(endpoint) if endpoint is not None else None
            data["resolved_model"] = resolve_model_name(model)
        return hashlib.sha256(json.dumps(data, sort_keys=True, default=str).encode("utf-8")).hexdigest()

    def _discard_native_state(self, directory: Path) -> None:
        tracking = self._native_states.get(directory)
        if tracking is None or tracking.pending or directory in self._native_inflight:
            return
        try:
            shutil.rmtree(directory)
        except FileNotFoundError:
            pass
        except OSError:
            # Keep failed deletion bounded and unavailable for continuation.
            return
        del self._native_states[directory]

    def _new_native_state(self) -> Path:
        self._prune_sessions()
        while len(self._native_states) >= _SESSION_LIMIT:
            oldest = next((key for key, value in self._sessions.items() if value.data_directory is not None), None)
            if oldest is None:
                raise BackendError("opencode_session_capacity")
            previous = self._sessions.pop(oldest)
            assert previous.data_directory is not None
            self._discard_native_state(previous.data_directory)
        directory = Path(tempfile.mkdtemp(prefix="frontierease-opencode-session-"))
        self._native_states[directory] = Cleanup()
        return directory

    def _schedule_session_prune(self) -> None:
        if self._session_timer is not None:
            self._session_timer.cancel()
            self._session_timer = None
        expiries = [item.expires_at for item in self._sessions.values() if item.data_directory is not None]
        if expiries and not self._closed:
            self._session_timer = asyncio.get_running_loop().call_later(
                max(0, min(expiries) - time.monotonic()), self._prune_sessions
            )

    def _prune_sessions(self) -> None:
        now = time.monotonic()
        for handle, continuation in list(self._sessions.items()):
            if continuation.expires_at <= now:
                del self._sessions[handle]
                if continuation.data_directory is not None:
                    self._discard_native_state(continuation.data_directory)
        retained = {item.data_directory for item in self._sessions.values()}
        for directory in list(self._native_states):
            if directory not in retained:
                self._discard_native_state(directory)
        self._schedule_session_prune()

    def _claim_session(
        self, args: OperationArguments, agent: AgentConfig, model: ModelConfig, *, scope: str | None = None
    ) -> _Continuation | None:
        if "session_handle" not in args:
            return None
        native = agent.native_continuation
        if not native and (agent.backend != "acp" or not agent.acp_session_continuation):
            raise BackendError("acp_continuation_disabled")
        handle = args["session_handle"]
        if not isinstance(handle, str) or not _SESSION_HANDLE.fullmatch(handle):
            raise BackendError("invalid_session_handle")
        self._prune_sessions()
        continuation = self._sessions.get(handle)
        if continuation is None or continuation.scope != (scope or self._session_scope(args, agent, model)):
            raise BackendError("unknown_session_handle")
        # Claim before the next await. A failed or cancelled turn can change the
        # agent's conversation, so its handle is consumed rather than replayed.
        del self._sessions[handle]
        self._schedule_session_prune()
        return continuation

    def _remember_session(
        self,
        session_id: str | None,
        args: OperationArguments,
        agent: AgentConfig,
        model: ModelConfig,
        *,
        data_directory: Path | None = None,
        scope: str | None = None,
    ) -> str | None:
        native = agent.native_continuation
        if not native and (not agent.acp_session_continuation or session_id is None):
            return None
        if native and (not isinstance(session_id, str) or not cli.native_session_pattern(agent).fullmatch(session_id)):
            raise BackendError("opencode_invalid_session")
        if not isinstance(session_id, str) or not 1 <= len(session_id.encode("utf-8")) <= 4096:
            raise BackendError("acp_invalid_session")
        if any(ord(char) < 32 for char in session_id):
            raise BackendError("acp_invalid_session")
        self._prune_sessions()
        while len(self._sessions) >= _SESSION_LIMIT:
            _, previous = self._sessions.popitem(last=False)
            if previous.data_directory is not None:
                self._discard_native_state(previous.data_directory)
        handle = secrets.token_hex(24)
        self._sessions[handle] = _Continuation(
            session_id=session_id,
            scope=scope or self._session_scope(args, agent, model),
            expires_at=time.monotonic() + _SESSION_TTL_SECONDS,
            data_directory=data_directory,
        )
        self._schedule_session_prune()
        return handle
