"""Monitoring failure paths must stay bounded, fixed-target and payload-free."""

import asyncio
import json
import logging
from unittest.mock import AsyncMock

import httpx
import pytest
from pydantic import ValidationError

from infersplice import monitoring
from infersplice.config import AppConfig
from infersplice.monitoring import MonitoringBatch, PrometheusCollector
from tests.test_infersplice_monitoring import config as base_config


def configured(**options):
    raw = base_config().model_dump()
    raw["monitoring"]["test"].update(options)
    return AppConfig.model_validate(raw)


class UnreadableBody(httpx.AsyncByteStream):
    async def __aiter__(self):
        pytest.fail("A rejected monitoring response must never be consumed")
        yield b""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,code",
    [
        (401, "authentication_failed"),
        (403, "authentication_failed"),
        (404, "monitoring_not_available"),
        (405, "monitoring_not_available"),
        (501, "monitoring_not_available"),
        (429, "rate_limited"),
        (500, "monitoring_http_error"),
    ],
)
async def test_http_failures_do_not_read_private_bodies_or_raise_into_inference(status, code):
    def endpoint(request):
        return httpx.Response(status, headers={"content-type": "text/plain"}, stream=UnreadableBody())

    async with httpx.AsyncClient(transport=httpx.MockTransport(endpoint)) as client:
        result = await PrometheusCollector(base_config(), "test").sample(client=client)
    assert result.status == "unavailable" and result.error_code == code
    assert all(sample.value is None and sample.quality == "missing" for sample in result.samples)


@pytest.mark.asyncio
async def test_injected_client_cannot_follow_monitoring_redirect_to_another_origin():
    requests = []

    def endpoint(request):
        requests.append(str(request.url))
        if len(requests) == 1:
            return httpx.Response(302, headers={"location": "http://127.0.0.2:8000/unselected"})
        return httpx.Response(
            200, headers={"content-type": "text/plain"}, text="server:tokens_total 7\nengine_queue 0\n"
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(endpoint), follow_redirects=True) as client:
        result = await PrometheusCollector(base_config(), "test").sample(client=client)
    assert requests == ["http://127.0.0.1:8000/metrics"]
    assert result.status == "unavailable" and result.error_code == "redirect_rejected"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,code", [("utf8", "invalid_monitoring_response"), ("size", "monitoring_response_limit")])
async def test_invalid_or_oversized_metrics_remain_unavailable_without_copying_response(kind, code):
    consumed = []

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            if kind == "utf8":
                yield b"\xffsynthetic-private-canary"
                return
            for index in range(3):
                consumed.append(index)
                assert index < 2, "Stop reading when the configured response limit is exceeded"
                yield b"#" * 600

    transport = httpx.MockTransport(
        lambda request: httpx.Response(200, headers={"content-type": "text/plain"}, stream=Body())
    )
    async with httpx.AsyncClient(transport=transport) as client:
        result = await PrometheusCollector(configured(max_response_bytes=1024), "test").sample(client=client)
    assert result.status == "unavailable" and result.error_code == code
    assert "private" not in repr(result.to_dict())
    if kind == "size":
        assert consumed == [0, 1]


@pytest.mark.asyncio
async def test_no_progress_body_expires_without_publishing_a_partial_measurement():
    class StalledBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"server:tokens_total 7\n"
            await asyncio.sleep(10)

    transport = httpx.MockTransport(
        lambda request: httpx.Response(200, headers={"content-type": "text/plain"}, stream=StalledBody())
    )
    raw = configured(timeout_seconds=0.1).model_dump()
    raw["endpoints"]["selected"].update(read_timeout_seconds=0.02, inactivity_timeout_seconds=0.01)
    async with httpx.AsyncClient(transport=transport) as client:
        result = await PrometheusCollector(AppConfig.model_validate(raw), "test").sample(client=client)
    assert result.status == "unavailable" and result.error_code == "monitoring_timeout"
    assert all(sample.quality == "missing" and sample.value is None for sample in result.samples)


@pytest.mark.asyncio
async def test_cancellation_propagates_and_does_not_turn_into_backend_unavailability():
    started = asyncio.Event()

    async def endpoint(request):
        started.set()
        await asyncio.Event().wait()

    async with httpx.AsyncClient(transport=httpx.MockTransport(endpoint)) as client:
        task = asyncio.create_task(PrometheusCollector(base_config(), "test").sample(client=client))
        await asyncio.wait_for(started.wait(), 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


@pytest.mark.asyncio
async def test_owned_client_uses_only_selected_credentials_fixed_path_and_bounded_transport(monkeypatch):
    raw = base_config().model_dump()
    raw["endpoints"]["selected"].update(api_key_env="SYNTHETIC_MONITOR_KEY", connect_timeout_seconds=0.4)
    monkeypatch.setenv("SYNTHETIC_MONITOR_KEY", "synthetic-selected-key")
    monkeypatch.setenv("HTTP_PROXY", "http://192.0.2.1:9")
    real_client = httpx.AsyncClient
    clients, settings = [], []

    def endpoint(request):
        assert str(request.url) == "http://127.0.0.1:8000/metrics"
        assert request.headers["authorization"] == "Bearer synthetic-selected-key"
        return httpx.Response(
            200, headers={"content-type": "text/plain"}, text="server:tokens_total 7\nengine_queue 0\n"
        )

    def factory(**kwargs):
        settings.append(kwargs)
        client = real_client(transport=httpx.MockTransport(endpoint), **kwargs)
        clients.append(client)
        return client

    monkeypatch.setattr(monitoring.httpx, "AsyncClient", factory)
    result = await PrometheusCollector(AppConfig.model_validate(raw), "test").sample()
    assert result.status == "complete"
    assert len(clients) == 1 and clients[0].is_closed
    assert settings[0]["trust_env"] is False and settings[0]["follow_redirects"] is False
    assert settings[0]["timeout"].connect == 0.4
    assert settings[0]["limits"].max_connections == 1
    assert "synthetic-selected-key" not in repr(result.to_dict())


@pytest.mark.parametrize(
    "arguments,code",
    [
        (
            ["--config", "relative/private.json", "--collector", "synthetic-private-canary"],
            "invalid_monitoring_arguments",
        ),
        (["--config", "/synthetic-private-canary/missing.json", "--collector", "test"], "config_not_found"),
        (
            ["--config", "/synthetic/config.json", "--collector", "test", "--samples", "17"],
            "invalid_monitoring_arguments",
        ),
    ],
)
def test_monitoring_cli_errors_preserve_logging_state_and_hide_configuration_values(arguments, code, capsys):
    previous = logging.root.manager.disable
    assert monitoring.main(arguments) == 1
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {"error": code}
    assert "private" not in captured.out + captured.err
    assert logging.root.manager.disable == previous


def test_monitoring_cli_argument_parser_never_echoes_unknown_payload(capsys):
    with pytest.raises(SystemExit) as failure:
        monitoring.main(
            ["--config", "/synthetic/config.json", "--collector", "test", "--unknown", "synthetic-private-canary"]
        )
    assert failure.value.code == 2
    assert capsys.readouterr().err == '{"error": "invalid_arguments"}\n'


@pytest.mark.parametrize(
    "failure,expected,body",
    [(KeyboardInterrupt(), 130, ""), (RuntimeError("synthetic-private-canary"), 1, '{"error": "monitoring_failed"}\n')],
)
def test_monitoring_cli_interrupt_and_unexpected_failure_do_not_leak_payload_or_logging_state(
    monkeypatch, capsys, failure, expected, body
):
    monkeypatch.setattr(monitoring, "load_config", lambda path: base_config())
    monkeypatch.setattr(monitoring, "_run", AsyncMock(side_effect=failure))
    previous = logging.root.manager.disable
    assert monitoring.main(["--config", "/synthetic/config.json", "--collector", "test"]) == expected
    captured = capsys.readouterr()
    assert captured.out == body and captured.err == ""
    assert logging.root.manager.disable == previous


@pytest.mark.asyncio
async def test_repeated_monitoring_bounds_polling_and_keeps_unavailable_status(monkeypatch, capsys):
    batches = iter(
        [
            MonitoringBatch("synthetic", "2026-12-03T00:00:00+00:00", "partial", ()),
            MonitoringBatch("synthetic", "2026-12-03T00:00:05+00:00", "unavailable", (), "monitoring_timeout"),
        ]
    )
    sample = AsyncMock(side_effect=lambda: next(batches))
    collector = type("Collector", (), {"sample": sample})()
    monkeypatch.setattr(monitoring, "PrometheusCollector", lambda *args, **kwargs: collector)
    sleep = AsyncMock()
    monkeypatch.setattr(monitoring.asyncio, "sleep", sleep)
    assert await monitoring._run(base_config(), "test", False, 2, 5) == 1
    assert sample.await_count == 2
    sleep.assert_awaited_once_with(5)
    rows = [json.loads(row) for row in capsys.readouterr().out.splitlines()]
    assert [row["status"] for row in rows] == ["partial", "unavailable"]


@pytest.mark.parametrize(
    "field,value",
    [
        ("path", "//unselected.example/metrics"),
        ("path", "/metrics/../private"),
        ("source_id", "private prompt"),
        ("endpoint", "private/path"),
    ],
)
def test_monitoring_configuration_rejects_origin_escape_and_unbounded_identifiers(field, value):
    with pytest.raises(ValidationError):
        configured(**{field: value})
