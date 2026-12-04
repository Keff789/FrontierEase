"""Pinned native model contracts for generic OpenAI-compatible routes."""

import pytest

from infersplice.cli import _opencode_config
from infersplice.config import ModelConfig, ResolvedEndpoint


def definition(tmp_path, **values):
    model = ModelConfig(name="served-id", provider="self-hosted", **values)
    selected = ResolvedEndpoint("selected", "http://127.0.0.1:19000/v1", None, "local", 600)
    return _opencode_config(model, selected, tmp_path, False)["provider"]["infersplice"]["models"]["served-id"]


def test_omitted_limits_preserve_native_defaults(tmp_path):
    assert definition(tmp_path) == {"name": "served-id"}


@pytest.mark.parametrize(
    "values,expected",
    [
        ({"max_output_tokens": 2048}, {"context": 0, "output": 2048}),
        ({"context_window": 32768}, {"context": 32768, "output": 1024}),
        ({"context_window": 65536, "max_output_tokens": 8192}, {"context": 65536, "output": 8192}),
    ],
)
def test_only_configured_model_limits_reach_native_runtime(tmp_path, values, expected):
    assert definition(tmp_path, **values)["limit"] == expected


@pytest.mark.parametrize("thinking", ["enabled", "disabled"])
def test_explicit_thinking_is_a_native_model_option(tmp_path, thinking):
    model = definition(tmp_path, thinking=thinking)
    assert model["options"] == {"thinking": {"type": thinking}}
    if thinking == "enabled":
        assert model["reasoning"] is True
        assert model["interleaved"] == {"field": "reasoning_content"}
    else:
        assert "reasoning" not in model and "interleaved" not in model
