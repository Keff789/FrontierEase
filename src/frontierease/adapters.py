"""Routing contracts of the built-in adapters.

The service enforces permissions and limits from these contracts. Provider
wire formats, process supervision and sandbox implementation live in their
respective adapters.
"""

from dataclasses import dataclass
from types import MappingProxyType
from typing import Literal

AgentBackend = Literal["codex", "opencode", "acp", "pi"]
ProviderProtocol = Literal["openai-compatible", "cli"]


@dataclass(frozen=True)
class AgentRoute:
    uses_model_endpoint: bool
    external_only: bool = False


AGENT_ROUTES = MappingProxyType(
    {
        "codex": AgentRoute(uses_model_endpoint=False, external_only=True),
        "opencode": AgentRoute(uses_model_endpoint=True),
        "acp": AgentRoute(uses_model_endpoint=False),
        "pi": AgentRoute(uses_model_endpoint=True),
    }
)

# CLI-owned inference does not expose a directly routed API endpoint.
API_PROTOCOLS = frozenset({"openai-compatible"})
