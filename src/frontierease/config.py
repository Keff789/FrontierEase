"""Validated operator configuration; callers select IDs, never URLs or commands."""

from __future__ import annotations

import ipaddress
import os
import re
from collections.abc import Hashable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, cast
from urllib.parse import urlsplit, urlunsplit

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator
from yaml.events import AliasEvent
from yaml.nodes import MappingNode, Node

from .adapters import AGENT_ROUTES, API_PROTOCOLS, AgentBackend, ProviderProtocol
from .capabilities import Capability, capability_name
from .errors import BackendError
from .egress import validate_egress_host
from .monitoring_config import PrometheusCollectorConfig

_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z")
_ENV = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}\Z")
_REFERENCE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]{0,127})\}\Z")
_VERSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/@+\-]{0,255}\Z")
_HINT_URL = re.compile(
    r"\b[a-z][a-z0-9+.-]*://|(?<!\w)//|\b(?:www\.|(?:https?|ftp|ssh|mailto|data|file|urn|tel):)",
    re.IGNORECASE,
)
_MAX_CONFIG_BYTES = 1_048_576


def _default_model_tasks() -> list[Literal["ask", "delegate"]]:
    return ["ask", "delegate"]


def _default_agent_tasks() -> list[Literal["delegate"]]:
    return ["delegate"]


def _identifier(value: str) -> str:
    if not _ID.fullmatch(value):
        raise ValueError("Invalid registry identifier")
    return value


def _text(value: str) -> str:
    if not value or len(value) > 256 or any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError("Invalid text")
    return value


def _model_name(value: str) -> str:
    _text(value)
    if any(char.isspace() for char in value) or ("$" in value and not _REFERENCE.fullmatch(value)):
        raise ValueError("Invalid model name")
    return value


def validate_endpoint_url(value: str, locality: str) -> str:
    """Normalize localhost to a literal address; local routes never perform DNS."""
    if not isinstance(value, str) or not value or len(value) > 2048:
        raise ValueError("Invalid endpoint")
    if not value.isascii() or any(char.isspace() or ord(char) < 32 for char in value) or "\\" in value:
        raise ValueError("Invalid endpoint")
    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("Invalid endpoint")
    if parsed.username is not None or parsed.password is not None or parsed.query or parsed.fragment:
        raise ValueError("Endpoint credentials, query strings and fragments are forbidden")
    if parsed.port is not None and not 1 <= parsed.port <= 65535:
        raise ValueError("Invalid endpoint port")
    hostname = parsed.hostname
    if "%" in hostname or parsed.path.startswith("//"):
        raise ValueError("Invalid endpoint")
    if locality == "local":
        if hostname == "localhost":
            hostname = "127.0.0.1"
        try:
            address = ipaddress.ip_address(hostname)
        except ValueError:
            raise ValueError("Local endpoints require a loopback literal address") from None
        if not address.is_loopback:
            raise ValueError("Local endpoints require a loopback literal address")
    elif parsed.scheme != "https":
        raise ValueError("External endpoints require HTTPS")
    authority = f"[{hostname}]" if ":" in hostname else hostname
    if parsed.port is not None:
        authority += f":{parsed.port}"
    return urlunsplit((parsed.scheme, authority, parsed.path.rstrip("/"), "", ""))


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class _CapableRecord(_Record):
    capabilities: dict[str, Capability] = Field(default_factory=dict, max_length=64)

    @field_validator("capabilities")
    @classmethod
    def valid_capabilities(cls, value: dict[str, Capability]) -> dict[str, Capability]:
        for name in value:
            capability_name(name)
        return value


class ProviderConfig(_CapableRecord):
    name: str | None = None
    protocol: ProviderProtocol = "openai-compatible"

    @field_validator("name")
    @classmethod
    def valid_name(cls, value: str | None) -> str | None:
        return _text(value) if value is not None else None


class EndpointConfig(_CapableRecord):
    provider: str
    enabled: bool = True
    base_url: str = Field(repr=False)
    locality: Literal["local", "external"] = "local"
    api_key_env: str | None = Field(default=None, repr=False)
    tls_mode: Literal["verify", "pinned", "insecure-development"] = "verify"
    verify_ssl: bool | None = None
    ca_file_env: str | None = Field(default=None, repr=False)
    certificate_sha256_env: str | None = Field(default=None, repr=False)
    insecure_tls_consent_env: str | None = Field(default=None, repr=False)
    timeout_seconds: float = Field(default=120.0, gt=0, le=3600)
    connect_timeout_seconds: float | None = Field(default=None, gt=0, le=3600, allow_inf_nan=False)
    read_timeout_seconds: float | None = Field(default=None, gt=0, le=3600, allow_inf_nan=False)
    inactivity_timeout_seconds: float | None = Field(default=None, gt=0, le=3600, allow_inf_nan=False)
    first_token_timeout_seconds: float | None = Field(default=None, gt=0, le=3600, allow_inf_nan=False)
    max_parallel: int = Field(default=2, ge=1, le=64)

    @model_validator(mode="before")
    @classmethod
    def normalize_tls_alias(cls, value: Any) -> Any:
        if isinstance(value, dict):
            if value.get("verify_ssl") is False:
                if value.get("tls_mode", "insecure-development") != "insecure-development":
                    raise ValueError("Conflicting TLS settings")
                return {**value, "tls_mode": "insecure-development"}
            if value.get("verify_ssl") is True and value.get("tls_mode") == "insecure-development":
                raise ValueError("Conflicting TLS settings")
        return value

    @field_validator("provider")
    @classmethod
    def valid_provider(cls, value: str) -> str:
        return _identifier(value)

    @field_validator("api_key_env", "ca_file_env", "certificate_sha256_env", "insecure_tls_consent_env")
    @classmethod
    def valid_env(cls, value: str | None) -> str | None:
        if value is not None and not _ENV.fullmatch(value):
            raise ValueError("Invalid environment variable reference")
        return value

    @model_validator(mode="after")
    def valid_url(self) -> EndpointConfig:
        if not _REFERENCE.fullmatch(self.base_url):
            validate_endpoint_url(self.base_url, self.locality)
            if self.base_url.startswith("http:") and (
                self.ca_file_env
                or self.tls_mode != "verify"
                or self.certificate_sha256_env
                or self.insecure_tls_consent_env
            ):
                raise ValueError("TLS settings require HTTPS")
        if self.tls_mode == "pinned":
            if not self.ca_file_env or not self.certificate_sha256_env or self.insecure_tls_consent_env:
                raise ValueError("Pinned TLS requires a certificate file and fingerprint reference")
        elif self.certificate_sha256_env:
            raise ValueError("Certificate fingerprint requires pinned TLS")
        if self.tls_mode == "insecure-development":
            if self.ca_file_env:
                raise ValueError("Insecure development TLS cannot use custom trust")
        elif self.insecure_tls_consent_env:
            raise ValueError("Insecure TLS consent requires insecure development mode")
        return self

    @model_validator(mode="after")
    def valid_timeouts(self) -> EndpointConfig:
        if self.first_token_timeout_seconds is not None:
            if self.first_token_timeout_seconds > self.timeout_seconds:
                raise ValueError("first_token_timeout_seconds cannot exceed timeout_seconds")
            if self.read_timeout_seconds is not None and self.read_timeout_seconds < self.first_token_timeout_seconds:
                raise ValueError("read_timeout_seconds must be at least first_token_timeout_seconds")
        return self


class ModelConfig(_CapableRecord):
    name: str
    provider: str
    endpoint: str | None = None
    display_name: str | None = None
    version: str | None = None
    context_window: int | None = Field(default=None, ge=1, le=9_223_372_036_854_775_807)
    max_output_tokens: int = Field(default=1024, ge=1, le=1_048_576)
    reasoning_effort: Literal["minimal", "low", "medium", "high", "xhigh", "max", "none"] | None = None
    thinking: Literal["enabled", "disabled"] | None = None
    stream_include_usage: bool = False
    tool_calling: bool = False
    multimodal: bool = False
    allowed_tasks: list[Literal["ask", "delegate"]] = Field(default_factory=_default_model_tasks)
    input_cost_per_million: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    output_cost_per_million: float | None = Field(default=None, ge=0, allow_inf_nan=False)

    @field_validator("name")
    @classmethod
    def valid_model_name(cls, value: str) -> str:
        return _model_name(value)

    @field_validator("provider", "endpoint")
    @classmethod
    def valid_reference(cls, value: str | None) -> str | None:
        return _identifier(value) if value is not None else None

    @field_validator("display_name")
    @classmethod
    def valid_text(cls, value: str | None) -> str | None:
        return _text(value) if value is not None else None

    @field_validator("version")
    @classmethod
    def valid_version(cls, value: str | None) -> str | None:
        if value is not None and not _VERSION.fullmatch(value):
            raise ValueError("Version must be a bounded metadata identifier")
        return value

    @model_validator(mode="after")
    def valid_tokens(self) -> ModelConfig:
        if self.context_window is not None and self.max_output_tokens > self.context_window:
            raise ValueError("Output limit exceeds context window")
        return self

    @model_validator(mode="after")
    def consistent_legacy_capabilities(self) -> ModelConfig:
        for name, enabled in (("tool_calling", self.tool_calling), ("multimodal", self.multimodal)):
            capability = self.capabilities.get(name)
            if name in self.model_fields_set and capability is not None and capability.status != "unknown":
                if (capability.status == "supported") != enabled:
                    raise ValueError("Legacy flag conflicts with explicit capability evidence")
        return self


class ACPProfile(_Record):
    """Dedicated operator-reviewed cache and support files exposed only inside the child namespace."""

    home: str = Field(repr=False)
    support_directory: str | None = Field(default=None, repr=False)

    @field_validator("home", "support_directory")
    @classmethod
    def valid_directory(cls, value: str | None) -> str | None:
        if value is not None and (
            not Path(value).is_absolute() or any(ord(char) < 32 for char in value) or ".." in Path(value).parts
        ):
            raise ValueError("ACP profile directories must be absolute operator-controlled paths")
        return value


class AgentConfig(_CapableRecord):
    backend: AgentBackend
    executable: str | None = None
    hint: str | None = Field(default=None, max_length=160)
    # The operator approved sending workspace data to this external agent, so callers need not pass allow_external.
    # A caller's confidential=true still blocks it.
    external_approved: bool = False
    # Pool membership for agent="auto": "standard" takes normal packages, "strong" also takes hard ones and
    # receives packages that failed on a standard worker. "reserve" never takes a package first; it receives
    # packages that failed on a strong worker (for example a quota-limited subscription agent). "off" keeps the
    # agent out of automatic routing.
    routing: Literal["off", "standard", "strong", "reserve"] = "off"
    acp_args: list[str] = Field(default_factory=list, max_length=32, repr=False)
    acp_executable_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$", repr=False)
    acp_profile: ACPProfile | None = Field(default=None, repr=False)
    acp_egress_hosts: list[str] = Field(default_factory=list, max_length=32, repr=False)
    acp_allow_write: bool = False
    acp_session_continuation: bool = False
    opencode_session_continuation: bool = False
    # pi backend: `executable` is the Node.js binary, `pi_package` the npm prefix that holds the pinned pi release.
    pi_package: Path | None = Field(default=None, repr=False)
    # pi harness features, all off by default. `pi_shell` adds the bash tool inside the sandbox (no network, only
    # the workspace writable); `pi_tool_paths` are directories mounted read-only for it, and those with a `bin`
    # folder (a virtualenv with the test runner) are put on its PATH. `pi_context_files` lets pi read the
    # workspace's AGENTS.md or CLAUDE.md.
    pi_shell: bool = False
    pi_session_continuation: bool = False
    pi_context_files: bool = False
    pi_tool_paths: list[Path] = Field(default_factory=list, max_length=8, repr=False)
    # Early stop of a stalled worker: `pi_stall_test_runs` counts consecutive shell test runs that did not lower
    # the best failure count, `pi_stall_seconds` bounds how long the event stream may stay silent. Both stop the
    # worker with `worker_stalled` so the fallback chain takes over early instead of waiting for the full timeout.
    pi_stall_test_runs: int | None = Field(default=None, ge=2, le=50)
    pi_stall_seconds: int | None = Field(default=None, ge=30, le=3600)
    # Observation masking: the number of most recent tool results always kept intact; older large ones are
    # replaced with a one-line note in blocks of this many, so the cached prompt prefix changes rarely.
    pi_mask_tool_results: int | None = Field(default=None, ge=4, le=200)
    acp_read_options: dict[str, str] = Field(default_factory=dict, max_length=16, repr=False)
    acp_write_options: dict[str, str] = Field(default_factory=dict, max_length=16, repr=False)
    models: list[str] = Field(default_factory=list)
    enabled: bool = True
    locality: Literal["local", "external"] = "external"
    timeout_seconds: float = Field(default=120.0, gt=0, le=3600)
    initialize_timeout_seconds: float = Field(default=30.0, gt=0, le=3600, allow_inf_nan=False)
    max_parallel: int = Field(default=1, ge=1, le=64)
    allowed_tasks: list[Literal["delegate"]] = Field(default_factory=_default_agent_tasks)
    worker_report_contract: bool | None = None
    # Peer review: before a write package returns, a fresh read-only session of this agent reviews the changes
    # against the spec once; real defects go back to the worker. A call's peer_review argument overrides this.
    peer_review: bool = False

    @field_validator("pi_package", mode="before")
    @classmethod
    def pi_package_path(cls, value: object) -> object:
        return Path(value) if isinstance(value, str) and value else value

    @field_validator("pi_tool_paths", mode="before")
    @classmethod
    def pi_tool_path_list(cls, value: object) -> object:
        if not isinstance(value, list):
            return value
        paths = [Path(item) if isinstance(item, (str, Path)) and str(item) else None for item in value]
        if any(path is None or not path.is_absolute() or path == Path("/") for path in paths):
            raise ValueError("pi_tool_paths must be absolute directories other than /")
        return paths

    @property
    def native_continuation(self) -> bool:
        """Whether the agent keeps its own conversation state that a later turn can resume."""
        return (self.backend == "opencode" and self.opencode_session_continuation) or (
            self.backend == "pi" and self.pi_session_continuation
        )

    @field_validator("hint")
    @classmethod
    def valid_hint(cls, value: str | None) -> str | None:
        if value is not None and (not value.isprintable() or _HINT_URL.search(value)):
            raise ValueError("Agent hint must be printable text without URLs")
        return value

    @field_validator("executable")
    @classmethod
    def valid_executable(cls, value: str | None) -> str | None:
        if value is not None and (not Path(value).is_absolute() or any(ord(char) < 32 for char in value)):
            raise ValueError("Executable must be an absolute operator-controlled path")
        return value

    @field_validator("models")
    @classmethod
    def valid_models(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("Duplicate model reference")
        for item in value:
            _identifier(item)
        return value

    @field_validator("acp_egress_hosts")
    @classmethod
    def valid_egress(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("Duplicate egress hostname")
        return [validate_egress_host(host) for host in value]

    @field_validator("acp_read_options", "acp_write_options")
    @classmethod
    def valid_options(cls, value: dict[str, str]) -> dict[str, str]:
        for key, option in value.items():
            if not key or len(key) > 128 or not option or len(option) > 256:
                raise ValueError("Invalid ACP configuration option")
            if any(ord(char) < 32 for char in key + option):
                raise ValueError("Invalid ACP configuration option")
        return value

    @model_validator(mode="after")
    def valid_locality(self) -> AgentConfig:
        if self.opencode_session_continuation and self.backend != "opencode":
            raise ValueError("OpenCode continuation requires the OpenCode backend")
        if (self.backend == "pi") != (self.pi_package is not None) or (self.backend == "pi" and not self.executable):
            raise ValueError("The pi backend requires a Node.js executable and pi_package; no other backend takes it")
        if self.backend != "pi" and (
            self.pi_shell
            or self.pi_session_continuation
            or self.pi_context_files
            or self.pi_tool_paths
            or self.pi_stall_test_runs is not None
            or self.pi_stall_seconds is not None
            or self.pi_mask_tool_results is not None
        ):
            raise ValueError("pi settings require the pi backend")
        if self.pi_stall_test_runs is not None and not self.pi_shell:
            raise ValueError("pi_stall_test_runs requires pi_shell")
        if self.pi_package is not None and not self.pi_package.is_absolute():
            raise ValueError("pi_package must be an absolute path")
        if AGENT_ROUTES[self.backend].external_only and self.locality != "external":
            raise ValueError("This agent requires explicit external permission")
        if self.backend == "acp":
            if self.executable is None or self.acp_executable_sha256 is None:
                raise ValueError("ACP requires a pinned executable")
            if self.locality == "external" and (self.acp_profile is None or not self.acp_egress_hosts):
                raise ValueError("External ACP requires a dedicated profile and scoped egress")
            if self.locality == "local" and self.acp_egress_hosts:
                raise ValueError("Local ACP cannot enable external egress")
            if any(not arg or len(arg) > 1024 or any(ord(char) < 32 for char in arg) for arg in self.acp_args):
                raise ValueError("Invalid ACP arguments")
        elif (
            self.acp_args
            or self.acp_executable_sha256
            or self.acp_profile is not None
            or self.acp_egress_hosts
            or self.acp_allow_write
            or self.acp_session_continuation
            or self.acp_read_options
            or self.acp_write_options
        ):
            raise ValueError("ACP launch settings require the ACP backend")
        return self


class SharedSchedulingConfig(_Record):
    state_directory: Path
    group_limits: dict[str, int] = Field(default_factory=dict, max_length=128)
    agents: dict[str, list[str]] = Field(default_factory=dict)
    endpoints: dict[str, list[str]] = Field(default_factory=dict)
    providers: dict[str, list[str]] = Field(default_factory=dict)

    @field_validator("state_directory", mode="before")
    @classmethod
    def absolute_state_directory(cls, value: Any) -> Path:
        if not isinstance(value, (str, Path)) or not Path(value).is_absolute():
            raise ValueError("Scheduling requires an absolute private state directory")
        return Path(value)

    @model_validator(mode="after")
    def valid_groups(self) -> SharedSchedulingConfig:
        for name, capacity in self.group_limits.items():
            _identifier(name)
            if not 1 <= capacity <= 64:
                raise ValueError("Invalid scheduling group capacity")
        for routes in (self.agents, self.endpoints, self.providers):
            for name, groups in routes.items():
                _identifier(name)
                if len(groups) != len(set(groups)) or any(group not in self.group_limits for group in groups):
                    raise ValueError("Invalid scheduling group assignment")
        return self


class PromptTemplateConfig(_Record):
    """Operator-defined package prompt; callers pass its name and variable values instead of a full prompt."""

    summary: str = Field(min_length=1, max_length=120)
    body: str = Field(min_length=1, max_length=4000)
    required: list[str] = Field(min_length=1, max_length=8)
    optional: list[str] = Field(default_factory=list, max_length=8)
    # Variables naming the package's files (default `paths`) and the arguments of the caller's `verify` command.
    path_vars: list[str] = Field(default_factory=list, max_length=8)
    verify_vars: list[str] = Field(default_factory=list, max_length=8)
    write: bool = True

    @model_validator(mode="after")
    def valid_variables(self) -> PromptTemplateConfig:
        names = self.required + self.optional
        if len(set(names)) != len(names) or any(re.fullmatch(r"[a-z][a-z0-9_]{0,31}", name) is None for name in names):
            raise ValueError("Template variables must be unique lower-case identifiers")
        if set(self.path_vars + self.verify_vars) - set(names):
            raise ValueError("path_vars and verify_vars must name template variables")
        return self


class VerificationCommand(_Record):
    """Operator-configured acceptance check; callers select only an ID and optional bounded args."""

    argv: list[str] = Field(min_length=1, max_length=64)
    timeout_seconds: float = Field(default=300.0, gt=0, le=1800, allow_inf_nan=False)
    allow_args: bool = False
    arg_pattern: str = Field(default=r"^[A-Za-z0-9_./:=-]+$", min_length=1, max_length=256)
    allowed_flags: list[str] = Field(default_factory=list, max_length=64)
    max_output_bytes: int = Field(default=4000, ge=1, le=65536)
    workspaces: list[Path] | None = None
    allow_env: list[str] = Field(default_factory=list, max_length=32)
    # Extra directories mounted read-only inside the sandbox, e.g. a checker virtualenv with pytest.
    read_only_paths: list[Path] = Field(default_factory=list, max_length=16)

    @field_validator("read_only_paths", mode="before")
    @classmethod
    def valid_read_only_paths(cls, value: object) -> list[Path]:
        if not isinstance(value, list):
            raise ValueError("Read-only paths must be a list")
        paths = [Path(item) if isinstance(item, (str, Path)) else None for item in value]
        for path in paths:
            if path is None or not path.is_absolute() or path == Path("/") or not path.is_dir():
                raise ValueError("Read-only paths must be existing absolute directories other than /")
        return cast("list[Path]", paths)

    @field_validator("argv")
    @classmethod
    def valid_argv(cls, value: list[str]) -> list[str]:
        for item in value:
            if not item or len(item) > 4096 or any(ord(char) < 32 or ord(char) == 127 for char in item):
                raise ValueError("Invalid verification command argument")
        if not Path(value[0]).is_absolute():
            raise ValueError("Verification command executable must be an absolute path")
        return value

    @field_validator("arg_pattern")
    @classmethod
    def valid_arg_pattern(cls, value: str) -> str:
        try:
            re.compile(value)
        except re.error:
            raise ValueError("Invalid verification arg_pattern") from None
        return value

    @field_validator("allowed_flags")
    @classmethod
    def valid_allowed_flags(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("Duplicate allowed flag")
        for flag in value:
            if (
                not flag
                or len(flag) > 128
                or not flag.startswith("-")
                or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in flag)
            ):
                raise ValueError("Invalid allowed flag")
        return value

    @field_validator("workspaces", mode="before")
    @classmethod
    def valid_command_workspaces(cls, value: object) -> list[Path] | None:
        if value is None:
            return None
        if not isinstance(value, list):
            raise ValueError("Workspaces must be a list")
        paths = []
        for item in value:
            if not isinstance(item, (str, Path)) or not Path(item).is_absolute():
                raise ValueError("Workspaces require absolute paths")
            paths.append(Path(item))
        if len(set(paths)) != len(paths):
            raise ValueError("Duplicate workspace")
        return paths

    @field_validator("allow_env")
    @classmethod
    def valid_allow_env(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("Duplicate environment variable")
        for name in value:
            if not _ENV.fullmatch(name):
                raise ValueError("Invalid environment variable reference")
        return value


class AppConfig(_Record):
    shared_scheduling: SharedSchedulingConfig | None = None
    timeout_profile: Literal["legacy", "development"] = "legacy"
    providers: dict[str, ProviderConfig] = Field(default_factory=dict)
    endpoints: dict[str, EndpointConfig] = Field(default_factory=dict)
    models: dict[str, ModelConfig] = Field(default_factory=dict)
    agents: dict[str, AgentConfig] = Field(default_factory=dict)
    monitoring: dict[str, PrometheusCollectorConfig] = Field(default_factory=dict)
    workspaces: list[Path] = Field(default_factory=list)
    allow_write: bool = False
    # Make files and directories a write delegation adds or modifies group-writable, so another user sharing the
    # workspace through group or ACL permissions can edit worker results (an ACL mask follows the group bits).
    workspace_group_writable: bool = False
    # "copy": write delegations run in a private copy of the workspace (dependency folders linked, .git left out) and
    # their changes are applied back afterwards, only to files unchanged since the job started. Callers can override
    # it per delegation with `isolate`.
    workspace_isolation: Literal["shared", "copy"] = "shared"
    max_parallel: int = Field(default=2, ge=1, le=64)
    timeout_seconds: float = Field(default=120.0, gt=0, le=3600)
    job_queue_timeout_seconds: float = Field(default=600.0, gt=0, le=3600, allow_inf_nan=False)
    job_wait_timeout_seconds: float = Field(default=600.0, gt=0, le=86400, allow_inf_nan=False)
    # Longest wait of one call, whatever the caller asks for. Below the client's own limit for a tool call, a long
    # wait ends as "still running" instead of an error.
    job_wait_limit_seconds: float = Field(default=86400.0, gt=0, le=86400, allow_inf_nan=False)
    job_cleanup_timeout_seconds: float = Field(default=10.0, gt=0, le=120, allow_inf_nan=False)
    worker_report_contract: bool = True
    verification_commands: dict[str, VerificationCommand] = Field(default_factory=dict)
    # Added to the built-in package prompt templates; an entry replaces a built-in of the same name.
    prompt_templates: dict[str, PromptTemplateConfig] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def apply_timeout_profile(cls, value: Any) -> Any:
        """Apply an explicit development profile without replacing operator overrides."""
        if not isinstance(value, dict):
            return value
        profile = value.get("timeout_profile", "development" if value.get("shared_scheduling") else "legacy")
        if profile != "development":
            return value

        def defaults(record: Any, limits: dict[str, float]) -> Any:
            if isinstance(record, _Record):
                record = record.model_dump(exclude_unset=True)
            return {**limits, **record} if isinstance(record, dict) else record

        result = {"timeout_profile": profile, "timeout_seconds": 600.0, **value}
        endpoints = result.get("endpoints")
        if isinstance(endpoints, dict):
            result["endpoints"] = {
                key: defaults(
                    endpoint,
                    {
                        "timeout_seconds": 600.0,
                        "connect_timeout_seconds": 10.0,
                        "read_timeout_seconds": 240.0,
                        "inactivity_timeout_seconds": 240.0,
                    },
                )
                for key, endpoint in endpoints.items()
            }
        agents = result.get("agents")
        if isinstance(agents, dict):
            result["agents"] = {
                key: defaults(agent, {"timeout_seconds": 600.0, "initialize_timeout_seconds": 60.0})
                for key, agent in agents.items()
            }
        return result

    @field_validator("workspaces", mode="before")
    @classmethod
    def valid_workspaces(cls, value: object) -> list[Path]:
        if not isinstance(value, list):
            raise ValueError("Workspaces must be a list")
        paths = []
        for item in value:
            if not isinstance(item, (str, Path)) or not Path(item).is_absolute():
                raise ValueError("Workspaces require absolute paths")
            paths.append(Path(item))
        if len(set(paths)) != len(paths):
            raise ValueError("Duplicate workspace")
        return paths

    @model_validator(mode="after")
    def valid_routes(self) -> AppConfig:
        if self.shared_scheduling is not None:
            shared = self.shared_scheduling
            for routes, registry_ids in (
                (shared.agents, self.agents.keys()),
                (shared.endpoints, self.endpoints.keys()),
                (shared.providers, self.providers.keys()),
            ):
                if not routes.keys() <= registry_ids:
                    raise ValueError("Unknown scheduled route")
            state = shared.state_directory.resolve()
            if any(state.is_relative_to(workspace.resolve()) for workspace in self.workspaces):
                raise ValueError("Keep scheduling state outside approved workspaces")
        for registry in (
            self.providers, self.endpoints, self.models, self.agents, self.verification_commands,
            self.prompt_templates,
        ):
            for key in registry:
                _identifier(key)
        approved_workspaces = [workspace.resolve() for workspace in self.workspaces]
        for command in self.verification_commands.values():
            if command.workspaces is not None:
                for item in command.workspaces:
                    resolved = item.resolve()
                    if not any(root != Path("/") and resolved.is_relative_to(root) for root in approved_workspaces):
                        raise ValueError("Verification workspaces must be a subset of approved workspaces")
        for endpoint in self.endpoints.values():
            if endpoint.provider not in self.providers:
                raise ValueError("Unknown endpoint provider")
            if self.providers[endpoint.provider].protocol not in API_PROTOCOLS:
                raise ValueError("Endpoint requires a supported API protocol")
        for key, collector in self.monitoring.items():
            _identifier(key)
            if collector.endpoint not in self.endpoints:
                raise ValueError("Unknown monitoring endpoint")
        for model in self.models.values():
            if model.provider not in self.providers:
                raise ValueError("Unknown model provider")
            if model.endpoint is not None:
                if model.endpoint not in self.endpoints:
                    raise ValueError("Unknown model endpoint")
                if self.endpoints[model.endpoint].provider != model.provider:
                    raise ValueError("Model and endpoint providers differ")
            elif self.providers[model.provider].protocol in API_PROTOCOLS:
                raise ValueError("API models require an endpoint")
        for agent in self.agents.values():
            route = AGENT_ROUTES[agent.backend]
            if route.uses_model_endpoint and not agent.models:
                raise ValueError("This agent requires explicit model routes")
            for model_id in agent.models:
                if model_id not in self.models:
                    raise ValueError("Unknown agent model")
                model = self.models[model_id]
                if route.uses_model_endpoint:
                    if model.endpoint is None or self.endpoints[model.endpoint].locality != agent.locality:
                        raise ValueError("Agent and endpoint locality differ")
                elif model.endpoint is not None:
                    raise ValueError("This agent requires a CLI model without an API endpoint")
        return self


class _StrictSafeLoader(yaml.SafeLoader):
    """Reject duplicate keys, aliases and unreasonably nested YAML."""

    def __init__(self, stream: str) -> None:
        super().__init__(stream)
        self._depth = 0
        self._nodes = 0

    def compose_node(self, parent: Node | None, index: Any) -> Node | None:
        self._depth += 1
        self._nodes += 1
        try:
            if self.check_event(AliasEvent) or self._depth > 32 or self._nodes > 20_000:
                raise ValueError("YAML aliases or excessive nesting are forbidden")
            return super().compose_node(parent, index)
        finally:
            self._depth -= 1

    def construct_mapping(self, node: MappingNode, deep: bool = False) -> dict[Hashable, object]:
        result: dict[Hashable, object] = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, str) or key in result:
                raise ValueError("YAML mapping keys must be unique strings")
            result[key] = self.construct_object(value_node, deep=deep)
        return result


def load_config(path: Path | str | None = None) -> AppConfig:
    """Read explicit YAML (or JSON); without a path, start with empty registries.

    Environment placeholders remain unresolved until the selected route is invoked.
    Validation errors deliberately omit input values, paths and parser excerpts.
    """
    selected = path if path is not None else os.environ.get("FRONTIEREASE_CONFIG", os.environ.get("INFERSPLICE_CONFIG"))
    if selected is None:
        return AppConfig()
    try:
        with Path(selected).open("rb") as source:
            raw = source.read(_MAX_CONFIG_BYTES + 1)
        if len(raw) > _MAX_CONFIG_BYTES:
            raise ValueError("Config too large")
        # SafeLoader subclass also rejects aliases, duplicate keys and excessive depth.
        data = yaml.load(raw.decode("utf-8"), Loader=_StrictSafeLoader)  # nosec B506
        if data is None:
            data = {}
        if not isinstance(data, dict):
            raise ValueError("Config must be a mapping")
        return AppConfig.model_validate(data)
    except FileNotFoundError:
        raise BackendError("config_not_found") from None
    except (OSError, UnicodeError, yaml.YAMLError, ValidationError, ValueError, RecursionError, TypeError):
        raise BackendError("invalid_config") from None


def resolve_model_name(model: ModelConfig) -> str:
    reference = _REFERENCE.fullmatch(model.name)
    value = os.environ.get(reference.group(1), "") if reference else model.name
    try:
        return _model_name(value)
    except ValueError:
        raise BackendError("missing_model_name" if not value else "invalid_model_name") from None


@dataclass(frozen=True)
class ResolvedEndpoint:
    provider_id: str
    base_url: str = field(repr=False)
    api_key: str | None = field(repr=False)
    locality: str
    timeout_seconds: float
    ca_file: Path | None = field(default=None, repr=False)
    tls_mode: Literal["verify", "pinned", "insecure-development"] = "verify"
    certificate_sha256: str | None = field(default=None, repr=False)
    # None means the operator did not configure an additional environment gate.
    insecure_tls_consent: bool | None = field(default=None, repr=False)
    connect_timeout_seconds: float | None = None
    read_timeout_seconds: float | None = None
    inactivity_timeout_seconds: float | None = None
    first_token_timeout_seconds: float | None = None


def resolve_endpoint(config: AppConfig, model_id: str, *, allow_external: bool = False) -> ResolvedEndpoint:
    model = config.models.get(model_id)
    if model is None:
        raise BackendError("unknown_model")
    if model.endpoint is None:
        raise BackendError("unsupported_backend")
    return resolve_endpoint_id(config, model.endpoint, allow_external=allow_external)


def resolve_endpoint_id(config: AppConfig, endpoint_id: str, *, allow_external: bool = False) -> ResolvedEndpoint:
    """Resolve one explicit route, shared by inference and optional monitoring."""
    endpoint = config.endpoints.get(endpoint_id)
    if endpoint is None:
        raise BackendError("unknown_endpoint")
    if not endpoint.enabled:
        raise BackendError("endpoint_disabled")
    if endpoint.locality == "external" and allow_external is not True:
        raise BackendError("external_permission_required")
    reference = _REFERENCE.fullmatch(endpoint.base_url)
    raw_url = os.environ.get(reference.group(1), "") if reference else endpoint.base_url
    if not raw_url:
        raise BackendError("missing_endpoint")
    try:
        base_url = validate_endpoint_url(raw_url, endpoint.locality)
    except ValueError:
        raise BackendError("invalid_endpoint") from None
    api_key = os.environ.get(endpoint.api_key_env) if endpoint.api_key_env else None
    if endpoint.api_key_env and not api_key:
        raise BackendError("missing_credentials")
    if api_key is not None and (len(api_key) > 16_384 or any(ord(char) < 33 or ord(char) > 126 for char in api_key)):
        raise BackendError("invalid_credentials")
    if urlsplit(base_url).scheme != "https" and (
        endpoint.ca_file_env
        or endpoint.tls_mode != "verify"
        or endpoint.certificate_sha256_env
        or endpoint.insecure_tls_consent_env
    ):
        raise BackendError("invalid_endpoint")
    ca_file = None
    if endpoint.ca_file_env:
        raw_ca = os.environ.get(endpoint.ca_file_env, "")
        if not raw_ca:
            raise BackendError("missing_ca_file")
        try:
            ca_file = Path(raw_ca)
            if (
                len(raw_ca) > 4096
                or any(ord(char) < 32 or ord(char) == 127 for char in raw_ca)
                or not ca_file.is_absolute()
                or not ca_file.is_file()
            ):
                raise ValueError("Invalid trust file")
            ca_file = ca_file.resolve(strict=True)
        except (OSError, ValueError, RuntimeError):
            raise BackendError("invalid_ca_file") from None
    certificate_sha256 = None
    if endpoint.certificate_sha256_env:
        certificate_sha256 = os.environ.get(endpoint.certificate_sha256_env, "")
        if not certificate_sha256:
            raise BackendError("missing_certificate_pin")
        if not re.fullmatch(r"[A-Fa-f0-9]{64}", certificate_sha256):
            raise BackendError("invalid_certificate_pin")
        certificate_sha256 = certificate_sha256.lower()
    insecure_tls_consent = None
    if endpoint.tls_mode == "insecure-development" and endpoint.insecure_tls_consent_env is not None:
        insecure_tls_consent = os.environ.get(endpoint.insecure_tls_consent_env) == "true"
        if not insecure_tls_consent:
            raise BackendError("insecure_tls_consent_required")
    return ResolvedEndpoint(
        endpoint.provider,
        base_url,
        api_key,
        endpoint.locality,
        endpoint.timeout_seconds,
        ca_file,
        endpoint.tls_mode,
        certificate_sha256,
        insecure_tls_consent,
        endpoint.connect_timeout_seconds or endpoint.timeout_seconds,
        endpoint.read_timeout_seconds or endpoint.timeout_seconds,
        endpoint.inactivity_timeout_seconds or endpoint.timeout_seconds,
        endpoint.first_token_timeout_seconds,
    )
