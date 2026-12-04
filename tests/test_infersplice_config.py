"""Configuration boundary tests use synthetic data and never read CLI credentials."""

import json

import pytest

from infersplice.config import AgentConfig, AppConfig, load_config, resolve_endpoint, resolve_model_name
from infersplice.errors import BackendError


def local_config():
    return {
        "providers": {"local": {"protocol": "openai-compatible"}},
        "endpoints": {"loopback": {"provider": "local", "base_url": "http://127.0.0.1:8000/v1"}},
        "models": {"qwen": {"name": "qwen-model", "provider": "local", "endpoint": "loopback"}},
        "agents": {"coder": {"backend": "opencode", "locality": "local", "models": ["qwen"]}},
    }


def write_config(tmp_path, data):
    path = tmp_path / "config.yaml"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def test_safe_empty_defaults(monkeypatch):
    monkeypatch.delenv("INFERSPLICE_CONFIG", raising=False)
    config = load_config()
    assert config.models == config.agents == config.endpoints == config.providers == {}
    assert config.workspaces == []
    assert config.allow_write is False


def test_distinct_registries_and_env_config(tmp_path, monkeypatch):
    path = write_config(tmp_path, local_config())
    monkeypatch.setenv("INFERSPLICE_CONFIG", str(path))
    config = load_config()
    assert config.models["qwen"].endpoint == "loopback"
    assert config.endpoints["loopback"].provider == "local"
    assert config.agents["coder"].models == ["qwen"]
    assert resolve_endpoint(config, "qwen").base_url == "http://127.0.0.1:8000/v1"


@pytest.mark.parametrize("url", ["http://127.0.0.1:8000/v1", "http://[::1]:8000/v1", "http://localhost:8000/v1"])
def test_loopback_urls_never_need_dns(tmp_path, url):
    data = local_config()
    data["endpoints"]["loopback"]["base_url"] = url
    resolved = resolve_endpoint(load_config(write_config(tmp_path, data)), "qwen")
    assert "localhost" not in resolved.base_url


@pytest.mark.parametrize(
    "url",
    [
        "http://example.test/v1",
        "http://192.168.1.1/v1",
        "http://0.0.0.0/v1",
        "http://127.0.0.1.example.test/v1",
        "http://2130706433/v1",
        "http://127.1/v1",
        "http://user:secret@127.0.0.1/v1",
        "file:///tmp/api",
        "http://127.0.0.1/v1?api_key=secret",
        "http://127.0.0.1/v1#secret",
        "http://[::1%25eth0]/v1",
        "http://127.0.0.1:0/v1",
        "http://127.0.0.1:65536/v1",
        "http://127.0.0.1\\@example.test/v1",
    ],
)
def test_non_loopback_and_ambiguous_urls_rejected(tmp_path, url):
    data = local_config()
    data["endpoints"]["loopback"]["base_url"] = url
    with pytest.raises(BackendError, match="invalid_config"):
        load_config(write_config(tmp_path, data))


@pytest.mark.parametrize(
    "mutation",
    [
        lambda data: data.update(allow_write="false"),
        lambda data: data.update(max_parallel=True),
        lambda data: data.update(fallback="cloud"),
        lambda data: data.update(workspaces=["relative"]),
        lambda data: data["models"]["qwen"].update(endpoint="missing"),
        lambda data: data["models"]["qwen"].update(provider="missing"),
        lambda data: data["endpoints"]["loopback"].update(provider="missing"),
        lambda data: data["endpoints"]["loopback"].update(api_key="embedded-secret"),
        lambda data: data["agents"]["coder"].update(models=["unknown"]),
        lambda data: data["agents"]["coder"].update(executable="python -c malicious"),
        lambda data: data["agents"]["coder"].update(args=["--unsafe"]),
        lambda data: data["agents"]["coder"].update(locality="external"),
        lambda data: data["agents"]["coder"].update(backend="codex"),
        lambda data: data["models"]["qwen"].update(context_window=12),
        lambda data: data["models"]["qwen"].update(input_cost_per_million=float("inf")),
        lambda data: data["models"]["qwen"].update(version="contains private prose"),
    ],
)
def test_invalid_config_is_redacted(tmp_path, mutation):
    data = local_config()
    mutation(data)
    with pytest.raises(BackendError) as raised:
        load_config(write_config(tmp_path, data))
    assert raised.value.code == "invalid_config"
    assert "embedded-secret" not in str(raised.value)


@pytest.mark.parametrize(
    "raw",
    ["models: {}\nmodels: {}", "providers: &a {}\nmodels: *a", "!!python/object:os.system {}", "[1,2]", "models: ["],
)
def test_yaml_duplicate_alias_object_and_invalid_root_rejected(tmp_path, raw):
    path = tmp_path / "bad.yaml"
    path.write_text(raw, encoding="utf-8")
    with pytest.raises(BackendError, match="invalid_config"):
        load_config(path)


def test_missing_config_is_controlled(tmp_path):
    with pytest.raises(BackendError, match="config_not_found"):
        load_config(tmp_path / "nonexistent.yaml")


def test_env_references_lazy_and_rechecked(tmp_path, monkeypatch):
    data = local_config()
    data["endpoints"]["loopback"].update(base_url="${TEST_LOCAL_URL}", api_key_env="TEST_LOCAL_KEY")
    data["models"]["qwen"]["name"] = "${TEST_MODEL_NAME}"
    config = load_config(write_config(tmp_path, data))
    with pytest.raises(BackendError, match="missing_endpoint"):
        resolve_endpoint(config, "qwen")
    monkeypatch.setenv("TEST_LOCAL_URL", "http://127.0.0.1:9000/v1")
    with pytest.raises(BackendError, match="missing_credentials"):
        resolve_endpoint(config, "qwen")
    monkeypatch.setenv("TEST_LOCAL_KEY", "synthetic-test-secret")
    endpoint = resolve_endpoint(config, "qwen")
    assert endpoint.api_key == "synthetic-test-secret"
    assert "synthetic-test-secret" not in repr(endpoint)
    assert "9000" not in repr(endpoint)
    monkeypatch.setenv("TEST_LOCAL_URL", "https://external.test/v1")
    with pytest.raises(BackendError, match="invalid_endpoint"):
        resolve_endpoint(config, "qwen")
    with pytest.raises(BackendError, match="missing_model_name"):
        resolve_model_name(config.models["qwen"])
    monkeypatch.setenv("TEST_MODEL_NAME", "org/qwen")
    assert resolve_model_name(config.models["qwen"]) == "org/qwen"


def test_external_permission_precedes_credentials_and_endpoint_resolution(tmp_path, monkeypatch):
    data = local_config()
    data["agents"] = {}
    data["endpoints"]["loopback"].update(
        locality="external", base_url="${TEST_EXTERNAL_URL}", api_key_env="TEST_EXTERNAL_KEY"
    )
    config = load_config(write_config(tmp_path, data))
    with pytest.raises(BackendError, match="external_permission_required"):
        resolve_endpoint(config, "qwen")
    monkeypatch.setenv("TEST_EXTERNAL_URL", "https://external.test/v1")
    monkeypatch.setenv("TEST_EXTERNAL_KEY", "synthetic-key")
    assert resolve_endpoint(config, "qwen", allow_external=True).locality == "external"


def test_endpoint_provider_consistency(tmp_path):
    data = local_config()
    data["providers"]["other"] = {}
    data["models"]["qwen"]["provider"] = "other"
    with pytest.raises(BackendError, match="invalid_config"):
        load_config(write_config(tmp_path, data))


def test_same_model_can_have_separate_local_and_external_routes(tmp_path):
    data = local_config()
    data["endpoints"]["cloud"] = {"provider": "local", "base_url": "https://external.test/v1", "locality": "external"}
    data["models"]["qwen-cloud"] = {"name": "qwen-model", "provider": "local", "endpoint": "cloud"}
    config = load_config(write_config(tmp_path, data))
    assert config.models["qwen"].name == config.models["qwen-cloud"].name
    with pytest.raises(BackendError, match="external_permission_required"):
        resolve_endpoint(config, "qwen-cloud")


def test_codex_cli_model_has_no_api_endpoint(tmp_path):
    data = {
        "providers": {"subscription": {"protocol": "cli"}},
        "models": {"codex-default": {"name": "default", "provider": "subscription"}},
        "agents": {"codex": {"backend": "codex", "models": ["codex-default"]}},
    }
    config = load_config(write_config(tmp_path, data))
    assert config.agents["codex"].locality == "external"
    with pytest.raises(BackendError, match="unsupported_backend"):
        resolve_endpoint(config, "codex-default")


def test_empty_app_config_programmatic():
    assert AppConfig().model_dump()["max_parallel"] == 2


def test_codex_cannot_silently_ignore_an_external_endpoint(tmp_path):
    data = local_config()
    data["endpoints"]["loopback"].update(base_url="https://api.test/v1", locality="external")
    data["agents"]["coder"].update(backend="codex", locality="external")
    with pytest.raises(BackendError, match="invalid_config"):
        load_config(write_config(tmp_path, data))


def test_declared_credentials_never_accept_header_injection(tmp_path, monkeypatch):
    data = local_config()
    data["endpoints"]["loopback"]["api_key_env"] = "SYNTHETIC_TEST_KEY"
    config = load_config(write_config(tmp_path, data))
    monkeypatch.setenv("SYNTHETIC_TEST_KEY", "key\r\nX-Injected: value")
    with pytest.raises(BackendError, match="invalid_credentials"):
        resolve_endpoint(config, "qwen")


def test_actual_yaml_and_oversized_config(tmp_path):
    path = tmp_path / "actual.yaml"
    path.write_text("workspaces: []\nallow_write: false\nmax_parallel: 3\n", encoding="utf-8")
    assert load_config(path).max_parallel == 3
    path.write_bytes(b"#" + b"x" * 1_048_576)
    with pytest.raises(BackendError, match="invalid_config"):
        load_config(path)


def test_timeout_profiles_preserve_legacy_defaults_and_opt_in_to_development(tmp_path):
    data = local_config()
    legacy = load_config(write_config(tmp_path, data))
    assert legacy.timeout_profile == "legacy"
    assert legacy.timeout_seconds == legacy.endpoints["loopback"].timeout_seconds == 120
    assert legacy.agents["coder"].timeout_seconds == 120
    assert legacy.agents["coder"].initialize_timeout_seconds == 30
    assert resolve_endpoint(legacy, "qwen").connect_timeout_seconds == 120

    data["timeout_profile"] = "development"
    selected = load_config(write_config(tmp_path, data))
    endpoint = resolve_endpoint(selected, "qwen")
    assert selected.timeout_seconds == endpoint.timeout_seconds == selected.agents["coder"].timeout_seconds == 600
    assert selected.agents["coder"].initialize_timeout_seconds == 60
    assert (endpoint.connect_timeout_seconds, endpoint.read_timeout_seconds, endpoint.inactivity_timeout_seconds) == (
        10,
        240,
        240,
    )
    assert selected.endpoints["loopback"].tls_mode == "verify"
    assert selected.allow_write is False


def test_development_profile_preserves_explicit_overrides_and_input():
    data = local_config()
    data.update(timeout_profile="development", timeout_seconds=1800.0)
    data["endpoints"]["loopback"].update(timeout_seconds=1200.0, connect_timeout_seconds=3.0, read_timeout_seconds=None)
    data["agents"]["coder"].update(timeout_seconds=900.0, initialize_timeout_seconds=80.0)
    selected = AppConfig.model_validate(data)
    endpoint = resolve_endpoint(selected, "qwen")
    assert selected.timeout_seconds == 1800
    assert selected.agents["coder"].timeout_seconds == 900
    assert selected.agents["coder"].initialize_timeout_seconds == 80
    assert endpoint.timeout_seconds == endpoint.read_timeout_seconds == 1200
    assert endpoint.connect_timeout_seconds == 3
    assert endpoint.inactivity_timeout_seconds == 240
    assert "inactivity_timeout_seconds" not in data["endpoints"]["loopback"]


def test_development_profile_handles_validated_records():
    legacy = AppConfig.model_validate(local_config())
    agent = legacy.agents["coder"].model_copy(update={"timeout_seconds": 900.0})
    selected = AppConfig(
        timeout_profile="development",
        providers=legacy.providers,
        endpoints=legacy.endpoints,
        models=legacy.models,
        agents={"coder": agent},
    )
    assert selected.endpoints["loopback"].timeout_seconds == 600
    assert selected.agents["coder"].timeout_seconds == 900
    assert selected.agents["coder"].initialize_timeout_seconds == 60


@pytest.mark.parametrize("value", [0, -1, True, "60", float("nan"), float("inf"), 3600.1])
def test_invalid_acp_initialization_budget_is_rejected(value):
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        AgentConfig(backend="codex", initialize_timeout_seconds=value)


@pytest.mark.parametrize("mutation", [{"timeout_profile": "unknown"}, {"endpoints": []}, {"agents": []}])
def test_invalid_development_profile_config_is_redacted(tmp_path, mutation):
    with pytest.raises(BackendError, match="invalid_config"):
        load_config(write_config(tmp_path, {"timeout_profile": "development", **mutation}))


def test_first_token_timeout_validation_and_resolution(tmp_path):
    from pydantic import ValidationError

    from infersplice.config import EndpointConfig

    data = local_config()
    data["endpoints"]["loopback"].update(
        timeout_seconds=10.0, read_timeout_seconds=8.0, first_token_timeout_seconds=5.0
    )
    resolved = resolve_endpoint(load_config(write_config(tmp_path, data)), "qwen")
    assert resolved.first_token_timeout_seconds == 5.0

    with pytest.raises(ValidationError, match="first_token_timeout_seconds cannot exceed timeout_seconds"):
        EndpointConfig(
            provider="local",
            base_url="http://127.0.0.1:8000/v1",
            timeout_seconds=10,
            first_token_timeout_seconds=11,
        )

    with pytest.raises(ValidationError, match="read_timeout_seconds must be at least first_token_timeout_seconds"):
        EndpointConfig(
            provider="local",
            base_url="http://127.0.0.1:8000/v1",
            timeout_seconds=10,
            read_timeout_seconds=4,
            first_token_timeout_seconds=5,
        )

    for bad_value in (0, -1, True, float("nan"), 3600.1):
        with pytest.raises(ValidationError):
            EndpointConfig(
                provider="local",
                base_url="http://127.0.0.1:8000/v1",
                timeout_seconds=3600,
                first_token_timeout_seconds=bad_value,
            )
