"""Capability contracts must preserve evidence, types and hard execution policies."""

import json
from unittest.mock import AsyncMock

import pytest
from mcp import types
from pydantic import ValidationError

from infersplice.capabilities import (
    Capability,
    Layer,
    ParameterConstraint,
    Requirement,
    Requirements,
    describe_capabilities,
    match_capabilities,
)
from infersplice.config import AppConfig
from infersplice.mcp_server import make_server
from infersplice.service import Service
from infersplice.telemetry import TelemetryStore


def claim(status="supported", evidence="configured", **kwargs):
    if evidence == "verified":
        kwargs.setdefault("evidence_ref", "synthetic-contract-v1")
    return Capability(status=status, evidence=evidence, **kwargs)


@pytest.mark.parametrize(
    "contract,value,accepted",
    [
        ({"type": "boolean", "values": [False]}, False, True),
        ({"type": "boolean", "values": [False]}, 0, False),
        ({"type": "integer", "minimum": 0, "maximum": 4}, True, False),
        ({"type": "integer", "minimum": 0, "maximum": 4}, 4.0, False),
        ({"type": "integer", "minimum": 0, "maximum": 4}, -1, False),
        ({"type": "integer", "minimum": 0, "maximum": 4}, 4, True),
        ({"type": "integer", "maximum": 2**63 - 2}, 2**63 - 1, False),
        ({"type": "number", "values": [1], "maximum": 2}, 1.0, True),
        ({"type": "number", "values": [1]}, 2.0, False),
        ({"type": "string", "values": ["json-schema-2020-12"]}, "json-schema-2020-12", True),
        ({"type": "string", "values": ["json-schema-2020-12"]}, "unverified-dialect", False),
    ],
)
def test_typed_parameters_preserve_numeric_boundaries_and_boolean_distinctions(contract, value, accepted):
    assert ParameterConstraint.model_validate(contract).accepts(value) is accepted


@pytest.mark.parametrize(
    "contract",
    [
        {"type": "string", "minimum": 0},
        {"type": "integer", "minimum": 2, "maximum": 1},
        {"type": "integer", "values": [True]},
        {"type": "integer", "values": [5], "maximum": 4},
        {"type": "string", "values": ["synthetic private prompt"]},
        {"type": "number", "values": [float("inf")]},
        {"type": "integer", "values": [2**63]},
        {"type": "number", "minimum": float("nan")},
    ],
)
def test_invalid_parameter_contracts_fail_configuration_validation(contract):
    with pytest.raises(ValidationError):
        ParameterConstraint.model_validate(contract)


@pytest.mark.parametrize(
    "contract",
    [
        {"status": "supported"},
        {"status": "supported", "evidence": "verified"},
        {"status": "supported", "evidence": "configured", "evidence_ref": "/private/evidence.json"},
        {"status": "supported", "evidence": "configured", "parameters": {"private prompt": {"type": "string"}}},
        {"status": "unsupported", "evidence": "configured", "parameters": {"count": {"type": "integer"}}},
    ],
)
def test_capability_claims_require_bounded_evidence_and_consistent_status(contract):
    with pytest.raises(ValidationError):
        Capability.model_validate(contract)


@pytest.mark.parametrize(
    "contract",
    [
        {"required": {"private prompt": {}}},
        {"required": {"chat": {}}, "optional": {"chat": {}}},
        {"required": {"tool_calling": {"parameters": {"schema": {"raw": "payload"}}}}},
        {"required": {"tool_calling": {"parameters": {"private prompt": "schema"}}}},
        {"required": {"chat": {"parameters": {"count": 2**63}}}},
        {"required": {"chat": {"parameters": {"count": float("nan")}}}},
        {"required": {"chat": {"parameters": {"format": "synthetic private prompt"}}}},
        {"required": {"chat": {"minimum_evidence": "unknown"}}},
    ],
)
def test_request_requirements_reject_unstructured_or_ambiguous_metadata(contract):
    with pytest.raises(ValidationError):
        Requirements.model_validate(contract)


def test_parameter_constraints_intersect_across_route_layers_without_claiming_unverified_schemas():
    layers = [
        Layer(
            "provider",
            {"tool_calling": claim(parameters={"schema": {"type": "string", "values": ["basic", "strict"]}})},
        ),
        Layer(
            "model",
            {
                "tool_calling": claim(
                    evidence="verified", parameters={"schema": {"type": "string", "values": ["strict"]}}
                )
            },
        ),
    ]
    compatible = match_capabilities(
        layers, Requirements(required={"tool_calling": Requirement(parameters={"schema": "strict"})})
    )
    assert compatible["eligible"]
    assert compatible["required"]["tool_calling"]["evidence"] == "configured"
    for parameters, reason in (
        ({"schema": "basic"}, "parameter_mismatch"),
        ({"nested_schema": True}, "unknown_parameter"),
    ):
        result = match_capabilities(layers, Requirements(required={"tool_calling": Requirement(parameters=parameters)}))
        assert not result["eligible"]
        assert result["required"]["tool_calling"]["reason"] == reason
    described = describe_capabilities(layers)["tool_calling"]
    assert [source["scope"] for source in described["sources"]] == ["provider", "model"]
    assert len(described["parameters"]["schema"]) == 2


@pytest.mark.parametrize("status,reason", [("unknown", "unknown"), ("unsupported", "unsupported")])
def test_verified_positive_never_overrides_an_explicit_endpoint_unknown_or_denial(status, reason):
    endpoint = Capability() if status == "unknown" else claim(status)
    result = match_capabilities(
        [Layer("model", {"chat": claim(evidence="verified")}), Layer("endpoint", {"chat": endpoint})],
        Requirements(required={"chat": Requirement()}),
    )
    assert not result["eligible"] and result["required"]["chat"]["reason"] == reason


def test_missing_optional_metrics_degrade_without_fabricating_usage_or_evidence():
    result = match_capabilities(
        [Layer("model", {"chat": claim(evidence="backend_reported")})],
        Requirements(
            required={"chat": Requirement()},
            optional={"hardware_metrics": Requirement(), "cache_metrics": Requirement()},
        ),
    )
    assert result["eligible"]
    assert result["required"]["chat"] == {"status": "eligible", "evidence": "backend_reported"}
    assert set(result["degraded"]) == {"hardware_metrics", "cache_metrics"}
    assert all(value == {"status": "unavailable", "reason": "unknown"} for value in result["optional"].values())
    assert describe_capabilities([])["token_usage"] == {
        "status": "unknown",
        "evidence": "unknown",
        "sources": [],
        "parameters": {},
    }


def service_config(workspace, *, allow_write=False, external=False):
    supported = {"status": "supported", "evidence": "verified", "evidence_ref": "synthetic-route-v1"}
    return AppConfig.model_validate(
        {
            "workspaces": [str(workspace)],
            "allow_write": allow_write,
            "providers": {"api": {"capabilities": {"chat": supported}}},
            "endpoints": {
                "selected": {
                    "provider": "api",
                    "base_url": "https://synthetic.invalid/v1" if external else "http://127.0.0.1:8000/v1",
                    "locality": "external" if external else "local",
                }
            },
            "models": {
                "selected": {
                    "provider": "api",
                    "endpoint": "selected",
                    "name": "fixture-model",
                    "capabilities": {"workspace_write": supported, "shell_execution": supported},
                }
            },
            "agents": {
                "selected": {
                    "backend": "opencode",
                    "locality": "external" if external else "local",
                    "models": ["selected"],
                }
            },
        }
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["shell", "write-denied", "confidential", "invalid-metadata"])
async def test_capability_requests_cannot_weaken_execution_or_data_policies(tmp_path, monkeypatch, kind):
    config = service_config(tmp_path, external=kind == "confidential")
    store = TelemetryStore(tmp_path / "journal.sqlite3")
    service = Service(config, store)
    runner, consult = AsyncMock(), AsyncMock()
    monkeypatch.setattr("infersplice.cli.run_agent", runner)
    monkeypatch.setattr("infersplice.api.ask", consult)
    arguments = {
        "agent": "selected",
        "model": "selected",
        "workspace": str(tmp_path),
        "prompt": "synthetic-private-canary",
    }
    expected = "capability_unavailable"
    if kind == "shell":
        arguments["required_capabilities"] = {"shell_execution": {}}
    elif kind == "write-denied":
        arguments.update(write=True, optional_capabilities={"workspace_write": {}})
        expected = "permission_denied"
    elif kind == "confidential":
        arguments.update(allow_external=True, confidential=True, optional_capabilities={"hardware_metrics": {}})
        expected = "external_denied"
    else:
        arguments["required_capabilities"] = {"chat": {"parameters": {"format": "synthetic private payload"}}}
        expected = "invalid_arguments"
    result = await service.execute("delegate", arguments)
    assert result["error"]["code"] == expected
    assert "private" not in repr(result)
    runner.assert_not_awaited()
    consult.assert_not_awaited()
    assert store.list_tasks()[0].status == "failed"
    assert "private" not in repr(store.list_tasks())


@pytest.mark.asyncio
async def test_mcp_capability_validation_rejects_raw_schema_and_success_reports_only_eligibility(tmp_path, monkeypatch):
    config = service_config(tmp_path)
    service = Service(config, TelemetryStore(tmp_path / "journal.sqlite3"))
    consult = AsyncMock(return_value={"result": "synthetic answer", "metrics": {}})
    monkeypatch.setattr("infersplice.api.ask", consult)
    server = make_server(service)

    async def request(requirements):
        return (
            await server.request_handlers[types.CallToolRequest](
                types.CallToolRequest(
                    method="tools/call",
                    params=types.CallToolRequestParams(
                        name="ask",
                        arguments={"model": "selected", "prompt": "synthetic", "required_capabilities": requirements},
                    ),
                )
            )
        ).root

    invalid = await request({"chat": {"parameters": {"schema": {"raw": "synthetic-private-canary"}}}})
    assert invalid.isError and json.loads(invalid.content[0].text)["error"]["code"] == "invalid_arguments"
    consult.assert_not_awaited()
    valid = await request({"chat": {"minimum_evidence": "verified"}})
    result = json.loads(valid.content[0].text)
    assert not valid.isError and result["capability_match"]["eligible"]
    consult.assert_awaited_once_with(config, "selected", "synthetic", allow_external=False)
