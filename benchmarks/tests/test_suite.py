"""Validate trusted fixture/verifier pairs without starting real agents."""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

BENCHMARKS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BENCHMARKS))
import run  # noqa: E402
import verifiers  # noqa: E402
from suite import TASKS  # noqa: E402

SOLUTIONS = {
    "bugfix-spans": {"spans.py": """def merge_spans(spans):
    result = []
    for start, end in sorted(spans):
        if start > end:
            raise ValueError()
        if result and start <= result[-1][1]:
            result[-1] = (result[-1][0], max(result[-1][1], end))
        else:
            result.append((start, end))
    return result
"""},
    "unit-shipping": {"test_shipping.py": """import unittest
from shipping import shipping_cost
class ShippingTests(unittest.TestCase):
    def test_zero(self):
        with self.assertRaises(ValueError): shipping_cost(0)
    def test_partial(self): self.assertEqual(shipping_cost(1.2), 7)
    def test_express(self): self.assertEqual(shipping_cost(1, True), 12)
    def test_base(self): self.assertEqual(shipping_cost(1), 5)
"""},
    "feature-chunks": {"chunks.py": """def chunked(values, size):
    if type(size) is not int or size <= 0:
        raise ValueError()
    chunk = []
    for value in values:
        chunk.append(value)
        if len(chunk) == size:
            yield chunk
            chunk = []
    if chunk:
        yield chunk
"""},
    "refactor-billing": {"billing.py": """def subtotal(lines):
    result = 0
    for quantity, price in lines:
        if quantity < 0 or price < 0:
            raise ValueError()
        result += quantity * price
    return result
def invoice_total(lines): return subtotal(lines) * 1.19
def credit_total(lines): return -subtotal(lines)
"""},
    "api-pagination": {"catalog.py": """class CatalogClient:
    def __init__(self, transport): self.transport = transport
    def titles(self):
        params, seen, result = {}, set(), []
        while True:
            page = self.transport.get('/items', params=params)
            if page['status'] != 200: raise RuntimeError()
            result.extend(item['title'] for item in page['items'])
            cursor = page['next_cursor']
            if cursor is None: return result
            if cursor in seen: raise RuntimeError()
            seen.add(cursor)
            params = {'cursor': cursor}
"""},
    "analysis-flow": {
        "analysis.json": json.dumps(
            {
                "entrypoint": "main.py",
                "call_chain": ["main.main", "service.handle", "storage.save"],
                "config_env": "RECORD_NAME",
                "failure_exception": "ValueError",
            }
        )
    },
    "parallel-modules": {
        "numbers.py": """def median(values):
    ordered = sorted(values)
    if not ordered: raise ValueError()
    middle = len(ordered) // 2
    return ordered[middle] if len(ordered) % 2 else (ordered[middle - 1] + ordered[middle]) / 2
""",
        "words.py": "import re\ndef word_counts(text):\n    result = {}\n    for word in re.findall('[a-z]+', text.lower()):\n        result[word] = result.get(word, 0) + 1\n    return result\n",
    },
    "parallel-suite": {
        "slug.py": "import re\ndef slugify(text):\n    return re.sub('[^a-z0-9]+', '-', text.lower()).strip('-')\n",
        "ring.py": """class RingBuffer:
    def __init__(self, capacity):
        if type(capacity) is not int or capacity <= 0: raise ValueError()
        self.capacity, self._items = capacity, []
    def append(self, item):
        self._items.append(item)
        del self._items[:-self.capacity]
    def items(self): return list(self._items)
    def __len__(self): return len(self._items)
""",
        "roman.py": """PAIRS = [(1000, 'M'), (900, 'CM'), (500, 'D'), (400, 'CD'), (100, 'C'), (90, 'XC'), (50, 'L'), (40, 'XL'), (10, 'X'), (9, 'IX'), (5, 'V'), (4, 'IV'), (1, 'I')]
def to_roman(n):
    if type(n) is not int or not 1 <= n <= 3999: raise ValueError()
    out = ''
    for value, text in PAIRS:
        while n >= value:
            out += text; n -= value
    return out
def from_roman(s):
    total, rest = 0, s
    for value, text in PAIRS:
        while rest.startswith(text):
            total += value; rest = rest[len(text):]
    if not s or rest or to_roman(total) != s: raise ValueError()
    return total
""",
        "matrix.py": """def _check(m):
    if not m or any(len(row) != len(m[0]) for row in m): raise ValueError()
def transpose(m):
    _check(m)
    return [list(column) for column in zip(*m)]
def matmul(a, b):
    _check(a); _check(b)
    if len(a[0]) != len(b): raise ValueError()
    return [[sum(x * y for x, y in zip(row, column)) for column in zip(*b)] for row in a]
""",
    },
}


class SuiteTests(unittest.TestCase):
    def test_complexity_is_derived_from_observable_properties(self):
        from suite import complexity_of

        self.assertEqual(
            {task.id: complexity_of(task.id) for task in TASKS},
            {"bugfix-spans": "S", "unit-shipping": "S", "feature-chunks": "S", "refactor-billing": "S",
             "api-pagination": "M", "analysis-flow": "M", "parallel-modules": "M", "parallel-suite": "L"},
        )

    def test_eleven_distinct_tasks(self):
        identifiers = [task.id for task in TASKS] + [item[0] for item in run.INFRA_TASKS]
        self.assertEqual(len(identifiers), 11)
        self.assertEqual(len(set(identifiers)), 11)

    def test_every_starting_fixture_fails_and_trusted_solution_passes(self):
        # These are reviewed, static test fixtures, never output from an agent.
        # Production candidate execution uses run.verify's fail-closed sandbox.
        for task in TASKS:
            with self.subTest(task=task.id), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                for name, content in task.files.items():
                    (root / name).write_text(content)
                with self.assertRaises(
                    (AssertionError, AttributeError, IndexError, NotImplementedError, FileNotFoundError)
                ):
                    verifiers.check(task.id, root)
                for name, content in SOLUTIONS[task.id].items():
                    (root / name).write_text(content)
                verifiers.check(task.id, root)

    def test_chunks_verifier_rejects_equivalent_eager_results(self):
        implementations = (
            "return result",
            "return iter(result)",
        )
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "chunks.py"
            for ending in implementations:
                with self.subTest(ending=ending):
                    source.write_text(
                        "def chunked(values, size):\n"
                        "    if type(size) is not int or size <= 0: raise ValueError()\n"
                        "    values = list(values)\n"
                        "    result = [values[i:i+size] for i in range(0, len(values), size)]\n"
                        f"    {ending}\n"
                    )
                    with self.assertRaises(AssertionError):
                        verifiers.check("feature-chunks", source.parent)

    def test_missing_sandbox_fails_closed_before_executing_candidate(self):
        with tempfile.TemporaryDirectory() as temporary:
            marker = Path(temporary) / "executed"
            source = f"from pathlib import Path\nPath({str(marker)!r}).touch()\n".encode()
            with mock.patch.object(run.shutil, "which", return_value=None):
                result = run.verify("feature-chunks", Path(temporary), source)
            self.assertFalse(result["passed"])
            self.assertEqual(result["failure_kind"], "infrastructure")
            self.assertFalse(marker.exists())

    def test_coding_requires_explicit_opt_in(self):
        with self.assertRaises(SystemExit) as stopped:
            run.main(["--suite", "coding"])
        self.assertEqual(stopped.exception.code, 2)

    def test_failed_runtime_still_grades_artifact_without_marking_task_passed(self):
        client = mock.MagicMock()
        client.__enter__.return_value = client
        client.startup_ms = 1.0
        client.call.side_effect = [{"models": []}, {"ok": False, "error": {"code": "cli_failed"}}]
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config, output = root / "operator.json", root / "results.jsonl"
            config.write_text("{}")
            with (
                mock.patch.object(run, "MCPClient", return_value=client),
                mock.patch.object(run, "verify", return_value={"passed": True, "detail": "verified"}) as verify,
            ):
                result = run.main(
                    [
                        "--suite",
                        "coding",
                        "--tasks",
                        "bugfix-spans",
                        "--real",
                        "--agent",
                        "fixture",
                        "--config",
                        str(config),
                        "--workspace-root",
                        str(root),
                        "--output",
                        str(output),
                    ]
                )
            record = json.loads(output.read_text())
        verify.assert_called_once()
        self.assertEqual(result, 1)
        self.assertEqual(record["error_code"], "cli_failed")
        self.assertFalse(record["technical_ok"])
        self.assertTrue(record["verification_passed"])
        self.assertFalse(record["passed"])

    def test_paired_latency_preserves_signed_difference_and_balances_order(self):
        client = mock.Mock()
        client.call.return_value = {"ok": True, "result": "benchmark-ok"}
        direct = mock.Mock(return_value={"result": "benchmark-ok"})
        # Two warmups, then direct=4ms / MCP=2ms in each measured pair.
        ticks = [0, 0.001, 0.001, 0.002]
        order = run.random.Random(41).choice(("direct", "mcp"))
        cursor = 0.002
        for pair in range(4):
            routes = [order, "mcp" if order == "direct" else "direct"]
            if pair % 2:
                routes.reverse()
            for route in routes:
                ticks.extend([cursor, cursor + (0.004 if route == "direct" else 0.002)])
                cursor = ticks[-1]
        with mock.patch.object(run.time, "perf_counter", side_effect=ticks):
            result = run.paired_latency(client, direct, pairs=4, seed=41)
        self.assertEqual(result["backend_kind"], "deterministic_loopback_mock")
        self.assertEqual(result["timing_provenance"], "measured")
        self.assertEqual(result["added_latency_provenance"], "estimated")
        self.assertEqual(direct.call_count, 5)
        self.assertEqual(client.call.call_count, 5)
        samples = result["samples"]
        self.assertEqual(samples[0]["order"], list(reversed(samples[1]["order"])))
        for sample in samples:
            self.assertAlmostEqual(sample["estimated_added_latency_ms"], -2)

    def test_paired_latency_rejects_failed_control_response(self):
        client = mock.Mock()
        client.call.return_value = {"ok": False, "result": "benchmark-ok"}
        with self.assertRaises(RuntimeError):
            run.paired_latency(client, lambda: {"result": "benchmark-ok"}, pairs=1)

    def test_real_stdio_and_direct_adapter_use_only_controlled_loopback_backend(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with run.infrastructure_config(root, "infra-backend-failure") as (config, _):
                with run.MCPClient(config, timeout=15, state_directory=root / "state") as client:
                    result = run.measure_direct_vs_mcp(client, config, pairs=2, seed=41)
                    self.assertGreater(client.startup_ms, 0)
            self.assertEqual(len(result["samples"]), 2)
            for sample in result["samples"]:
                self.assertGreaterEqual(sample["direct_backend_ms"], 0)
                self.assertGreaterEqual(sample["mcp_request_ms"], 0)
                self.assertAlmostEqual(
                    sample["estimated_added_latency_ms"], sample["mcp_request_ms"] - sample["direct_backend_ms"]
                )

    def test_infrastructure_does_not_publish_last_call_usage_as_attempt_total(self):
        client = mock.Mock()
        client.startup_ms = 4.5
        client.__enter__ = mock.Mock(return_value=client)
        client.__exit__ = mock.Mock(return_value=None)
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "results.jsonl"
            with (
                mock.patch.object(run, "MCPClient", return_value=client),
                mock.patch.object(run, "measure_infrastructure", return_value={"metrics": {"total_tokens": 999}}),
            ):
                result = run.main(["--tasks", "infra-backend-failure", "--output", str(output)])
            record = json.loads(output.read_text())
        self.assertEqual(result, 0)
        self.assertEqual(record["execution_kind"], "deterministic_mock")
        self.assertEqual(record["metrics_scope"], "unavailable_multi_call_attempt")
        self.assertIsNone(record["metrics"]["total_tokens"])
        self.assertEqual(record["metric_provenance"]["total_tokens"], "missing")
        self.assertEqual(record["mcp_startup_ms"], 4.5)

    def test_digest_independent_of_mapping_order(self):
        self.assertEqual(run.fixture_digest({"a": "x", "b": "y"}), run.fixture_digest({"b": "y", "a": "x"}))

    def test_default_results_stay_outside_checkout_and_reject_relative_xdg_state(self):
        with (
            mock.patch.dict(run.os.environ, {"XDG_STATE_HOME": "relative-state"}),
            mock.patch.object(run.Path, "home", return_value=Path("/private/benchmark-home")),
        ):
            self.assertEqual(
                run.default_output(), Path("/private/benchmark-home/.local/state/infersplice/benchmarks/results.jsonl")
            )
        with mock.patch.dict(run.os.environ, {"XDG_STATE_HOME": "/private/custom-state"}):
            self.assertEqual(run.default_output(), Path("/private/custom-state/infersplice/benchmarks/results.jsonl"))

    def test_seed_git_commit_is_identical_in_independent_workspaces(self):
        with tempfile.TemporaryDirectory() as first, tempfile.TemporaryDirectory() as second:
            original = run.initialize_fixture(Path(first), TASKS[0])
            reproduced = run.initialize_fixture(Path(second), TASKS[0])
            self.assertEqual(original, reproduced)
            self.assertEqual(len(original), 40)

    def test_server_environment_forwards_only_explicit_references(self):
        with tempfile.TemporaryDirectory() as temporary:
            config = Path(temporary) / "config.json"
            config.write_text(
                json.dumps(
                    {
                        "endpoints": {
                            "local": {
                                "base_url": "${BENCH_ENDPOINT}",
                                "api_key_env": "BENCH_KEY",
                                "ca_file_env": "BENCH_CA_FILE",
                                "certificate_sha256_env": "BENCH_CERT_PIN",
                                "insecure_tls_consent_env": "BENCH_INSECURE_CONSENT",
                            }
                        },
                        "models": {"selected": {"name": "${BENCH_MODEL}"}},
                    }
                )
            )
            with mock.patch.dict(
                run.os.environ,
                {
                    "BENCH_ENDPOINT": "endpoint",
                    "BENCH_KEY": "secret",
                    "BENCH_MODEL": "model",
                    "BENCH_CA_FILE": "/private/test-ca.pem",
                    "BENCH_CERT_PIN": "fixture-pin",
                    "BENCH_INSECURE_CONSENT": "fixture-consent",
                    "SSL_CERT_FILE": "/private/unselected-ca.pem",
                    "SSL_CERT_DIR": "/private/unselected-certs",
                    "UNRELATED_SECRET": "omit",
                    "INFERSPLICE_DELEGATION_DEPTH": "1",
                },
                clear=True,
            ):
                result = run.server_environment(config)
            self.assertEqual(result["BENCH_KEY"], "secret")
            self.assertEqual(result["BENCH_ENDPOINT"], "endpoint")
            self.assertEqual(result["BENCH_MODEL"], "model")
            self.assertEqual(result["BENCH_CA_FILE"], "/private/test-ca.pem")
            self.assertEqual(result["BENCH_CERT_PIN"], "fixture-pin")
            self.assertEqual(result["BENCH_INSECURE_CONSENT"], "fixture-consent")
            self.assertEqual(result["INFERSPLICE_DELEGATION_DEPTH"], "1")
            self.assertNotIn("UNRELATED_SECRET", result)
            self.assertNotIn("SSL_CERT_FILE", result)
            self.assertNotIn("SSL_CERT_DIR", result)


if __name__ == "__main__":
    unittest.main()
