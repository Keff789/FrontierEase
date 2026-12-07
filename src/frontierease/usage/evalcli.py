"""Record evaluation evidence from a JSON document and hash immutable task contracts (no spec text is stored)."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from dataclasses import fields
from pathlib import Path
from typing import Any, NoReturn

from .evalstore import EvaluationStore
from .evaluation import (
    Intervention,
    QualityObservation,
    RequirementResult,
    ResultDisposition,
    TimeSpan,
    WorkerConfigKey,
    WorkflowRecord,
)

_MAX_DOCUMENT = 4 * 1024 * 1024
_MAX_SPEC = 1024 * 1024
_SECTIONS: dict[str, type] = {
    "workflows": WorkflowRecord,
    "quality": QualityObservation,
    "dispositions": ResultDisposition,
    "interventions": Intervention,
    "spans": TimeSpan,
    "requirements": RequirementResult,
}
_ID = re.compile(r"^[^\x00-\x1f\x7f]{1,128}$")


def _build(cls: type, raw: Any) -> Any:
    if not isinstance(raw, dict):
        raise ValueError("record must be an object")
    names = {field.name for field in fields(cls)}
    if set(raw) - names:
        raise ValueError("unknown record key")
    values = dict(raw)
    if cls is WorkflowRecord and "worker_config" in values:
        config = values["worker_config"]
        if not isinstance(config, dict) or set(config) - {f.name for f in fields(WorkerConfigKey)}:
            raise ValueError("invalid worker_config")
        values["worker_config"] = WorkerConfigKey(**config)
    try:
        return cls(**values)
    except TypeError:
        raise ValueError("invalid record") from None


def load_document(path: Path) -> dict[str, list[Any]]:
    try:
        data = path.read_bytes()
    except OSError:
        raise ValueError("cannot read document") from None
    if len(data) > _MAX_DOCUMENT:
        raise ValueError("document too large")
    try:
        document = json.loads(data)
    except ValueError:
        raise ValueError("malformed document") from None
    if not isinstance(document, dict) or document.get("version") != 1 or set(document) - {"version", *_SECTIONS}:
        raise ValueError("unsupported document")
    return {name: [_build(cls, item) for item in _items(document.get(name))] for name, cls in _SECTIONS.items()}


def _items(value: Any) -> list[Any]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError("section must be a list")
    return value


def record_document(document: dict[str, list[Any]], store: EvaluationStore) -> dict[str, Any]:
    counts: dict[str, Any] = {}
    for record in document["dispositions"]:
        store.replace_disposition(record)
    counts["dispositions"] = len(document["dispositions"])
    counts["workflows"] = _pair(store.add_workflow, document["workflows"])
    counts["quality"] = store.add_quality(document["quality"])
    counts["interventions"] = store.add_interventions(document["interventions"])
    counts["spans"] = store.add_spans(document["spans"])
    counts["requirements"] = store.add_requirements(document["requirements"])
    return counts


def _pair(add: Any, records: list[Any]) -> tuple[int, int]:
    inserted = 0
    for record in records:
        result = add(record)
        inserted += result[0] if isinstance(result, tuple) else 1
    return inserted, len(records) - inserted


def contract_hash(spec_path: Path, requirements_path: Path | None = None) -> dict[str, Any]:
    try:
        spec = spec_path.read_bytes()
    except OSError:
        raise ValueError("cannot read specification") from None
    if len(spec) > _MAX_SPEC:
        raise ValueError("specification too large")
    requirements: list[dict[str, Any]] = []
    if requirements_path is not None:
        try:
            raw = json.loads(requirements_path.read_bytes()[:_MAX_SPEC])
        except (OSError, ValueError):
            raise ValueError("invalid requirements file") from None
        items = raw.get("requirements") if isinstance(raw, dict) else None
        if not isinstance(items, list):
            raise ValueError("invalid requirements file")
        seen: set[str] = set()
        for item in items:
            identity = item.get("id") if isinstance(item, dict) else None
            if not isinstance(identity, str) or not _ID.fullmatch(identity) or identity in seen:
                raise ValueError("invalid requirement id")
            seen.add(identity)
            requirements.append({"id": identity, "mandatory": bool(item.get("mandatory", False))})
    return {"contract_sha256": hashlib.sha256(spec).hexdigest(), "bytes": len(spec), "requirements": requirements}


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise ValueError(message)


def _default_ledger() -> Path:
    from frontierease.telemetry import default_database_path

    return Path(default_database_path()).parent / "usage.sqlite3"


def main(argv: list[str] | None = None) -> int:
    parser = _Parser(prog="usage", add_help=False)
    sub = parser.add_subparsers(dest="command")
    record = sub.add_parser("record", add_help=False)
    record.add_argument("file", type=Path)
    record.add_argument("--ledger", type=Path)
    contract = sub.add_parser("contract", add_help=False)
    contract.add_argument("spec", type=Path)
    contract.add_argument("--requirements", type=Path)
    sync = sub.add_parser("sync", add_help=False)
    sync.add_argument("--telemetry", type=Path)
    sync.add_argument("--ledger", type=Path)
    sync.add_argument("--caller")
    sync.add_argument("--project")
    try:
        args = parser.parse_args(argv)
        if args.command == "sync":
            from frontierease.telemetry import TelemetryStore, default_database_path

            from .autoeval import sync_telemetry

            telemetry_path = args.telemetry or Path(default_database_path())
            if not telemetry_path.is_file():
                raise ValueError("telemetry database not found")
            counts = sync_telemetry(TelemetryStore(telemetry_path),
                                    EvaluationStore(args.ledger or telemetry_path.parent / "usage.sqlite3"),
                                    caller=args.caller, project_id=args.project)
            print(json.dumps(counts, sort_keys=True))
        elif args.command == "record":
            counts = record_document(load_document(args.file), EvaluationStore(args.ledger or _default_ledger()))
            print(json.dumps(counts, sort_keys=True))
        elif args.command == "contract":
            print(json.dumps(contract_hash(args.spec, args.requirements), sort_keys=True))
        else:
            raise ValueError("command required")
    except (ValueError, OSError):
        print("invalid usage or input", file=sys.stderr)
        return 2
    return 0
