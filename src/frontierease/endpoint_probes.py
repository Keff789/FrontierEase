"""Bounded, opt-in discovery of one configured OpenAI-compatible endpoint.

A successful catalog request establishes endpoint reachability and listed model
identities. Optional declarations are backend-reported evidence. Behavioral
capabilities require separate synthetic inference checks before verification.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from typing import Any, Literal

import httpx

from .capabilities import KNOWN_CAPABILITIES, Capability
from .config import AppConfig, ResolvedEndpoint, resolve_endpoint_id, resolve_model_name
from .diagnostics import record_timeout
from .errors import BackendError
from .telemetry import TaskMetrics
from .tls import endpoint_ssl_context

_MAX_CATALOG_BYTES = 1_048_576
_MAX_MODELS = 256
_MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/@+\-]{0,255}\Z")


def _capabilities(value: object) -> dict[str, Any]:
    """Retain only known declarations; a remote claim cannot verify itself."""
    capabilities: dict[str, Any] = {}
    for name in KNOWN_CAPABILITIES:
        declared = value.get(name) if isinstance(value, dict) else None
        if isinstance(value, list) and name in value:
            declared = True
        if isinstance(declared, dict):
            declared = declared.get("status")
        if declared is True or declared == "supported":
            capability = Capability(status="supported", evidence="backend_reported")
        elif declared is False or declared == "unsupported":
            capability = Capability(status="unsupported", evidence="backend_reported")
        else:
            capability = Capability()
        capabilities[name] = capability.model_dump()
    return capabilities


def _models(data: dict[str, Any]) -> list[dict[str, Any]]:
    records = data.get("data")
    if not isinstance(records, list) or len(records) > _MAX_MODELS:
        raise BackendError("invalid_response")
    result = []
    identifiers = set()
    for record in records:
        if not isinstance(record, dict):
            raise BackendError("invalid_response")
        identifier = record.get("id")
        if not isinstance(identifier, str) or _MODEL_ID.fullmatch(identifier) is None or identifier in identifiers:
            raise BackendError("invalid_response")
        identifiers.add(identifier)
        model: dict[str, Any] = {"id": identifier, "capabilities": _capabilities(record.get("capabilities"))}
        # These optional fields retain their reported meaning and never set config limits.
        for name in ("context_window", "max_output_tokens"):
            limit = record.get(name)
            if type(limit) is int and 0 < limit <= 2**63 - 1:
                model[name] = {"value": limit, "evidence": "backend_reported"}
        result.append(model)
    return result


async def _catalog(endpoint: ResolvedEndpoint) -> dict[str, Any]:
    connect = endpoint.connect_timeout_seconds or endpoint.timeout_seconds
    read = endpoint.read_timeout_seconds or endpoint.timeout_seconds
    inactivity = endpoint.inactivity_timeout_seconds or endpoint.timeout_seconds
    headers = {"Accept": "application/json"}
    if endpoint.api_key is not None:
        headers["Authorization"] = f"Bearer {endpoint.api_key}"
    async with httpx.AsyncClient(
        verify=endpoint_ssl_context(endpoint),
        trust_env=False,
        follow_redirects=False,
        timeout=httpx.Timeout(connect=connect, read=read, write=inactivity, pool=connect),
        limits=httpx.Limits(max_connections=1, max_keepalive_connections=0),
    ) as client:
        async with client.stream("GET", endpoint.base_url + "/models", headers=headers) as response:
            status = response.status_code
            if 300 <= status < 400:
                raise BackendError("redirect_rejected")
            if status in {401, 403}:
                raise BackendError("authentication_failed")
            if status == 429:
                raise BackendError("rate_limited")
            if not 200 <= status < 300:
                raise BackendError("backend_http_error")
            chunks = []
            size = 0
            body = response.aiter_bytes()
            phase: Literal["read", "inactivity"] = "read" if read <= inactivity else "inactivity"
            while True:
                try:
                    async with asyncio.timeout(min(read, inactivity)):
                        chunk = await anext(body)
                except StopAsyncIteration:
                    break
                except TimeoutError:
                    record_timeout("api", phase, min(read, inactivity))
                    raise BackendError(f"{phase}_timeout") from None
                size += len(chunk)
                if size > _MAX_CATALOG_BYTES:
                    raise BackendError("response_too_large")
                chunks.append(chunk)
            try:
                catalog = json.loads(b"".join(chunks))
            except (ValueError, UnicodeError, RecursionError):
                raise BackendError("invalid_response") from None
            if not isinstance(catalog, dict):
                raise BackendError("invalid_response")
            return catalog


async def probe_endpoint(config: AppConfig, endpoint_id: str, *, allow_external: bool = False) -> dict[str, Any]:
    """Read one route's model catalog without executing a model or changing configuration."""
    endpoint = resolve_endpoint_id(config, endpoint_id, allow_external=allow_external)
    total = min(config.timeout_seconds, endpoint.timeout_seconds)
    started = time.perf_counter()
    try:
        async with asyncio.timeout(total):
            catalog = await _catalog(endpoint)
        models = _models(catalog)
    except TimeoutError:
        record_timeout("api", "task", total)
        raise BackendError(
            "task_timeout", metrics=TaskMetrics(backend_roundtrip_ms=(time.perf_counter() - started) * 1000)
        ) from None
    except (httpx.ConnectTimeout, httpx.PoolTimeout):
        record_timeout("api", "connect", endpoint.connect_timeout_seconds or endpoint.timeout_seconds)
        raise BackendError(
            "connect_timeout", metrics=TaskMetrics(backend_roundtrip_ms=(time.perf_counter() - started) * 1000)
        ) from None
    except httpx.ReadTimeout:
        record_timeout("api", "read", endpoint.read_timeout_seconds or endpoint.timeout_seconds)
        raise BackendError(
            "read_timeout", metrics=TaskMetrics(backend_roundtrip_ms=(time.perf_counter() - started) * 1000)
        ) from None
    except httpx.WriteTimeout:
        record_timeout("api", "inactivity", endpoint.inactivity_timeout_seconds or endpoint.timeout_seconds)
        raise BackendError(
            "inactivity_timeout", metrics=TaskMetrics(backend_roundtrip_ms=(time.perf_counter() - started) * 1000)
        ) from None
    except httpx.TimeoutException:
        raise BackendError(
            "backend_timeout", metrics=TaskMetrics(backend_roundtrip_ms=(time.perf_counter() - started) * 1000)
        ) from None
    except httpx.HTTPError:
        raise BackendError(
            "backend_unreachable", metrics=TaskMetrics(backend_roundtrip_ms=(time.perf_counter() - started) * 1000)
        ) from None
    except BackendError as exc:
        raise BackendError(
            exc.code, metrics=TaskMetrics(backend_roundtrip_ms=(time.perf_counter() - started) * 1000)
        ) from None
    listed = {model["id"] for model in models}
    configured = []
    for identifier, model in config.models.items():
        if model.endpoint != endpoint_id:
            continue
        try:
            served = resolve_model_name(model)
        except BackendError:
            configured.append({"id": identifier, "status": "unresolved"})
        else:
            configured.append(
                {"id": identifier, "served_model": served, "status": "available" if served in listed else "not_listed"}
            )
    return {
        "ok": True,
        "endpoint": endpoint_id,
        "provider": endpoint.provider_id,
        "availability": "reachable",
        "models": models,
        "configured_models": configured,
        "capabilities": _capabilities(catalog.get("capabilities")),
        "metrics": {"backend_roundtrip_ms": (time.perf_counter() - started) * 1000},
    }
