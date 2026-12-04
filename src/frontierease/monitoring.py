"""Optional fixed-target Prometheus observations; never part of inference dispatch."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import math
import re
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, NoReturn
from urllib.parse import urlsplit, urlunsplit

import httpx

from .config import AppConfig, ResolvedEndpoint, load_config, resolve_endpoint_id
from .errors import BackendError
from .measurements import DataQuality, MetricSample, utc_now, with_freshness
from .monitoring_config import PrometheusCollectorConfig, PrometheusMapping
from .tls import endpoint_ssl_context

_NAME = re.compile(r"([A-Za-z_:][A-Za-z0-9_:]*)")
_LABEL = re.compile(r'\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*("(?:[^"\\]|\\[\\n"])*")\s*(,|(?=\}))')
_MAX_LINE_BYTES = 8192


@dataclass(frozen=True)
class MonitoringBatch:
    source_id: str
    observed_at: str
    status: str
    samples: tuple[MetricSample, ...]
    error_code: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_id": self.source_id,
            "observed_at": self.observed_at,
            "status": self.status,
            "error_code": self.error_code,
            "samples": [sample.to_dict() for sample in self.samples],
        }


@dataclass(frozen=True)
class _Point:
    value: int | float | None
    observed_at: str
    quality: DataQuality = "measured"


def _point(tail: str, now: str) -> tuple[dict[str, str], _Point]:
    """Parse the scalar subset only; histogram/exemplar semantics are not inferred."""
    labels: dict[str, str] = {}
    if tail.startswith("{"):
        position = 1
        while True:
            if position < len(tail) and tail[position] == "}":
                tail = tail[position + 1 :]
                break
            match = _LABEL.match(tail, position)
            if match is None or match[1] in labels or len(labels) >= 32:
                raise ValueError("Invalid labels")
            labels[match[1]] = json.loads(match[2])
            if len(labels[match[1]]) > 256:
                raise ValueError("Label too long")
            position = match.end()
    pieces = tail.split()
    if len(pieces) not in (1, 2):
        raise ValueError("Invalid scalar")
    value: int | float = int(pieces[0]) if re.fullmatch(r"[+-]?\d+", pieces[0]) else float(pieces[0])
    if abs(value) > 1e308 or not math.isfinite(value):
        raise ValueError("Nonfinite scalar")
    observed = now
    if len(pieces) == 2:
        timestamp = float(pieces[1]) / 1000
        if not math.isfinite(timestamp):
            raise ValueError("Invalid timestamp")
        observed = datetime.fromtimestamp(timestamp, timezone.utc).isoformat()
    return labels, _Point(value, observed)


def _sample(mapping: PrometheusMapping, source_id: str, point: _Point) -> MetricSample:
    return MetricSample(
        mapping.metric,
        point.value,
        mapping.unit,
        "monitoring",
        source_id,
        "server",
        mapping.semantic_type,
        mapping.semantics,
        point.observed_at,
        scope_id=mapping.scope_id,
        quality=point.quality,
    )


def normalize_prometheus(
    text: str, selected: PrometheusCollectorConfig, *, observed_at: str
) -> tuple[MetricSample, ...]:
    """Select fixed names and labels, then discard raw labels and all unmapped fields."""
    points: list[list[_Point]] = [[] for _ in selected.mappings]
    known = {mapping.source_metric for mapping in selected.mappings}
    for line in text.splitlines():
        if len(line.encode("utf-8")) > _MAX_LINE_BYTES:
            raise BackendError("monitoring_line_limit")
        if not line or line.startswith("#"):
            continue
        match = _NAME.match(line)
        if match is None or match[1] not in known:
            continue
        try:
            labels, point = _point(line[match.end() :], observed_at)
        except (ValueError, OverflowError, OSError):
            labels, point = {}, _Point(None, observed_at, "invalid")
        for index, mapping in enumerate(selected.mappings):
            if mapping.source_metric == match[1] and (
                point.quality == "invalid" or all(labels.get(key) == value for key, value in mapping.labels.items())
            ):
                points[index].append(point)
    result = []
    for mapping, values in zip(selected.mappings, points, strict=True):
        if not values:
            point = _Point(None, observed_at, "missing")
        elif any(value.quality == "invalid" for value in values) or (
            mapping.aggregation == "single" and len(values) != 1
        ):
            point = _Point(None, observed_at, "invalid")
        else:
            raw = sum(value.value for value in values if value.value is not None)
            value = raw if mapping.scale == 1 else raw * mapping.scale
            valid = abs(value) <= 1e308 and math.isfinite(value)
            valid = valid and (mapping.min_value is None or value >= mapping.min_value)
            valid = valid and (mapping.max_value is None or value <= mapping.max_value)
            point = _Point(
                value if valid else None, min(item.observed_at for item in values), "measured" if valid else "invalid"
            )
        try:
            sample = _sample(mapping, selected.source_id, point)
        except ValueError:
            sample = _sample(mapping, selected.source_id, _Point(None, point.observed_at, "invalid"))
        result.append(with_freshness(sample, now=observed_at, max_age_seconds=selected.max_age_seconds))
    return tuple(result)


class PrometheusCollector:
    """One explicitly enabled, read-only origin/path; failures never reach inference."""

    def __init__(self, config: AppConfig, collector_id: str, *, allow_external: bool = False) -> None:
        self.config = config
        self.selected = config.monitoring.get(collector_id)
        if self.selected is None:
            raise BackendError("unknown_monitoring_collector")
        self.allow_external = allow_external
        self._previous: dict[tuple[str, str | None], MetricSample] = {}

    async def sample(self, *, client: httpx.AsyncClient | None = None) -> MonitoringBatch:
        selected = self.selected
        if selected is None:
            raise BackendError("unknown_monitoring_collector")
        now = utc_now()
        missing = tuple(_sample(item, selected.source_id, _Point(None, now, "missing")) for item in selected.mappings)
        if not selected.enabled:
            return MonitoringBatch(selected.source_id, now, "disabled", missing)
        try:
            endpoint = resolve_endpoint_id(self.config, selected.endpoint, allow_external=self.allow_external)
            budget = min(self.config.timeout_seconds, endpoint.timeout_seconds, selected.timeout_seconds)
            async with asyncio.timeout(budget):
                text = await self._fetch(endpoint, budget, client)
            now = utc_now()
            samples = normalize_prometheus(text, selected, observed_at=now)
            checked = []
            for sample in samples:
                key = (sample.metric, sample.scope_id)
                previous = self._previous.get(key)
                if sample.quality == "measured" and sample.semantic_type == "counter":
                    self._previous[key] = sample
                    if (
                        previous is not None
                        and previous.value is not None
                        and sample.value is not None
                        and sample.value < previous.value
                    ):
                        sample = replace(sample, value=None, quality="reset")
                checked.append(sample)
            status = "complete" if all(sample.quality == "measured" for sample in checked) else "partial"
            return MonitoringBatch(selected.source_id, now, status, tuple(checked))
        except (TimeoutError, httpx.TimeoutException):
            code = "monitoring_timeout"
        except httpx.HTTPError:
            code = "monitoring_unreachable"
        except BackendError as exc:
            code = exc.code
        except (ValueError, OverflowError, UnicodeError):
            code = "invalid_monitoring_response"
        return MonitoringBatch(selected.source_id, now, "unavailable", missing, code)

    async def _fetch(self, endpoint: ResolvedEndpoint, budget: float, client: httpx.AsyncClient | None) -> str:
        context = endpoint_ssl_context(endpoint)
        connect = min(budget, endpoint.connect_timeout_seconds or endpoint.timeout_seconds)
        read = min(budget, endpoint.read_timeout_seconds or endpoint.timeout_seconds)
        idle = min(budget, endpoint.inactivity_timeout_seconds or endpoint.timeout_seconds)
        timeout = httpx.Timeout(connect=connect, read=read, write=idle, pool=connect)
        if client is None:
            async with httpx.AsyncClient(
                verify=context,
                trust_env=False,
                follow_redirects=False,
                timeout=timeout,
                limits=httpx.Limits(max_connections=1, max_keepalive_connections=0),
            ) as owned:
                return await self._fetch(endpoint, budget, owned)
        parts = urlsplit(endpoint.base_url)
        selected = self.selected
        if selected is None:
            raise BackendError("unknown_monitoring_collector")
        url = urlunsplit((parts.scheme, parts.netloc, selected.path, "", ""))
        headers = {"Accept": "text/plain; version=0.0.4"}
        if endpoint.api_key:
            headers["Authorization"] = f"Bearer {endpoint.api_key}"
        async with client.stream("GET", url, headers=headers, timeout=timeout, follow_redirects=False) as response:
            if 300 <= response.status_code < 400:
                raise BackendError("redirect_rejected")
            if response.status_code in {401, 403}:
                raise BackendError("authentication_failed")
            if response.status_code in {404, 405, 501}:
                raise BackendError("monitoring_not_available")
            if response.status_code == 429:
                raise BackendError("rate_limited")
            if not 200 <= response.status_code < 300:
                raise BackendError("monitoring_http_error")
            media = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
            if media not in {"text/plain", "application/openmetrics-text"}:
                # Do not consume a JSON monitor response that might contain
                # third-party requests, prompt text, histories or configuration.
                raise BackendError("monitoring_content_type")
            chunks, size = [], 0
            body = response.aiter_bytes()
            while True:
                try:
                    chunk = await asyncio.wait_for(body.__anext__(), min(read, idle))
                except StopAsyncIteration:
                    break
                size += len(chunk)
                if size > selected.max_response_bytes:
                    raise BackendError("monitoring_response_limit")
                chunks.append(chunk)
            try:
                return b"".join(chunks).decode("utf-8")
            except UnicodeError:
                raise BackendError("invalid_monitoring_response") from None


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        self.exit(2, '{"error": "invalid_arguments"}\n')


async def _run(config: AppConfig, collector_id: str, allow_external: bool, samples: int, interval: float) -> int:
    collector = PrometheusCollector(config, collector_id, allow_external=allow_external)
    failed = False
    for index in range(samples):
        if index:
            await asyncio.sleep(interval)
        batch = await collector.sample()
        print(json.dumps(batch.to_dict(), sort_keys=True, allow_nan=False), flush=True)
        failed = failed or batch.status == "unavailable"
    return 1 if failed else 0


def main(argv: list[str] | None = None) -> int:
    parser = _Parser(prog="frontierease-monitor", description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--collector", required=True)
    parser.add_argument("--allow-external", action="store_true")
    parser.add_argument("--samples", type=int, default=1)
    parser.add_argument("--interval", type=float, default=15)
    args = parser.parse_args(argv)
    previous_logging = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        if not args.config.is_absolute() or not 1 <= args.samples <= 16 or not 5 <= args.interval <= 300:
            raise BackendError("invalid_monitoring_arguments")
        return asyncio.run(
            _run(load_config(args.config), args.collector, args.allow_external, args.samples, args.interval)
        )
    except BackendError as exc:
        print(json.dumps({"error": exc.code}, sort_keys=True))
    except KeyboardInterrupt:
        return 130
    except Exception:
        print('{"error": "monitoring_failed"}')
    finally:
        logging.disable(previous_logging)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
