"""OTLP/JSON collector server and file ingestion helpers."""

from __future__ import annotations

import argparse
import json
import socket
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, NoReturn

from .ledger import UsageLedger
from .parsers_claude import parse_claude_otlp_logs, parse_claude_result
from .parsers_codex import parse_codex_exec_jsonl, parse_codex_otlp_logs

_MAX_FILE = 16 * 1024 * 1024
_MAX_BODY = 1024 * 1024
_FORMATS = ("claude-result", "codex-exec", "claude-otlp", "codex-otlp")


def _decode(data: bytes) -> str:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError("malformed usage content") from None


def _load(text: str) -> Any:
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        raise ValueError("malformed JSON content") from None


def ingest_file(
    path: str | Path, fmt: str, ledger: UsageLedger, project_id: str | None = None
) -> tuple[int, int]:
    if fmt not in _FORMATS:
        raise ValueError("unknown usage format")
    target = Path(path)
    try:
        if target.stat().st_size > _MAX_FILE:
            raise ValueError("usage file too large")
        data = target.read_bytes()
    except OSError:
        raise ValueError("cannot read usage file") from None
    if len(data) > _MAX_FILE:
        raise ValueError("usage file too large")
    text = _decode(data)
    if fmt == "codex-exec":
        lines = text.splitlines()
        for line in lines:
            if line.strip():
                _load(line)
        events = parse_codex_exec_jsonl(lines, project_id=project_id)
    else:
        payload = _load(text)
        if fmt == "claude-result":
            events = parse_claude_result(payload, project_id=project_id)
        elif fmt == "claude-otlp":
            events = parse_claude_otlp_logs(payload)
        else:
            events = parse_codex_otlp_logs(payload)
    return ledger.add(events)


def _reply(handler: BaseHTTPRequestHandler, status: int, body: bytes = b"") -> None:
    handler.send_response(status)
    handler.send_header("Content-Length", str(len(body)))
    if body:
        handler.send_header("Content-Type", "application/json")
    handler.end_headers()
    if body:
        handler.wfile.write(body)


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    ledger: UsageLedger

    def log_message(self, format: str, *args: Any) -> None:
        pass

    def __getattr__(self, name: str) -> Any:
        if name.startswith("do_"):
            return self._not_allowed
        raise AttributeError(name)

    def _content_length(self) -> int | None:
        raw = self.headers.get("Content-Length")
        if raw is None:
            return 0
        try:
            length = int(raw)
        except ValueError:
            return None
        return length if length >= 0 else None

    def _drain(self, length: int) -> None:
        if length > 0:
            self.rfile.read(length)

    def _not_allowed(self) -> None:
        self.close_connection = True
        _reply(self, 405)

    def do_POST(self) -> None:
        path = self.path.split("?", 1)[0]
        if path == "/v1/logs":
            self._logs()
        elif path in ("/v1/metrics", "/v1/traces"):
            length = self._content_length()
            if length is None:
                length = 0
            self._drain(min(length, _MAX_BODY))
            if length > _MAX_BODY:
                self.close_connection = True
            _reply(self, 200, b"{}")
        else:
            self.close_connection = True
            _reply(self, 404)

    def _logs(self) -> None:
        content_type = self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        if content_type != "application/json":
            self.close_connection = True
            _reply(self, 415)
            return
        length = self._content_length()
        if length is None:
            _reply(self, 400)
            return
        if length > _MAX_BODY:
            self._drain(min(length, _MAX_BODY + 1))
            self.close_connection = True
            _reply(self, 413)
            return
        body = self.rfile.read(length)
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            _reply(self, 400)
            return
        events = parse_claude_otlp_logs(payload) + parse_codex_otlp_logs(payload)
        self.ledger.add(events)
        _reply(self, 200, b"{}")


def make_server(
    ledger: UsageLedger, host: str = "127.0.0.1", port: int = 0
) -> ThreadingHTTPServer:
    if host not in ("127.0.0.1", "::1"):
        raise ValueError("unsupported bind host")
    handler = type("UsageHandler", (_Handler,), {"ledger": ledger})
    if host == "::1":
        class Server(ThreadingHTTPServer):
            address_family = socket.AF_INET6

        return Server((host, port), handler)
    return ThreadingHTTPServer((host, port), handler)


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise ValueError(message)


def _argument_parser() -> _Parser:
    parser = _Parser(prog="collector", add_help=False)
    subcommands = parser.add_subparsers(dest="command")
    collect = subcommands.add_parser("collect", add_help=False)
    collect.add_argument("--port", type=int, default=4318)
    collect.add_argument("--ledger")
    ingest = subcommands.add_parser("ingest", add_help=False)
    ingest.add_argument("file")
    ingest.add_argument("--format", required=True, choices=_FORMATS)
    ingest.add_argument("--ledger")
    ingest.add_argument("--project")
    return parser


def _default_ledger() -> Path:
    try:
        from frontierease.telemetry import default_database_path

        base = Path(default_database_path()).parent
    except ImportError:
        base = Path.cwd()
    return base / "usage.sqlite3"


def main(argv: list[str] | None = None) -> int:
    try:
        args = _argument_parser().parse_args(argv)
    except ValueError:
        print("invalid usage", file=sys.stderr)
        return 2
    if args.command == "collect":
        if not (0 <= args.port <= 65535):
            print("invalid usage", file=sys.stderr)
            return 2
        ledger_path = Path(args.ledger) if args.ledger else _default_ledger()
        try:
            server = make_server(UsageLedger(ledger_path), "127.0.0.1", args.port)
        except (OSError, ValueError):
            print("invalid usage", file=sys.stderr)
            return 2
        print(f"listening 127.0.0.1:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
        return 0
    if args.command == "ingest":
        ledger_path = Path(args.ledger) if args.ledger else _default_ledger()
        try:
            inserted, duplicates = ingest_file(
                args.file, args.format, UsageLedger(ledger_path), project_id=args.project
            )
        except (OSError, ValueError):
            print("invalid usage", file=sys.stderr)
            return 2
        print(f"inserted {inserted} duplicates {duplicates}")
        return 0
    print("invalid usage", file=sys.stderr)
    return 2
