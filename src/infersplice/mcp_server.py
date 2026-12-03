"""One local stdio connection. Explicit schemas keep process controls out of the client protocol."""

import asyncio
import json
from importlib.metadata import version
from typing import Any, Callable, cast

from jsonschema import Draft202012Validator
from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import CallToolResult, TextContent, Tool

from .capabilities import REQUIREMENTS_SCHEMA
from .errors import BackendError
from .feedback import ENUM_VALUES, FEEDBACK_DIMENSIONS, ISSUE_BASES, ISSUE_CATEGORIES, ISSUE_COMPONENTS, ISSUE_STATES
from .service import FeedbackArguments, IssueArguments, OperationArguments, Service

IDENTIFIER = {"type": "string", "minLength": 1, "maxLength": 128}
PROMPT = {"type": "string", "minLength": 1, "maxLength": 65536}
BOOL = {"type": "boolean", "default": False}
CAPABILITIES = {"required_capabilities": REQUIREMENTS_SCHEMA, "optional_capabilities": REQUIREMENTS_SCHEMA}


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


TOOLS = [
    _tool("list_models", "List configured model IDs, provider routes and supported agents."),
    _tool("list_providers", "List configured providers and API protocols."),
    _tool("list_agents", "List configured coding agents and executable discovery status."),
    _tool("health_check", "Check local server readiness without contacting model providers."),
    _tool(
        "ask",
        "Send text to a configured model without filesystem access or tools. External routes require consent.",
        {"model": IDENTIFIER, "prompt": PROMPT, "allow_external": BOOL, "confidential": BOOL, **CAPABILITIES},
        ("model", "prompt"),
    ),
    _tool(
        "delegate",
        "Run a configured coding agent in an approved workspace. Read-only unless write is explicitly enabled.",
        {
            "agent": IDENTIFIER,
            "model": IDENTIFIER,
            "prompt": PROMPT,
            "workspace": {"type": "string", "minLength": 1, "maxLength": 4096},
            "write": BOOL,
            "allow_external": BOOL,
            "confidential": BOOL,
            **CAPABILITIES,
        },
        ("agent", "workspace", "prompt"),
    ),
]

_feedback_tool = _tool(
    "report_feedback",
    "Record caller evaluation or bounded feedback for a finished local task. Independent verifier verdicts require the operator CLI.",
    {
        "task_id": {"type": "string", "pattern": "^[0-9a-f]{32}$"},
        "dimension": {"type": "string", "enum": [d for d in FEEDBACK_DIMENSIONS if d != "verifier_verdict"]},
        "value": {"type": "string", "enum": sorted({v for values in ENUM_VALUES.values() for v in values})},
        "count": {"type": "integer", "minimum": 0, "maximum": 2**63 - 1},
    },
    ("task_id", "dimension"),
)
_feedback_tool.inputSchema["oneOf"] = [{"required": ["value"]}, {"required": ["count"]}]
TOOLS += [
    _feedback_tool,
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


def make_server(service: Service) -> Server[dict[str, Any], Any]:
    server: Server[dict[str, Any], Any] = Server("InferSplice", version=version("infersplice"))
    readers: dict[str, Callable[[], dict[str, Any]]] = {
        "list_models": service.list_models,
        "list_agents": service.list_agents,
        "list_providers": service.list_providers,
        "health_check": service.health_check,
    }
    validators = {tool.name: Draft202012Validator(tool.inputSchema) for tool in TOOLS}

    async def list_tools() -> list[Tool]:
        return TOOLS

    async def call_tool(name: str, arguments: dict[str, Any]) -> CallToolResult:
        # The default SDK validation error can echo a failing prompt, field or value.
        try:
            if name not in validators or not validators[name].is_valid(arguments):
                raise BackendError("invalid_arguments")
            if name in readers:
                result = readers[name]()
            elif name == "report_feedback":
                result = service.report_feedback(cast(FeedbackArguments, arguments))
            elif name == "report_issue":
                result = service.report_issue(cast(IssueArguments, arguments))
            else:
                result = await service.execute(name, cast(OperationArguments, arguments))
        except asyncio.CancelledError:
            raise
        except BackendError as exc:
            result = {"ok": False, "error": {"code": exc.code}}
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
    server = make_server(service)
    async with stdio_server() as (reader, writer):
        await server.run(reader, writer, server.create_initialization_options())
