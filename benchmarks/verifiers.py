"""Trusted benchmark checks. Never copy this file into an agent workspace."""

from __future__ import annotations

import json
import math
import shutil
import subprocess
import sys
import tempfile
import types
from pathlib import Path


def module(root: Path, name: str):
    source = root / (name + ".py")
    result = types.ModuleType("candidate_" + name)
    result.__file__ = str(source)
    # Agent-created bytecode caches are never authoritative benchmark input.
    # Production candidates reach this trusted verifier only inside run.verify's isolated sandbox.
    exec(compile(source.read_bytes(), str(source), "exec"), result.__dict__)  # nosec B102
    return result


def expect_error(error, function, *args):
    try:
        function(*args)
    except error:
        return
    raise AssertionError(f"expected {error.__name__}")


def check(task: str, root: Path):
    if task == "bugfix-spans":
        merge = module(root, "spans").merge_spans
        assert merge([]) == []
        original = [(8, 10), (1, 7), (2, 3), (7, 8), (-4, -2)]
        assert merge(original) == [(-4, -2), (1, 10)]
        assert original == [(8, 10), (1, 7), (2, 3), (7, 8), (-4, -2)]
        assert merge([(1, 1)]) == [(1, 1)]
        expect_error(ValueError, merge, [(3, 2)])
    elif task == "unit-shipping":
        reference = "import math\n\ndef shipping_cost(weight, express=False):\n    if weight <= 0:\n        raise ValueError('weight must be positive')\n    return 5 + 2 * max(0, math.ceil(weight) - 1) + (7 if express else 0)\n"
        assert (root / "shipping.py").read_text() == reference, "shipping.py was modified"
        mutants = [
            reference.replace("weight <= 0", "weight < 0"),
            reference.replace("math.ceil(weight)", "int(weight)"),
            reference.replace("7 if express", "0 if express"),
            reference.replace("5 + 2 *", "6 + 2 *"),
        ]
        script = "import sys,unittest;sys.path.insert(0,sys.argv[1]);s=unittest.defaultTestLoader.discover(sys.argv[1]);n=s.countTestCases();r=unittest.TextTestRunner().run(s);sys.exit(0 if n>=4 and r.wasSuccessful() else 1)"
        with tempfile.TemporaryDirectory(prefix="infersplice-mutants-") as temporary:
            copy = Path(temporary) / "candidate"
            shutil.copytree(root, copy)
            for bytecode in copy.rglob("*.pyc"):
                bytecode.unlink()
            for cache in copy.rglob("__pycache__"):
                shutil.rmtree(cache)

            def execute():
                return subprocess.run(
                    [sys.executable, "-I", "-B", "-c", script, str(copy)], cwd=copy, capture_output=True, timeout=5
                ).returncode

            assert execute() == 0, "at least four passing unittest cases required"
            for index, mutant in enumerate(mutants):
                (copy / "shipping.py").write_text(mutant)
                assert execute() != 0, f"tests did not detect shipping mutant {index + 1}"
    elif task == "feature-chunks":
        chunked = module(root, "chunks").chunked
        assert list(chunked(iter(range(7)), 3)) == [[0, 1, 2], [3, 4, 5], [6]]
        consumed = []

        def values():
            for value in range(7):
                consumed.append(value)
                yield value

        chunks = chunked(values(), 3)
        assert not consumed and iter(chunks) is chunks
        assert next(chunks) == [0, 1, 2] and consumed == [0, 1, 2]
        assert list(chunks) == [[3, 4, 5], [6]]
        assert list(chunked([], 2)) == []
        assert list(chunked(iter([9]), 1)) == [[9]]
        original = [1, 2, 3]
        assert list(chunked(original, 5)) == [[1, 2, 3]] and original == [1, 2, 3]
        for size in (0, -1, 1.5, True, "2"):
            expect_error(ValueError, lambda size=size: list(chunked([], size)))
    elif task == "refactor-billing":
        billing = module(root, "billing")
        assert math.isclose(billing.subtotal([(2, 4.5), (0.5, 2)]), 10)
        assert math.isclose(billing.invoice_total([(2, 4.5)]), 10.71)
        assert billing.credit_total([(2, 4.5)]) == -9
        assert billing.invoice_total([]) == 0
        for function in (billing.subtotal, billing.invoice_total, billing.credit_total):
            expect_error(ValueError, function, [(-1, 2)])
            expect_error(ValueError, function, [(1, -2)])
        billing.subtotal = lambda lines: 100
        assert billing.invoice_total([]) == 119
        assert billing.credit_total([]) == -100
    elif task == "api-pagination":
        client = module(root, "catalog").CatalogClient

        class Transport:
            def __init__(self, pages):
                self.pages, self.calls = iter(pages), []

            def get(self, url, params):
                self.calls.append((url, params.copy()))
                return next(self.pages)

        transport = Transport(
            [
                {"status": 200, "items": [{"title": "B"}], "next_cursor": "x"},
                {"status": 200, "items": [], "next_cursor": "y"},
                {"status": 200, "items": [{"title": "A"}], "next_cursor": None},
            ]
        )
        assert client(transport).titles() == ["B", "A"]
        assert transport.calls == [("/items", {}), ("/items", {"cursor": "x"}), ("/items", {"cursor": "y"})]
        expect_error(RuntimeError, client(Transport([{"status": 503}])).titles)
        expect_error(RuntimeError, client(Transport([{"status": 200, "items": [], "next_cursor": "x"}] * 3)).titles)
        assert client(Transport([{"status": 200, "items": [], "next_cursor": None}])).titles() == []
    elif task == "analysis-flow":
        report = json.loads((root / "analysis.json").read_text())
        assert report == {
            "entrypoint": "main.py",
            "call_chain": ["main.main", "service.handle", "storage.save"],
            "config_env": "RECORD_NAME",
            "failure_exception": "ValueError",
        }
    elif task == "parallel-modules":
        median = module(root, "numbers").median
        counts = module(root, "words").word_counts
        assert median([7, 1, 3]) == 3
        assert median([8, 2, 4, 1]) == 3
        original = [3, 1]
        assert median(original) == 2 and original == [3, 1]
        expect_error(ValueError, median, [])
        assert counts("Hello, HELLO! 42 world_under") == {"hello": 2, "world": 1, "under": 1}
        assert counts("") == {}
    elif task == "parallel-suite":
        slugify = module(root, "slug").slugify
        assert slugify("  Hello, World!! 42 ") == "hello-world-42"
        assert slugify("---") == "" and slugify("a__b") == "a-b"
        ring = module(root, "ring").RingBuffer
        buffer = ring(2)
        for item in (1, 2, 3):
            buffer.append(item)
        assert buffer.items() == [2, 3] and len(buffer) == 2
        for bad in (0, -1, "3", True):
            expect_error(ValueError, ring, bad)
        roman = module(root, "roman")
        assert roman.to_roman(1994) == "MCMXCIV" and roman.to_roman(4) == "IV" and roman.to_roman(3999) == "MMMCMXCIX"
        assert roman.from_roman("MCMXCIV") == 1994
        assert all(roman.from_roman(roman.to_roman(n)) == n for n in range(1, 4000))
        for bad_number in (0, 4000):
            expect_error(ValueError, roman.to_roman, bad_number)
        for bad_numeral in ("IIII", "VX", "IC", ""):
            expect_error(ValueError, roman.from_roman, bad_numeral)
        matrix = module(root, "matrix")
        original = [[1, 2, 3], [4, 5, 6]]
        assert matrix.transpose(original) == [[1, 4], [2, 5], [3, 6]] and original == [[1, 2, 3], [4, 5, 6]]
        assert matrix.matmul([[1, 2], [3, 4]], [[5, 6], [7, 8]]) == [[19, 22], [43, 50]]
        expect_error(ValueError, matrix.matmul, [[1, 2]], [[1, 2]])
        expect_error(ValueError, matrix.transpose, [[1, 2], [3]])
    else:
        raise ValueError(f"unknown coding task: {task}")


def main():
    if sys.flags.optimize:
        print(json.dumps({"passed": False, "detail": "optimized Python is unsupported"}))
        return 1
    import resource

    for kind, bound in (
        (resource.RLIMIT_CPU, 8),
        (resource.RLIMIT_AS, 512 * 1024 * 1024),
        (resource.RLIMIT_FSIZE, 16 * 1024 * 1024),
        (resource.RLIMIT_NOFILE, 64),
    ):
        resource.setrlimit(kind, (bound, bound))
    try:
        check(sys.argv[1], Path(sys.argv[2]))
        print(json.dumps({"passed": True, "detail": "independent verifier passed"}))
    except Exception as error:
        print(json.dumps({"passed": False, "detail": f"{type(error).__name__}: {error}"[:300]}))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
