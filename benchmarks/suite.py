"""Small, dependency-free coding fixtures; verifier code is deliberately separate."""

from __future__ import annotations

from dataclasses import dataclass

VERSION = "0.3.0rc6"


@dataclass(frozen=True)
class Task:
    id: str
    category: str
    prompt: str
    files: dict[str, str]


# Observable complexity properties: files to change or create, independently parallelizable work packages,
# cross-file dependencies and the count of separately checked requirements. Generated line count plays no part.
PROPERTIES = {
    "bugfix-spans": {"files": 1, "packages": 1, "cross_deps": 0, "requirements": 5},
    "unit-shipping": {"files": 1, "packages": 1, "cross_deps": 1, "requirements": 4},
    "feature-chunks": {"files": 1, "packages": 1, "cross_deps": 0, "requirements": 5},
    "refactor-billing": {"files": 1, "packages": 1, "cross_deps": 1, "requirements": 4},
    "api-pagination": {"files": 1, "packages": 1, "cross_deps": 1, "requirements": 6},
    "analysis-flow": {"files": 1, "packages": 1, "cross_deps": 3, "requirements": 4},
    "parallel-modules": {"files": 2, "packages": 2, "cross_deps": 0, "requirements": 7},
    "parallel-suite": {"files": 4, "packages": 4, "cross_deps": 0, "requirements": 16},
}


def classify_complexity(files: int, packages: int, cross_deps: int, requirements: int) -> str:
    """XS isolated correction; S one module; M several related modules; L independent packages; XL refactoring."""
    if files >= 6 and cross_deps >= 4:
        return "XL"
    if packages >= 4:
        return "L"
    if files >= 2 or cross_deps >= 3 or requirements >= 6:
        return "M"
    if requirements <= 3 and files == 1 and cross_deps == 0:
        return "XS"
    return "S"


def complexity_of(task_id: str) -> str:
    return classify_complexity(**PROPERTIES[task_id])


TASKS = (
    Task(
        "bugfix-spans",
        "bugfixing",
        "Fix merge_spans in spans.py. Merge overlapping or touching half-open intervals, sort the result, and preserve the input. Empty inputs are allowed; raise ValueError when start > end. Return a list of tuples.",
        {
            "spans.py": "def merge_spans(spans):\n    spans.sort()\n    result = [spans[0]]\n    for start, end in spans[1:]:\n        old_start, old_end = result[-1]\n        if start < old_end:\n            result[-1] = (old_start, end)\n        else:\n            result.append((start, end))\n    return result\n",
        },
    ),
    Task(
        "unit-shipping",
        "unit-test-creation",
        "Write at least four independent unittest tests in test_shipping.py for shipping.shipping_cost. Weights <= 0 raise ValueError. Shipping costs 5 EUR up to and including 1 kg, then 2 EUR per additional started kg. Express adds 7 EUR. Do not change shipping.py. Tests must run with `python -m unittest discover`.",
        {
            "shipping.py": "import math\n\ndef shipping_cost(weight, express=False):\n    if weight <= 0:\n        raise ValueError('weight must be positive')\n    return 5 + 2 * max(0, math.ceil(weight) - 1) + (7 if express else 0)\n",
            "test_shipping.py": "import unittest\nfrom shipping import shipping_cost\n\n# Add meaningful tests.\n",
        },
    ),
    Task(
        "feature-chunks",
        "feature-implementation",
        "Implement chunked(values, size) in chunks.py. Return an iterator of lists containing at most size elements; the final chunk may be shorter. Support single-use iterators and empty inputs. size must be a positive integer (excluding bool); otherwise raise ValueError. Preserve the input.",
        {
            "chunks.py": "def chunked(values, size):\n    raise NotImplementedError\n",
        },
    ),
    Task(
        "refactor-billing",
        "refactoring",
        "Refactor billing.py: extract subtotal(lines), including the existing calculation and validation. Both invoice_total and credit_total must call subtotal. Preserve behavior: negative quantities or prices raise ValueError; invoice_total adds 19 percent tax, and credit_total negates the net amount. Quantities and prices may be fractional numbers.",
        {
            "billing.py": "def invoice_total(lines):\n    amount = 0\n    for quantity, price in lines:\n        if quantity < 0 or price < 0:\n            raise ValueError('negative amount')\n        amount += quantity * price\n    return amount * 1.19\n\ndef credit_total(lines):\n    amount = 0\n    for quantity, price in lines:\n        if quantity < 0 or price < 0:\n            raise ValueError('negative amount')\n        amount += quantity * price\n    return -amount\n",
        },
    ),
    Task(
        "api-pagination",
        "api-integration",
        "Implement CatalogClient.titles() in catalog.py without networking libraries. The injected transport has get('/items', params={...}), returning dictionaries with status, items (a list of {title: str}), and next_cursor (str or None). The first request uses empty params; subsequent pages use {'cursor': cursor}. Return all titles in page order. A non-200 status or repeated cursor must raise RuntimeError. Make no real network calls.",
        {
            "catalog.py": "class CatalogClient:\n    def __init__(self, transport):\n        self.transport = transport\n\n    def titles(self):\n        raise NotImplementedError\n",
        },
    ),
    Task(
        "analysis-flow",
        "repository-analysis",
        "Analyze only this repository. Create analysis.json with keys entrypoint (filename), call_chain (fully qualified functions in call order), config_env (environment variable name), and failure_exception (exception class name). Determine the path from main() to saving the record and the error for an empty name. Do not change Python files.",
        {
            "main.py": "import os\nfrom service import handle\n\ndef main():\n    return handle(os.environ.get('RECORD_NAME', ''))\n\nif __name__ == '__main__':\n    main()\n",
            "service.py": "from storage import save\n\ndef handle(name):\n    if not name.strip():\n        raise ValueError('empty record name')\n    return save(name.strip())\n",
            "storage.py": "def save(name):\n    return {'stored': name}\n",
        },
    ),
    Task(
        "parallel-modules",
        "parallel-subtasks",
        "Implement two independent modules. In numbers.py, median(values) returns the numeric median without sorting the input in place; empty inputs raise ValueError. In words.py, word_counts(text) counts words case-insensitively; a word is a nonempty sequence of ASCII letters a-z. Return a dictionary. The modules can be implemented in parallel.",
        {
            "numbers.py": "def median(values):\n    raise NotImplementedError\n",
            "words.py": "def word_counts(text):\n    raise NotImplementedError\n",
        },
    ),
    Task(
        "parallel-suite",
        "parallel-subtasks",
        "Implement four independent modules. slug.py: slugify(text) lowercases, replaces every run of non-alphanumeric ASCII characters with one hyphen and strips leading and trailing hyphens (empty result allowed). ring.py: class RingBuffer(capacity) with append(item), items() oldest to newest, and len(); capacity must be a positive int, otherwise ValueError; once full, append drops the oldest item. roman.py: to_roman(n) for 1..3999 using subtractive notation and from_roman(s) as its inverse; out-of-range numbers and invalid or non-canonical numerals raise ValueError. matrix.py: transpose(m) and matmul(a, b) on lists of lists of numbers; ragged input or incompatible shapes raise ValueError; inputs must not be modified.",
        {
            "slug.py": "def slugify(text):\n    raise NotImplementedError\n",
            "ring.py": "class RingBuffer:\n    pass\n",
            "roman.py": "def to_roman(n):\n    raise NotImplementedError\n\n\ndef from_roman(s):\n    raise NotImplementedError\n",
            "matrix.py": "def transpose(m):\n    raise NotImplementedError\n\n\ndef matmul(a, b):\n    raise NotImplementedError\n",
        },
    ),
)

INFRA_TASKS = (
    ("infra-backend-failure", "backend-failures"),
    ("infra-timeout", "timeout-and-process-termination"),
    ("infra-workspace", "permissions-and-workspace-isolation"),
)

BY_ID = {task.id: task for task in TASKS}
