import httpx
import pytest

from infersplice.config import AppConfig
from infersplice.monitoring import PrometheusCollector


def config(*, enabled=True, external=False):
    return AppConfig.model_validate(
        {
            "providers": {"api": {}},
            "endpoints": {
                "selected": {
                    "provider": "api",
                    "base_url": "https://monitor.example/v1" if external else "http://127.0.0.1:8000/v1",
                    "locality": "external" if external else "local",
                }
            },
            "monitoring": {
                "test": {
                    "endpoint": "selected",
                    "source_id": "test",
                    "path": "/metrics",
                    "enabled": enabled,
                    "mappings": [
                        {
                            "source_metric": "server:tokens_total",
                            "metric": "output_tokens",
                            "unit": "tokens",
                            "semantic_type": "counter",
                            "semantics": "generated_tokens",
                        },
                        {
                            "source_metric": "engine_queue",
                            "metric": "request_queue",
                            "unit": "count",
                            "semantics": "waiting_requests",
                        },
                    ],
                }
            },
        }
    )


@pytest.mark.asyncio
async def test_fixed_mapping_excludes_labels_and_supports_distinct_metric_names_and_reset():
    values = iter([8, 2])

    def handler(request):
        assert request.method == "GET" and request.url.path == "/metrics"
        assert request.headers["accept"].startswith("text/plain")
        return httpx.Response(
            200,
            headers={"content-type": "text/plain"},
            text=(
                f'server:tokens_total{{model_name="private-fixture",device="gpu"}} {next(values)}\n'
                'engine_queue 0\nignored_secret{label="private-payload"} 1\n'
            ),
        )

    collector = PrometheusCollector(config(), "test")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        one = await collector.sample(client=client)
        two = await collector.sample(client=client)
    assert one.status == "complete"
    assert [sample.value for sample in one.samples] == [8, 0]
    assert all(sample.scope == "server" and sample.correlation.task_id is None for sample in one.samples)
    assert "private" not in repr(one.to_dict())
    assert two.samples[0].quality == "reset" and two.samples[0].value is None


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["disabled", "denied", "unreachable", "mixed", "invalid", "redirect"])
async def test_monitoring_degrades_without_polling_or_leaking(kind):
    calls = []

    class SensitiveBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            pytest.fail("The collector must not read a non-metrics response")
            yield b""

    def handler(request):
        calls.append(request)
        if kind == "unreachable":
            raise httpx.ConnectError("private diagnostic")
        if kind == "mixed":
            return httpx.Response(200, headers={"content-type": "application/json"}, stream=SensitiveBody())
        if kind == "redirect":
            return httpx.Response(302, headers={"location": "https://unexpected.invalid"}, stream=SensitiveBody())
        return httpx.Response(200, content="server:tokens_total NaN\n", headers={"content-type": "text/plain"})

    collector = PrometheusCollector(config(enabled=kind != "disabled", external=kind == "denied"), "test")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await collector.sample(client=client)
    assert len(calls) == (0 if kind in {"disabled", "denied"} else 1)
    assert result.status == {"disabled": "disabled", "invalid": "partial"}.get(kind, "unavailable")
    assert result.samples[0].quality == ("invalid" if kind == "invalid" else "missing")
    assert result.samples[1].value is None
    assert "private" not in repr(result.to_dict())
