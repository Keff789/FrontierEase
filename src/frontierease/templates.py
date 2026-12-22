"""Prompt templates: fixed package instructions the caller fills with a few variables.

A caller names a template and passes short values instead of writing the whole package prompt. The rendered
prompt starts with the template's fixed text (identical for every package of that kind, so worker-side prompt
caches hit) and ends with one ``name: value`` line per variable.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .errors import BackendError

MAX_VALUE_CHARS = 8000
NOTES = "notes"
# Tests the caller wrote in advance. The name has a meaning beyond the prompt: the acceptance check protects them.
ACCEPT = "accept"


@dataclass(frozen=True)
class PromptTemplate:
    """One package kind: fixed instructions plus the variables a caller supplies."""

    summary: str
    body: str
    required: tuple[str, ...]
    optional: tuple[str, ...] = ()
    # Variables whose values name the files of the package (comma-separated for several): default `paths`.
    path_vars: tuple[str, ...] = ()
    # Variables passed as arguments to the caller's `verify` command when it gives none.
    verify_vars: tuple[str, ...] = ()
    write: bool = True

    @property
    def variables(self) -> tuple[str, ...]:
        extra = () if NOTES in self.required + self.optional else (NOTES,)
        return self.required + self.optional + extra

    def signature(self) -> str:
        optional = [name for name in self.variables if name not in self.required]
        return ",".join(self.required) + (";" + ",".join(optional) if optional else "")


_COMMON = (
    "Read the referenced files before you write. Stay inside the files named below; never change other files. "
    "Use only the standard library and dependencies the project already has. "
    "`notes` holds what the references do not say; where they disagree, `notes` wins."
)

_ACCEPT = (
    "- `accept`, if given, names tests the caller wrote. They must pass as they are: do not change them, the "
    "acceptance check uses the originals.\n"
)

BUILTIN_TEMPLATES: dict[str, PromptTemplate] = {
    "feature": PromptTemplate(
        summary="whole job in ONE package (all modules, tests, docs of a spec) for a worker that runs tests itself",
        body=(
            "Implement a complete feature in this workspace.\n"
            "- `spec` names the specification. Implement everything it describes, exactly: public names, "
            "signatures, behaviour, validation and error types. Replace existing stubs in place. Work through the "
            "parts in dependency order.\n"
            "- For each code module write a test file with the project's test framework: at least one test per "
            "rule of its part of the spec, including edge cases and every specified error. Write the documentation "
            "the spec asks for, with examples that really run.\n"
            "- `tests` names the tests that must pass. If you have a shell, run them and fix failures until they "
            "pass; do not stop at the first green module.\n"
            "- Before you finish, go through every code module you created or changed and name its test file; "
            "write and run any test file that is still missing.\n"
            "- `files`, if given, lists everything you may change (comma-separated).\n" + _ACCEPT + _COMMON
        ),
        required=("spec", "tests"),
        optional=("files", ACCEPT),
        path_vars=("files",),
        verify_vars=("tests",),
    ),
    "module": PromptTemplate(
        summary="one module and its tests from a spec, for workers without a shell",
        body=(
            "Implement one module and its tests in this workspace.\n"
            "- `spec` names the specification (file and section). Implement exactly what it says for `module`: "
            "public names, signatures, behaviour, validation and error types. Replace an existing stub in place.\n"
            "- Write `tests` with the project's test framework: at least one test per rule of the spec section, "
            "including edge cases and every specified error.\n"
            "- `uses` lists files that are already implemented: import and use them as they are.\n"
            "- Done when the tests in `tests` pass.\n" + _ACCEPT + _COMMON
        ),
        required=("module", "tests", "spec"),
        optional=("uses", ACCEPT),
        path_vars=("module", "tests"),
        verify_vars=("tests",),
    ),
    "tests": PromptTemplate(
        summary="write tests for existing code",
        body=(
            "Write tests for existing code in this workspace.\n"
            "- `target` names the code under test; do not change it. `spec`, if given, defines the intended "
            "behaviour; otherwise derive it from the code and its documentation.\n"
            "- Write `tests` with the project's test framework: cover every public function, the edge cases and "
            "the error paths. A test that fails because the code is wrong stays in; name it under OPEN.\n" + _COMMON
        ),
        required=("target", "tests"),
        optional=("spec",),
        path_vars=("tests",),
        verify_vars=("tests",),
    ),
    "change": PromptTemplate(
        summary="make one described change in named files",
        body=(
            "Make one change in this workspace.\n"
            "- `task` describes the change; `files` lists every file you may edit (comma-separated). `spec`, if "
            "given, is the reference for the intended behaviour.\n"
            "- Keep public interfaces that `task` does not mention. Make small targeted edits; do not reformat or "
            "rewrite unrelated code. Update tests among `files` to match the change.\n" + _ACCEPT + _COMMON
        ),
        required=("files", "task"),
        optional=("spec", ACCEPT),
        path_vars=("files",),
    ),
    "fix": PromptTemplate(
        summary="fix a failing check",
        body=(
            "Fix a failing check in this workspace.\n"
            "- `failure` is the failing command or its output; `files` lists every file you may edit "
            "(comma-separated). `spec`, if given, says which behaviour is correct.\n"
            "- Find the cause before you edit. Fix the code, not the test, unless the test contradicts the spec. "
            "Make the smallest change that removes the cause.\n" + _ACCEPT + _COMMON
        ),
        required=("files", "failure"),
        optional=("spec", ACCEPT),
        path_vars=("files",),
    ),
    "docs": PromptTemplate(
        summary="write or update one documentation file",
        body=(
            "Write or update one documentation file in this workspace.\n"
            "- `file` is the document. `sources` names the spec or code it describes: state only what they "
            "contain, with the real names and signatures.\n"
            "- Every code example must be complete and runnable against the sources, with the output it really "
            "produces. Keep an existing title and structure unless `notes` says otherwise.\n" + _COMMON
        ),
        required=("file", "sources"),
        path_vars=("file",),
    ),
    "explore": PromptTemplate(
        summary="read-only codebase question answered with file:line references, instead of reading files yourself",
        body=(
            "Answer a question about this workspace without changing anything.\n"
            "- `question` is what the caller needs to know; `files`, if given, says where to start (comma-separated).\n"
            "- Search and read as much as you need, but reply briefly: the facts that answer the question, each "
            "with its `path:line`, at most 25 lines. Quote at most 3 lines of code per fact; name symbols instead "
            "of pasting bodies. Say `not found` for what you could not establish instead of guessing.\n"
            "`notes` holds what the question does not say."
        ),
        required=("question",),
        optional=("files",),
        write=False,
    ),
    "spec": PromptTemplate(
        summary="draft a specification file from a short brief, so you do not write it yourself",
        body=(
            "Write a specification for other workers in this workspace.\n"
            "- `brief` states the goal and the acceptance criteria; `file` is the specification to write. "
            "`sources`, if given, names existing code or documents it must stay consistent with.\n"
            "- Structure it by module: for each, the file path, public names with exact signatures, behaviour, "
            "validation and the error types raised, and the edge cases its tests must cover. Add one section for "
            "tests and docs. Decide open details yourself and state them; keep every requirement of `brief`.\n"
            "- Write only `file`.\n" + _COMMON
        ),
        required=("brief", "file"),
        optional=("sources",),
        path_vars=("file",),
    ),
    "review": PromptTemplate(
        summary="read-only review of files against a spec",
        body=(
            "Review files in this workspace without changing anything.\n"
            "- `files` lists what to review (comma-separated); `spec`, if given, is the reference.\n"
            "- Report only concrete defects: wrong behaviour, missing cases, broken interfaces. One line each as "
            "`path:line problem`, most severe first. With a `spec`, end the line with the words of it that the code "
            "violates, in quotes, or with `not in spec`.\n"
            "- Name at most 15. If you found more, add a last line `N more defects` with their number. Reply `no "
            "defects` if you find none.\n"
            "`notes` holds what the references do not say."
        ),
        required=("files",),
        optional=("spec",),
        write=False,
    ),
}


def resolve_templates(configured: Mapping[str, Any] | None = None) -> dict[str, PromptTemplate]:
    """Built-in templates plus the operator's own; an operator entry replaces a built-in of the same name."""
    templates = dict(BUILTIN_TEMPLATES)
    for name, item in (configured or {}).items():
        templates[name] = PromptTemplate(
            summary=item.summary,
            body=item.body,
            required=tuple(item.required),
            optional=tuple(item.optional),
            path_vars=tuple(item.path_vars),
            verify_vars=tuple(item.verify_vars),
            write=item.write,
        )
    return templates


def describe_templates(templates: Mapping[str, PromptTemplate]) -> str:
    """One compact line for the tool schema: ``name(required;optional): summary``."""
    return "; ".join(f"{name}({item.signature()}): {item.summary}" for name, item in templates.items())


def _invalid(template: PromptTemplate | None, templates: Mapping[str, PromptTemplate]) -> BackendError:
    # Name only what the operator configured, never caller-supplied text.
    if template is None:
        return BackendError("invalid_template", detail={"templates": sorted(templates)})
    optional = [name for name in template.variables if name not in template.required]
    return BackendError("invalid_template", detail={"required": list(template.required), "optional": optional})


def split_values(value: str) -> list[str]:
    # Callers separate file lists with commas, spaces or newlines.
    return [part for part in re.split(r"[,\s]+", value) if part]


def apply_template(arguments: Mapping[str, Any], templates: Mapping[str, PromptTemplate]) -> dict[str, Any]:
    """Validate a templated delegation and fill in the defaults its template implies (write, paths, verify args)."""
    result = dict(arguments)
    name = result.get("template")
    if name is None:
        if result.get("vars") is not None or not result.get("prompt"):
            raise _invalid(None, templates)
        return result
    template = templates.get(name) if isinstance(name, str) else None
    if template is None:
        raise _invalid(None, templates)
    values = result.get("vars") or {}
    if (
        not isinstance(values, Mapping)
        or set(values) - set(template.variables)
        or any(not values.get(key) for key in template.required)
        or any(not isinstance(value, str) or not value.strip() or len(value) > MAX_VALUE_CHARS
               for value in values.values())
    ):
        raise _invalid(template, templates)
    if template.write:
        result.setdefault("write", True)
    elif result.get("write"):
        raise _invalid(template, templates)
    if result.get("write") and template.path_vars and result.get("paths") is None:
        paths = [path for key in template.path_vars if key in values for path in split_values(values[key])]
        if paths:
            result["paths"] = paths
    verify = result.get("verify")
    if isinstance(verify, Mapping) and template.verify_vars and not verify.get("args"):
        args = [item for key in template.verify_vars if key in values for item in split_values(values[key])]
        if args:
            result["verify"] = {**verify, "args": args}
    return result


def render_template(
    arguments: Mapping[str, Any], templates: Mapping[str, PromptTemplate], *, contract: str | None = None
) -> str:
    """Fixed text first (template body, report contract), then the variables and any free prompt text."""
    template = templates[arguments["template"]]
    values = arguments.get("vars") or {}
    head = template.body + ("\n\n" + contract if contract else "")
    lines = [f"{key}: {values[key].strip()}" for key in template.variables if key in values]
    extra = arguments.get("prompt")
    tail = "\n".join(lines) + ("\n\n" + extra if extra else "")
    return head + "\n\n" + tail
