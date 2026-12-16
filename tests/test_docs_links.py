"""Documentation links resolve to existing files inside the repository."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
MARKDOWN_LINK = re.compile(r"\[[^\]]*\]\(([^)]+)\)")
HTML_SRC = re.compile(r"""\b(?:src|srcset)\s*=\s*(?:"([^"]*)"|'([^']*)')""")
SKIP_PREFIXES = ("http://", "https://", "mailto:")


def _link_targets(text: str) -> list[str]:
    targets: list[str] = []
    for match in MARKDOWN_LINK.finditer(text):
        raw = match.group(1).strip()
        if raw.startswith("<") and ">" in raw:
            raw = raw[1 : raw.index(">")]
        else:
            raw = raw.split(' "')[0].strip()
        targets.append(raw)
    for match in HTML_SRC.finditer(text):
        value = match.group(1) if match.group(1) is not None else match.group(2)
        for part in value.split(","):
            candidate = part.strip()
            if candidate:
                targets.append(candidate.split()[0])
    return targets


def _check_target(source: Path, target: str) -> None:
    if not target or target.startswith("#") or target.startswith(SKIP_PREFIXES):
        return
    path_part = target.split("#", 1)[0]
    if not path_part:
        return
    resolved = (source.parent / path_part).resolve()
    try:
        resolved.relative_to(REPO_ROOT)
    except ValueError:
        pytest.fail(f"{source.relative_to(REPO_ROOT)}: link escapes repository: {target}")
    assert resolved.is_file(), f"{source.relative_to(REPO_ROOT)}: missing link target {target}"


def test_relative_documentation_links_exist() -> None:
    files = [REPO_ROOT / "README.md", *sorted((REPO_ROOT / "docs").glob("*.md"))]
    assert files
    for source in files:
        text = source.read_text(encoding="utf-8")
        for target in _link_targets(text):
            _check_target(source, target)


def test_readme_has_no_private_addresses_or_home_paths() -> None:
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    assert not re.search(r"192\.168\.|10\.\d+\.\d+\.\d+|/home/", readme)
