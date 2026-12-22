"""One local stdio connection. Explicit schemas keep process controls out of the client protocol."""

import asyncio
import json
import re
import time
from importlib.metadata import version
from pathlib import Path
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager, suppress
from typing import Any, Callable, cast

from jsonschema import Draft202012Validator
from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import CallToolResult, TextContent, Tool

from .agent_observations import AgentObservation
from .capabilities import REQUIREMENTS_SCHEMA
from .config import AgentConfig
from .errors import BackendError
from .feedback import (
    ENUM_VALUES,
    FEEDBACK_DIMENSIONS,
    ISSUE_BASES,
    ISSUE_CATEGORIES,
    ISSUE_COMPONENTS,
    ISSUE_STATES,
    FeedbackDimension,
)
from .jobs import JobManager
from .templates import MAX_VALUE_CHARS, PromptTemplate, describe_templates
from .service import FeedbackArguments, IssueArguments, OperationArguments, ReviewArguments, Service

MAX_BATCH = 10
# Clients take a silent server for dead. The shortest limit in use is 60 seconds.
PROGRESS_SECONDS = 20.0

IDENTIFIER = {"type": "string", "minLength": 1, "maxLength": 128}
PROMPT = {"type": "string", "minLength": 1, "maxLength": 65536}
BOOL = {"type": "boolean", "default": False}
CAPABILITIES = {"required_capabilities": REQUIREMENTS_SCHEMA, "optional_capabilities": REQUIREMENTS_SCHEMA}
JOB_ID = {"type": "string", "pattern": "^[0-9a-f]{12}$"}
VERIFY_SCHEMA = {
    "type": "object",
    "description": "Tests that fail before the start do not count, unless vars.tests or vars.accept names them. "
    "vars.accept: test files you wrote in advance; they must pass, the worker cannot change them.",
    "properties": {
        "command": IDENTIFIER,
        "args": {
            "type": "array",
            "items": {"type": "string", "minLength": 1, "maxLength": 256},
            "maxItems": 32,
        },
        "repair_attempts": {
            "type": "integer",
            "enum": [0, 1],
            "default": 1,
            "description": "1: after a failed check the same worker gets one turn to fix it.",
        },
    },
    "required": ["command"],
    "additionalProperties": False,
}
DELEGATE_PROPERTIES = {
    "model": IDENTIFIER,
    "prompt": PROMPT,
    "workspace": {"type": "string", "minLength": 1, "maxLength": 4096},
    "write": BOOL,
    "allow_external": BOOL,
    "confidential": BOOL,
    "session_handle": {"type": "string", "pattern": "^[0-9a-f]{48}$"},
    "verify": VERIFY_SCHEMA,
    "paths": {
        "type": "array",
        "items": {"type": "string", "minLength": 1, "maxLength": 1024},
        "minItems": 1,
        "maxItems": 64,
        "description": "Write packages: workspace-relative files or directories this package changes; "
        "packages with disjoint paths run concurrently in one workspace.",
    },
    "isolate": {
        "type": "boolean",
        "description": "Write packages: work in a private copy and apply the changes afterwards to files unchanged "
        "since the start; conflicts are reported. Default from the operator profile.",
    },
    "peer_review": {
        "type": "boolean",
        "description": "Write packages: after the acceptance check, a fresh read-only session of the same agent "
        "reviews the changed files against the spec once; real defects go back to the worker once. "
        "Default from the agent profile.",
    },
    **CAPABILITIES,
}


def _tool(
    name: str, description: str, properties: dict[str, Any] | None = None, required: tuple[str, ...] = ()
) -> Tool:
    return Tool(
        name=name,
        description=description,
        inputSchema={
            "type": "object",
            "properties": properties or {},
            "required": list(required),
            "additionalProperties": False,
        },
    )


_DELEGATION_TOOLS = {"delegate", "delegate_async", "delegate_blocking"}
_DESCRIPTION_LIMIT = 600
# Only the first few workers fit into that, so the ones for normal packages come first and those with a quota last.
_LISTING_ORDER = ("standard", "strong", "off", "reserve")
_REVIEW_ENUM_DIMENSIONS: tuple[FeedbackDimension, ...] = (
    "caller_evaluation",
    "requirement_completeness",
    "independent_tests",
    "corrective_actor",
    "final_quality",
)
_REVIEW_COUNT_DIMENSIONS = ("retries", "rework")


def _make_tools(
    agent_ids: list[str],
    verification_ids: list[str] | None = None,
    *,
    routing: bool = False,
    templates: Mapping[str, PromptTemplate] | None = None,
    wait_seconds: float = 600,
) -> list[Tool]:
    wait_timeout = {"type": "number", "minimum": 0, "maximum": 86400, "default": wait_seconds}
    agent = {**IDENTIFIER, "enum": agent_ids + (["auto"] if routing else [])} if agent_ids else IDENTIFIER.copy()
    delegate_properties: dict[str, Any] = {"agent": agent, **DELEGATE_PROPERTIES}
    if agent_ids:
        delegate_properties["fallback_agent"] = {
            **IDENTIFIER,
            "enum": agent_ids,
            "description": "Run the package once more on this agent if it fails or its check fails.",
        }
    if routing:
        delegate_properties["difficulty"] = {
            "type": "string",
            "enum": ["normal", "hard"],
            "default": "normal",
            "description": "With agent auto: hard packages go only to strong workers.",
        }
    if verification_ids:
        # Only operator-configured checks exist; listing them keeps callers from guessing command names.
        verify_properties = dict(cast("dict[str, Any]", VERIFY_SCHEMA["properties"]))
        verify_properties["command"] = {**IDENTIFIER, "enum": verification_ids}
        delegate_properties["verify"] = {**VERIFY_SCHEMA, "properties": verify_properties}
    else:
        delegate_properties.pop("verify")
    if templates:
        delegate_properties["template"] = {
            **IDENTIFIER,
            "enum": list(templates),
            "description": "Package prompt kept by the server; pass vars instead of writing prompt. A template "
            "sets write, paths and verify args from its vars. name(required;optional): "
            + describe_templates(templates),
        }
        delegate_properties["vars"] = {
            "type": "object",
            "additionalProperties": {"type": "string", "minLength": 1, "maxLength": MAX_VALUE_CHARS},
            "maxProperties": 16,
            "description": "Template values, kept short: file paths, a spec reference, and in notes only what "
            "the spec does not say.",
        }
        delegate_properties["batch"] = {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": {"type": "string", "minLength": 1, "maxLength": MAX_VALUE_CHARS},
                "maxProperties": 16,
            },
            "minItems": 1,
            "maxItems": MAX_BATCH,
            "description": "With template: start one package per vars object in a single call; every other "
            "argument applies to each. Each package uses top-level vars overridden by its own item.",
        }
    delegation_required = ("agent", "workspace") if templates else ("agent", "workspace", "prompt")
    tools = [
        _tool("list_models", "List configured model IDs, provider routes and supported agents."),
        _tool("list_providers", "List configured providers and API protocols."),
        _tool("list_agents", "List configured agents, hints, recent production observations and executable discovery."),
        _tool("health_check", "Check local server readiness without contacting model providers."),
        _tool(
            "probe_endpoint",
            "Run an explicit health and model-discovery request against one enabled endpoint.",
            {"endpoint": IDENTIFIER, "allow_external": BOOL},
            ("endpoint",),
        ),
        _tool(
            "ask",
            "Send text to a configured model without filesystem access or tools. External routes require consent.",
            {
                "model": IDENTIFIER,
                "prompt": PROMPT,
                "allow_external": BOOL,
                "confidential": BOOL,
                "stream": BOOL,
                **CAPABILITIES,
            },
            ("model", "prompt"),
        ),
        _tool(
            "delegate",
            "Run a configured coding agent in an approved workspace. Read-only unless write is explicitly enabled.",
            delegate_properties,
            delegation_required,
        ),
        _tool(
            "delegate_async",
            "Start a coding delegation and return a job ID immediately. Reuse request_id for safe retries. "
            "Wait with wait_job.",
            {**delegate_properties, "request_id": IDENTIFIER},
            delegation_required,
        ),
        _tool(
            "delegate_blocking",
            "Submit and block for a compact job result. Reuse request_id on the same connection. "
            "A caller-wait timeout leaves the job running.",
            {**delegate_properties, "request_id": IDENTIFIER, "wait_timeout_seconds": wait_timeout},
            delegation_required,
        ),
        _tool(
            "wait_job",
            "Block until one job and its cleanup finish or the caller-wait deadline expires. "
            "A timeout never cancels the job.",
            {"job_id": JOB_ID, "timeout_seconds": wait_timeout},
            ("job_id",),
        ),
        _tool(
            "wait_jobs",
            "Block until all named jobs finish or the caller-wait deadline expires. "
            "No polling. Jobs survive wait timeouts.",
            {
                "job_ids": {"type": "array", "items": JOB_ID, "minItems": 1, "maxItems": 100, "uniqueItems": True},
                "timeout_seconds": wait_timeout,
            },
            ("job_ids",),
        ),
        _tool(
            "cancel_job",
            "Cancel a background delegation. Use wait_job to await process cleanup.",
            {"job_id": JOB_ID},
            ("job_id",),
        ),
        _tool(
            "job_result",
            "Read a compact job result. Explicit verbose=true includes the retained full response. "
            "Use wait_job to await completion.",
            {"job_id": JOB_ID, "verbose": BOOL},
            ("job_id",),
        ),
    ]

    if templates:
        for tool in tools:
            if tool.name in _DELEGATION_TOOLS:
                tool.inputSchema["anyOf"] = [
                    {"required": ["prompt"]},
                    {"required": ["template", "vars"]},
                    {"required": ["template", "batch"]},
                ]
    feedback_tool = _tool(
        "report_feedback",
        "Record caller evaluation or bounded feedback for a finished local task. "
        "Independent verifier verdicts require the operator CLI.",
        {
            "task_id": {"type": "string", "pattern": "^[0-9a-f]{32}$"},
            "dimension": {"type": "string", "enum": [d for d in FEEDBACK_DIMENSIONS if d != "verifier_verdict"]},
            "value": {"type": "string", "enum": sorted({v for values in ENUM_VALUES.values() for v in values})},
            "count": {"type": "integer", "minimum": 0, "maximum": 2**63 - 1},
        },
        ("task_id", "dimension"),
    )
    feedback_tool.inputSchema["oneOf"] = [{"required": ["value"]}, {"required": ["count"]}]
    review_tool = _tool(
        "review_task",
        "Record structured quality, completeness, test, correction and rework feedback "
        "for a finished task in one call.",
        {
            "task_id": {"type": "string", "pattern": "^[0-9a-f]{32}$"},
            **{dim: {"type": "string", "enum": list(ENUM_VALUES[dim])} for dim in _REVIEW_ENUM_DIMENSIONS},
            **{dim: {"type": "integer", "minimum": 0, "maximum": 2**63 - 1} for dim in _REVIEW_COUNT_DIMENSIONS},
        },
        ("task_id",),
    )
    review_tool.inputSchema["anyOf"] = [
        {"required": [dim]} for dim in (*_REVIEW_ENUM_DIMENSIONS, *_REVIEW_COUNT_DIMENSIONS)
    ]
    return tools + [
        feedback_tool,
        review_tool,
        _tool(
            "report_issue",
            "Record a caller-reported symptom or hypothesis for a finished local task; no raw details are accepted.",
            {
                "task_id": {"type": "string", "pattern": "^[0-9a-f]{32}$"},
                "category": {"type": "string", "enum": list(ISSUE_CATEGORIES)},
                "basis": {"type": "string", "enum": list(ISSUE_BASES)},
                "state": {"type": "string", "enum": list(ISSUE_STATES), "default": "unresolved"},
                "component": {"type": "string", "enum": list(ISSUE_COMPONENTS), "default": "unknown"},
            },
            ("task_id", "category", "basis"),
        ),
    ]


def _delegate_description(
    description: str, agents: dict[str, AgentConfig], observed: dict[str, AgentObservation]
) -> str:
    entries: list[str] = []
    length = len(description) + len(" Agents: ")
    for key, agent in agents.items():
        details = []
        hint = agent.hint
        executable = Path(agent.executable).name if agent.executable else agent.backend
        if (
            hint
            and "/" not in hint
            and "\\" not in hint
            and not re.search(rf"(?<![\w.-]){re.escape(executable)}(?![\w.-])", hint, re.IGNORECASE)
        ):
            details.append(hint)
        observation = observed.get(key)
        if observation is not None:
            short = f"ok {observation['technical_success']}"
            lpm = observation.get("median_lines_per_min")
            if lpm is not None:
                short += f", ~{lpm:.0f} lines/min"
            else:
                duration = observation["median_duration_s"]
                if duration is not None:
                    short += f", Median {duration:.0f} s"
            details.append(short)
        if agent.external_approved and agent.locality != "local":
            details.append("operator-approved")
        entry = key + (" – " + ", ".join(details) if details else "")
        length += len(entry) + (2 if entries else 0)
        if length > _DESCRIPTION_LIMIT:
            break
        entries.append(entry)
    return description + (" Agents: " + "; ".join(entries) if entries else "")


INSTRUCTIONS = (
    "Delegate only large coherent packages with an acceptance check; do smaller changes yourself. "
    "Choose workers by the delegate description's hints. Use list_agents only if needed. "
    "Data policy: allow_external only for non-confidential workspaces; approved agents need none. "
    "Never use your own client or subscription for a worker. Plan packages first: the "
    "whole job as one package for a self-testing worker, else whole modules with their tests. Start "
    "them with delegate_async (agent auto; template+vars, not a prompt; with verify; several packages of one "
    "template: one batch call), then wait_jobs once "
    "(delegate_blocking if nothing is left); "
    "never poll. Verify with one deterministic check and the diff; read files only where a check "
    "fails; never redo the worker's work; no recursive delegation or blind retries. Workers may lack a shell. "
    "After substantial delegated work call review_task once."
)


def _batch_packages(arguments: dict[str, Any]) -> list[dict[str, Any]]:
    """Turn a batched delegation into one argument dict per package.

    Shared top-level ``vars`` are overridden by each item; every other argument (except ``batch``, ``paths``,
    ``request_id`` and ``wait_timeout_seconds``) is copied to each package; ``request_id`` becomes ``f"{id}:{i}"``.
    A top-level ``paths`` with ``batch`` is rejected: each package derives its own paths from its vars.
    """
    if "paths" in arguments:
        raise BackendError("invalid_arguments")
    shared = arguments.get("vars") or {}
    request_id = arguments.get("request_id")
    base = {
        key: value
        for key, value in arguments.items()
        if key not in {"batch", "vars", "paths", "request_id", "wait_timeout_seconds"}
    }
    packages: list[dict[str, Any]] = []
    for index, item in enumerate(arguments["batch"]):
        package = dict(base)
        package["vars"] = {**shared, **item}
        if request_id is not None:
            package["request_id"] = f"{request_id}:{index}"
        packages.append(package)
    return packages


@asynccontextmanager
async def _signs_of_life(server: Server[dict[str, Any], Any]) -> AsyncIterator[None]:
    """Report progress while a call runs, if the client asked for it."""
    try:
        context = server.request_context
        token = context.meta.progressToken if context.meta is not None else None
    except LookupError:
        token = None
    if token is None:
        yield
        return

    async def report() -> None:
        started = time.monotonic()
        while True:
            await asyncio.sleep(PROGRESS_SECONDS)
            passed = time.monotonic() - started
            await context.session.send_progress_notification(
                token, passed, message=f"still working ({passed / 60:.0f} min)", related_request_id=str(context.request_id)
            )

    reporter = asyncio.create_task(report())
    try:
        yield
    finally:
        # Nothing may follow the answer, and a client that is gone is no reason to fail.
        reporter.cancel()
        with suppress(asyncio.CancelledError, Exception):
            await reporter


def make_server(service: Service, *, jobs: JobManager | None = None) -> Server[dict[str, Any], Any]:
    server: Server[dict[str, Any], Any] = Server(
        "FrontierEase", version=version("frontierease"), instructions=INSTRUCTIONS
    )
    manager = jobs if jobs is not None else JobManager.for_service(service)
    readers: dict[str, Callable[[], dict[str, Any]]] = {
        "list_models": service.list_models,
        "list_agents": service.list_agents,
        "list_providers": service.list_providers,
        "health_check": service.health_check,
    }
    agents = {
        key: agent
        for key, agent in sorted(
            service.config.agents.items(), key=lambda item: (_LISTING_ORDER.index(item[1].routing), item[0])
        )
        if agent.enabled
    }
    tools = _make_tools(
        list(agents),
        sorted(service.config.verification_commands),
        routing=any(agent.routing in ("standard", "strong") for agent in agents.values()),
        templates=getattr(service, "templates", None),
        wait_seconds=min(service.config.job_wait_timeout_seconds, service.config.job_wait_limit_seconds),
    )
    validators = {tool.name: Draft202012Validator(tool.inputSchema) for tool in tools}

    async def list_tools() -> list[Tool]:
        if not agents:
            return tools
        observed = service.agent_observations.get()
        return [
            (
                tool.model_copy(update={"description": _delegate_description(tool.description or "", agents, observed)})
                if tool.name in _DELEGATION_TOOLS
                else tool
            )
            for tool in tools
        ]

    async def call_tool(name: str, arguments: dict[str, Any]) -> CallToolResult:
        async with _signs_of_life(server):
            return await answer(name, arguments)

    async def answer(name: str, arguments: dict[str, Any]) -> CallToolResult:
        # The default SDK validation error can echo a failing prompt, field or value.
        if getattr(service, "caller", "") is None:
            try:
                client = server.request_context.session.client_params
                service.caller = client.clientInfo.name[:64] if client is not None else None
            except Exception:  # noqa: BLE001 - caller identity is optional metadata
                pass
        wait_started = time.time() * 1000
        try:
            if name not in validators or not validators[name].is_valid(arguments):
                raise BackendError("invalid_arguments")
            if name in readers:
                result = readers[name]()
            elif name == "probe_endpoint":
                result = await service.probe_endpoint(
                    arguments["endpoint"], allow_external=arguments.get("allow_external", False)
                )
            elif name == "report_feedback":
                result = service.report_feedback(cast(FeedbackArguments, arguments))
            elif name == "review_task":
                result = service.review_task(cast(ReviewArguments, arguments))
            elif name == "report_issue":
                result = service.report_issue(cast(IssueArguments, arguments))
            elif name in {"delegate_async", "delegate_blocking"}:
                expand = getattr(service, "apply_template", None)
                prechecks = [getattr(service, check, None) for check in ("precheck_paths", "precheck_verification")]

                def _prepare(package: dict[str, Any]) -> dict[str, Any]:
                    expanded = expand(package) if expand is not None else dict(package)
                    for precheck in prechecks:
                        if precheck is not None:
                            precheck(expanded)
                    return expanded

                if "batch" in arguments:
                    packages = _batch_packages(arguments)
                    # All-or-nothing: expand and precheck every package before submitting any.
                    prepared = []
                    for index, package in enumerate(packages):
                        try:
                            prepared.append(_prepare(package))
                        except BackendError as exc:
                            exc.detail = {**(exc.detail or {}), "item": index}
                            raise
                    wait_timeout = arguments.get("wait_timeout_seconds")
                    submitted = []
                    for expanded in prepared:
                        operation_arguments = expanded.copy()
                        request_id = operation_arguments.pop("request_id", None)
                        submitted.append(
                            await manager.submit(cast(OperationArguments, operation_arguments), request_id=request_id)
                        )
                    job_ids = [entry["job_id"] for entry in submitted]
                    if name == "delegate_blocking":
                        result = await manager.wait_many(job_ids, timeout_seconds=wait_timeout)
                    else:
                        result = {"ok": True, "jobs": submitted, "job_ids": job_ids}
                else:
                    arguments = _prepare(arguments)
                    operation_arguments = arguments.copy()
                    request_id = operation_arguments.pop("request_id", None)
                    wait_timeout = operation_arguments.pop("wait_timeout_seconds", None)
                    result = await manager.submit(cast(OperationArguments, operation_arguments), request_id=request_id)
                    if name == "delegate_blocking":
                        result = await manager.wait(result["job_id"], timeout_seconds=wait_timeout)
            elif name == "wait_job":
                result = await manager.wait(arguments["job_id"], timeout_seconds=arguments.get("timeout_seconds"))
            elif name == "wait_jobs":
                result = await manager.wait_many(arguments["job_ids"], timeout_seconds=arguments.get("timeout_seconds"))
            elif name == "cancel_job":
                result = await manager.cancel(arguments["job_id"])
            elif name == "job_result":
                result = await manager.result(arguments["job_id"], verbose=arguments.get("verbose", False))
            else:
                result = await service.execute(name, cast(OperationArguments, arguments))
            if name in {"delegate_blocking", "wait_job", "wait_jobs"}:
                finished = result.get("jobs", [result])
                task_ids = [job["task_id"] for job in finished if isinstance(job.get("task_id"), str)]
                record_wait = getattr(service, "record_blocking_wait", None)
                if record_wait is not None:
                    record_wait(task_ids, wait_started, time.time() * 1000)
        except asyncio.CancelledError:
            raise
        except BackendError as exc:
            result = {"ok": False, "error": {"code": exc.code}}
            if exc.code == "invalid_verification" and name in _DELEGATION_TOOLS:
                result["error"]["verify_rules"] = service.verification_rules()
            if exc.detail:
                result["error"]["detail"] = exc.detail
        except Exception:
            result = {"ok": False, "error": {"code": "internal_error"}}
        return CallToolResult(
            content=[TextContent(type="text", text=json.dumps(result, ensure_ascii=False))],
            isError=result.get("ok") is False,
        )

    # MCP 1.x annotates the handlers inside these decorators, but leaves the
    # registration factories unannotated. Keep our handler bodies fully typed.
    server.list_tools()(list_tools)  # type: ignore[no-untyped-call]
    server.call_tool(validate_input=False)(call_tool)

    return server


async def serve(service: Service) -> None:
    jobs = JobManager.for_service(service)
    server = make_server(service, jobs=jobs)
    try:
        async with stdio_server() as (reader, writer):
            await server.run(reader, writer, server.create_initialization_options())
    finally:
        cleanup = asyncio.create_task(jobs.close())
        cancelled = False
        while not cleanup.done():
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                cancelled = True
        try:
            cleanup.result()
        finally:
            service.close()
        if cancelled:
            raise asyncio.CancelledError
