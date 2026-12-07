"""Collector: file ingestion and the loopback OTLP/JSON receiver."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from collections.abc import Iterator
from pathlib import Path

import pytest

from frontierease.usage.collector import ingest_file, make_server
from frontierease.usage.ledger import UsageLedger

FIXTURES = Path(__file__).parent / "fixtures" / "usage"


@pytest.fixture
def ledger(tmp_path: Path) -> UsageLedger:
    return UsageLedger(tmp_path / "usage" / "usage.sqlite3")


@pytest.fixture
def server(ledger: UsageLedger) -> Iterator[str]:
    httpd = make_server(ledger)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()
    httpd.server_close()


def _post(url: str, body: bytes, content_type: str = "application/json") -> int:
    request = urllib.request.Request(url, data=body, headers={"Content-Type": content_type}, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status
    except urllib.error.HTTPError as error:
        return error.code


@pytest.mark.parametrize(
    ("name", "fmt", "count"),
    [
        ("claude_otlp_logs.json", "claude-otlp", 1),
        ("codex_otlp_logs.json", "codex-otlp", 2),
        ("claude_result.json", "claude-result", 1),
        ("codex_exec.jsonl", "codex-exec", 1),
    ],
)
def test_ingest_fixture_then_reingest_is_duplicate(ledger: UsageLedger, name: str, fmt: str, count: int) -> None:
    assert ingest_file(FIXTURES / name, fmt, ledger) == (count, 0)
    assert ingest_file(FIXTURES / name, fmt, ledger) == (0, count)


def test_ingest_rejects_garbage_without_echo(ledger: UsageLedger, tmp_path: Path) -> None:
    bad = tmp_path / "bad.json"
    bad.write_text("secret-not-json")
    with pytest.raises(ValueError) as raised:
        ingest_file(bad, "claude-otlp", ledger)
    assert "secret" not in str(raised.value)


def test_logs_endpoint_stores_and_dedupes(server: str, ledger: UsageLedger) -> None:
    body = (FIXTURES / "claude_otlp_logs.json").read_bytes()
    payload = json.dumps(json.loads(body)[0]).encode()
    assert _post(server + "/v1/logs", payload) == 200
    assert _post(server + "/v1/logs", payload) == 200
    assert len(ledger.events()) == 1


def test_concurrent_identical_posts_dedupe(server: str, ledger: UsageLedger) -> None:
    payload = json.dumps(json.loads((FIXTURES / "codex_otlp_logs.json").read_bytes())[0]).encode()
    threads = [threading.Thread(target=_post, args=(server + "/v1/logs", payload)) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(ledger.events()) == 1


def test_protocol_limits(server: str, ledger: UsageLedger) -> None:
    assert _post(server + "/v1/logs", b"{}", "application/x-protobuf") == 415
    assert _post(server + "/v1/logs", b"not json") == 400
    assert _post(server + "/v1/logs", b" " * (1024 * 1024 + 10)) == 413
    assert _post(server + "/v1/other", b"{}") == 404
    assert ledger.events() == []


def test_metrics_are_acknowledged_but_never_stored(server: str, ledger: UsageLedger) -> None:
    assert _post(server + "/v1/metrics", b'{"resourceMetrics":[]}') == 200
    assert _post(server + "/v1/traces", b"{}") == 200
    assert ledger.events() == []


def test_get_is_not_allowed(server: str) -> None:
    with pytest.raises(urllib.error.HTTPError) as raised:
        urllib.request.urlopen(server + "/v1/logs", timeout=5)
    assert raised.value.code == 405


def test_non_loopback_host_rejected(ledger: UsageLedger) -> None:
    with pytest.raises(ValueError):
        make_server(ledger, host="0.0.0.0")
