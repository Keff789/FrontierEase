#!/usr/bin/env python3
"""Check release payloads without extracting them or printing private matches.

Usage: python scripts/check_release_artifacts.py dist/*.whl dist/*.tar.gz requirements.lock.txt SHA256SUMS
Optional private canaries: newline-separated FRONTIEREASE_RELEASE_CANARIES or --canary-file FILE.
Keep that file outside Git; values and input/member names are never printed. This is a
bounded pattern check, not proof that arbitrary encodings or unknown secrets are absent.
Loopback and IANA documentation addresses/domains are permitted public examples.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import ipaddress
import os
import re
import stat
import struct
import sys
import tarfile
import zipfile
import zlib
from pathlib import Path, PurePosixPath
from urllib.parse import unquote_to_bytes, urlsplit

MAX_ARTIFACT_BYTES = 32 * 1024 * 1024
MAX_MEMBER_BYTES = 16 * 1024 * 1024
MAX_EXPANDED_BYTES = 128 * 1024 * 1024
MAX_MEMBERS = 10_000
MAX_FINDINGS = 100
MAX_CANARY_BYTES = 64 * 1024

# Exceptions are restricted to the exact published, synthetic fixture bytes and
# specific rule categories, never whole directories. Changing one byte removes
# the exception. Canary checks and unsafe-member checks always apply.
# Rutherford fixtures come from the pinned MIT import recorded in source-provenance.md.
# Product fixtures exercise private-address policy and an isolated benchmark home.
FIXTURES: dict[str, tuple[str, frozenset[str]]] = {
    "benchmarks/run.py": (
        "23ecc3e606e71f0e0fe5776febb45c536a1a240afd8892f7f90eb5148e401c04",
        frozenset({"private-home-path"}),
    ),
    "tests/test_infersplice_config.py": (
        "efca71ab2b1fd07b4303e002edd0de55809a9aad8d567bfcfcbd2d90b1333a54",
        frozenset(
            {
                "private-address",
                "private-endpoint",
                "url-credentials",
                "machine-path",
                "credential-literal",
                "url-credential-parameter",
            }
        ),
    ),
    "tests/test_infersplice_egress.py": (
        "fdf0102e202c2bd6edd9880ac7b501eeafd9ad4838f82beecfc571dd0366bbe4",
        frozenset({"private-address"}),
    ),
    "third-party/rutherford/tests/test_login.py": (
        "758c9e07722254bd2f836b3e16defeedcdede64fa6e8816b7188b678eee9408f",
        frozenset({"machine-path", "bearer-token", "url-credentials", "url-credential-parameter"}),
    ),
    "third-party/rutherford/tests/test_sandbox.py": (
        "725d95183da36bd0fce6de99b3a60468ee8b21a6dcdedbc07686c3c41ed6406d",
        frozenset({"private-home-path"}),
    ),
    "third-party/rutherford/tests/test_session.py": (
        "1d4300804f03567790e03430838f654d9dbc7bc0ddb7235116dc2829940bbfd5",
        frozenset(
            {
                "private-key",
                "provider-token",
                "bearer-token",
                "jwt-token",
                "url-credentials",
                "url-credential-parameter",
            }
        ),
    ),
    "third-party/rutherford/tests/test_tomltext.py": (
        "080c91d2603197a504c1e5a883cf9a4f29eb8289404922331d5af9a1215d09de",
        frozenset({"private-home-path"}),
    ),
}
# This pinned upstream module documents a synthetic URL containing userinfo.
for _auth_path in ("src/rutherford/acp/auth.py", "rutherford/acp/auth.py"):
    FIXTURES[_auth_path] = (
        "dcd139a733452175ace197304fbc6ee6e8db5e006a9dcba3e6bc75cfff79f6ec",
        frozenset({"url-credentials", "url-credential-parameter"}),
    )

HOME_PATH = re.compile(
    rb"(?:/(?:home|Users)/|[A-Za-z]:[\\/]+(?:Users|Documents and Settings)[\\/]+)[^\s\"'<>`,;:)\]}]+"
)
MACHINE_PATH = re.compile(rb"(?:/run/user/[0-9]+/|/private/var/" rb"folders/|/media/" rb"[^/\s]+/|file:" rb"///(?!\$))")
IPV4 = re.compile(rb"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\w.])")
URL = re.compile(rb"\b[a-zA-Z][a-zA-Z0-9+.-]*://[^\s\"'<>`\\]+")
URL_SECRET = re.compile(
    r"(?i)(?:^|[&;])(?:api[_-]?key|access[_-]?token|refresh[_-]?token|client[_-]?secret|password|token|sig|signature)=([^&;]+)"
)
CREDENTIALS = {
    "private-key": re.compile(rb"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----"),
    "provider-token": re.compile(
        rb"(?<![\w-])(?:sk-(?:proj-|ant-)?[A-Za-z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9]{30,}"
        rb"|github_pat_[A-Za-z0-9_]{30,}|glpat-[A-Za-z0-9_-]{20,}|xox[baprs]-[A-Za-z0-9-]{20,}"
        rb"|(?:AKIA|ASIA)[A-Z0-9]{16})(?![\w-])"
    ),
    "bearer-token": re.compile(rb"(?i)\bauthorization\s*:\s*bearer\s+[A-Za-z0-9._~+/-]{12,}"),
    "jwt-token": re.compile(rb"(?<![\w-])eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),
    "credential-literal": re.compile(
        rb"(?i)\b(?:api[_-]?key|access[_-]?token|refresh[_-]?token|client[_-]?secret|password|passwd)"
        rb"[\"']?\s*[:=]\s*[\"'][A-Za-z0-9_+./=-]{12,}[\"']"
    ),
}
PRIVATE_NETWORKS = tuple(
    ipaddress.ip_network(value)
    for value in (
        "10" + ".0.0.0/8",
        "172" + ".16.0.0/12",
        "192" + ".168.0.0/16",
        "169" + ".254.0.0/16",
        "100" + ".64.0.0/10",
        "fc00::/7",
        "fe80::/10",
    )
)
PRIVATE_HOST_SUFFIXES = (".local", ".lan", ".internal", ".localdomain", ".home.arpa", ".ts.net")
SENSITIVE_COMPONENTS = {".git", ".venv", "__pycache__", ".ssh", ".aws", ".codex", ".claude", ".cache"}
SENSITIVE_NAMES = {".netrc", ".pypirc", ".npmrc", "auth.json", "credentials", "id_rsa", "id_ed25519", ".DS_Store"}
ARCHIVE_SUFFIXES = (".whl", ".zip", ".tar", ".tar.gz", ".tgz", ".gz", ".bz2", ".xz", ".7z")


class Rejected(Exception):
    """An artifact cannot be safely and completely inspected within the bounds."""


class QuietParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        self.exit(2, "Invalid command-line arguments; use --help.\n")


def bounded_read(stream, limit: int) -> bytes:
    data = stream.read(limit + 1)
    if len(data) > limit:
        raise Rejected("size-limit")
    return data


def unsafe_name(name: str) -> bool:
    # Backslashes and drive prefixes have platform-dependent path semantics.
    return (
        not name
        or name.startswith("/")
        or "\\" in name
        or ":" in name
        or any(ord(char) < 32 or ord(char) == 127 for char in name)
        or any(part in {"", ".", ".."} for part in name.rstrip("/").split("/"))
    )


def sensitive_name(name: str) -> bool:
    parts = PurePosixPath(name).parts
    basename = parts[-1] if parts else ""
    return (
        bool(set(parts) & SENSITIVE_COMPONENTS)
        or basename in SENSITIVE_NAMES
        or basename.endswith((".pyc", ".pyo", ".p12", ".pfx", ".key"))
        or (basename.startswith(".env") and basename not in {".env.example", ".env.sample", ".env.template"})
    )


def fixture_rules(name: str, data: bytes) -> frozenset[str]:
    # Strip exactly one sdist root, rather than accepting arbitrary suffix paths.
    parts = name.split("/", 1)
    relative = parts[1] if len(parts) == 2 and re.fullmatch(r"frontierease-[0-9][\w.+-]*", parts[0]) else name
    entry = FIXTURES.get(relative)
    return entry[1] if entry and hashlib.sha256(data).hexdigest() == entry[0] else frozenset()


def private_address(value: str) -> bool:
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return False
    return any(address.version == network.version and address in network for network in PRIVATE_NETWORKS)


class Scanner:
    def __init__(self, canaries: tuple[bytes, ...] = ()) -> None:
        self.canaries = canaries
        self.findings: list[str] = []
        self.expanded = 0
        self.members = 0

    def flag(self, location: str, rule: str, data: bytes = b"", offset: int = 0) -> None:
        if len(self.findings) < MAX_FINDINGS:
            line = data.count(b"\n", 0, offset) + 1
            self.findings.append(f"{location}: line[{line}] {rule}")

    def payload(self, name: str, data: bytes, location: str) -> None:
        self.expanded += len(data)
        if self.expanded > MAX_EXPANDED_BYTES:
            raise Rejected("expanded-size-limit")
        exempt = fixture_rules(name, data)
        variants = [data]
        # Bounded percent decoding catches URL-encoded endpoints/canaries too.
        for _ in range(2):
            decoded = unquote_to_bytes(variants[-1]) if b"%" in variants[-1] else variants[-1]
            if decoded == variants[-1]:
                break
            variants.append(decoded)
        seen: set[str] = set()
        for content in variants:

            def report(rule: str, offset: int) -> None:
                if rule not in seen and (rule not in exempt or rule == "private-canary"):
                    self.flag(location, rule, content, offset)
                    seen.add(rule)

            for canary in self.canaries:
                offset = content.find(canary)
                if offset >= 0:
                    report("private-canary", offset)
            for rule, pattern in {"private-home-path": HOME_PATH, "machine-path": MACHINE_PATH, **CREDENTIALS}.items():
                found = pattern.search(content)
                if found:
                    report(rule, found.start())
            for match in IPV4.finditer(content):
                if private_address(match.group().decode("ascii")):
                    report("private-address", match.start())
                    break
            for match in URL.finditer(content):
                try:
                    parsed = urlsplit(match.group().decode("utf-8"))
                    hostname = (parsed.hostname or "").lower().rstrip(".")
                    if parsed.username is not None and parsed.password is not None:
                        report("url-credentials", match.start())
                    for component in (parsed.query, parsed.fragment):
                        if any(secret[1] != "..." for secret in URL_SECRET.finditer(component)):
                            report("url-credential-parameter", match.start())
                    if private_address(hostname) or hostname.endswith(PRIVATE_HOST_SUFFIXES):
                        report("private-endpoint", match.start())
                except (ValueError, UnicodeError):
                    # Code may describe URL regexes; binaries may resemble URLs.
                    continue

    def member(self, name: str, data: bytes, location: str) -> None:
        if unsafe_name(name):
            self.flag(location, "unsafe-member-path")
        if sensitive_name(name):
            self.flag(location, "sensitive-member-name")
        self.payload("", name.encode("utf-8", errors="surrogatepass"), f"{location} name")
        self.payload(name, data, location)

    def count_member(self) -> int:
        self.members += 1
        if self.members > MAX_MEMBERS:
            raise Rejected("member-count-limit")
        return self.members

    def wheel(self, raw: bytes, location: str) -> None:
        # Bound central-directory allocation before ZipFile builds its entry list.
        end = raw.rfind(b"PK\x05\x06")
        if end < 0 or len(raw) - end < 22:
            raise Rejected("invalid-archive")
        disk, central_disk, disk_count, count, size, offset, comment_size = struct.unpack_from("<4H2LH", raw, end + 4)
        if (
            disk
            or central_disk
            or disk_count != count
            or count > MAX_MEMBERS
            or count == 0xFFFF
            or size == 0xFFFFFFFF
            or offset == 0xFFFFFFFF
            or offset + size > end
            or end + 22 + comment_size != len(raw)
        ):
            raise Rejected("unsupported-archive")
        # Do not trust the EOCD entry count: ZipFile reads every central entry
        # even when an adversary declares a smaller count.
        position = offset
        actual_count = 0
        while position < offset + size:
            if raw[position : position + 4] != b"PK\x01\x02" or position + 46 > offset + size:
                raise Rejected("invalid-archive")
            lengths = struct.unpack_from("<3H", raw, position + 28)
            position += 46 + sum(lengths)
            actual_count += 1
            if actual_count > MAX_MEMBERS:
                raise Rejected("member-count-limit")
        if position != offset + size or actual_count != count:
            raise Rejected("invalid-archive")
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            self.payload("", archive.comment, f"{location} metadata")
            if len(archive.infolist()) != count:
                raise Rejected("invalid-archive")
            seen: set[str] = set()
            for info in archive.infolist():
                number = self.count_member()
                member_location = f"{location} member[{number}]"
                if info.filename in seen:
                    raise Rejected("duplicate-member")
                seen.add(info.filename)
                mode = info.external_attr >> 16
                if (
                    info.flag_bits & 1
                    or stat.S_ISLNK(mode)
                    or (stat.S_IFMT(mode) not in {0, stat.S_IFREG, stat.S_IFDIR})
                ):
                    raise Rejected("unsupported-member")
                if info.file_size > MAX_MEMBER_BYTES:
                    raise Rejected("member-size-limit")
                if info.filename.lower().endswith(ARCHIVE_SUFFIXES) and not info.is_dir():
                    raise Rejected("nested-archive")
                self.payload("", info.comment + info.extra, f"{member_location} metadata")
                with archive.open(info) as stream:
                    self.member(info.filename, bounded_read(stream, MAX_MEMBER_BYTES), member_location)

    def sdist(self, raw: bytes, location: str, compressed: bool) -> None:
        if compressed:
            if len(raw) < 10:
                raise Rejected("invalid-archive")
            position = 10
            if raw[3] & 4:
                if len(raw) < position + 2:
                    raise Rejected("invalid-archive")
                position += 2 + struct.unpack_from("<H", raw, position)[0]
            for flag in (8, 16):
                if raw[3] & flag:
                    end = raw.find(b"\0", position)
                    if end < 0 or end > MAX_MEMBER_BYTES:
                        raise Rejected("invalid-archive")
                    position = end + 1
            self.payload("", raw[:position], f"{location} gzip metadata")
            with gzip.GzipFile(fileobj=io.BytesIO(raw)) as stream:
                raw = bounded_read(stream, MAX_EXPANDED_BYTES)
        if len(raw) > MAX_EXPANDED_BYTES:
            raise Rejected("expanded-size-limit")
        # Parse a bounded uncompressed buffer: oversized PAX/GNU headers cannot
        # make the archive parser allocate beyond the expanded-input limit.
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as archive:
            seen: set[str] = set()
            for info in archive:
                number = self.count_member()
                member_location = f"{location} member[{number}]"
                if not (info.isfile() or info.isdir()):
                    raise Rejected("unsupported-member")
                if info.name in seen:
                    raise Rejected("duplicate-member")
                seen.add(info.name)
                if info.uid or info.gid or info.uname not in {"", "root"} or info.gname not in {"", "root"}:
                    self.flag(member_location, "machine-owner-metadata")
                if info.size > MAX_MEMBER_BYTES:
                    raise Rejected("member-size-limit")
                if info.name.lower().endswith(ARCHIVE_SUFFIXES) and not info.isdir():
                    raise Rejected("nested-archive")
                metadata = "\n".join([info.uname, info.gname, *info.pax_headers.keys(), *info.pax_headers.values()])
                self.payload("", metadata.encode("utf-8"), f"{member_location} metadata")
                stream = archive.extractfile(info) if info.isfile() else None
                if stream is None:
                    self.member(info.name, b"", member_location)
                else:
                    with stream:
                        self.member(info.name, bounded_read(stream, MAX_MEMBER_BYTES), member_location)

    def artifact(self, path: Path, number: int) -> None:
        location = f"artifact[{number}]"
        try:
            if not path.is_file() or path.is_symlink():
                raise Rejected("invalid-input-file")
            with path.open("rb") as stream:
                raw = bounded_read(stream, MAX_ARTIFACT_BYTES)
            self.payload("", path.name.encode("utf-8"), f"{location} name")
            if path.name.endswith((".whl", ".zip")):
                self.wheel(raw, location)
            elif path.name.endswith((".tar.gz", ".tgz", ".tar")):
                self.sdist(raw, location, not path.name.endswith(".tar"))
            elif raw.startswith((b"PK\x03\x04", b"\x1f\x8b")) or path.name.lower().endswith(ARCHIVE_SUFFIXES):
                raise Rejected("unsupported-archive")
            else:
                raw.decode("utf-8")
                if b"\0" in raw:
                    raise Rejected("unsupported-plain-file")
                self.payload("", raw, location)
                if path.name in {"SHA256SUMS", "SHA256SUMS.txt"}:
                    for line in raw.splitlines():
                        if not line.strip():
                            continue
                        match = re.fullmatch(rb"[0-9a-fA-F]{64} [ *](.+)", line)
                        if not match or unsafe_name(match[1].decode("utf-8").removeprefix("./")):
                            self.flag(location, "unsafe-checksum-path")
        except Rejected as exc:
            self.flag(location, str(exc))
        except (
            OSError,
            EOFError,
            ValueError,
            UnicodeError,
            zipfile.BadZipFile,
            tarfile.TarError,
            zlib.error,
            struct.error,
            OverflowError,
            RuntimeError,
            NotImplementedError,
        ):
            self.flag(location, "unreadable-artifact")


def load_canaries(file: Path | None) -> tuple[bytes, ...]:
    raw = os.environ.get("FRONTIEREASE_RELEASE_CANARIES", "").encode("utf-8")
    if len(raw) > MAX_CANARY_BYTES:
        raise Rejected("invalid-canary-input")
    if file is not None:
        with file.open("rb") as stream:
            raw += b"\n" + bounded_read(stream, MAX_CANARY_BYTES)
    values = tuple(dict.fromkeys(value for value in raw.splitlines() if value))
    if len(raw) > MAX_CANARY_BYTES or len(values) > 128 or any(not 4 <= len(value) <= 4096 for value in values):
        raise Rejected("invalid-canary-input")
    return values


def main(argv: list[str] | None = None) -> int:
    parser = QuietParser(description=__doc__)
    parser.add_argument("--canary-file", type=Path, help="Private newline-separated values; never echoed.")
    parser.add_argument("artifacts", type=Path, nargs="+", help="Wheel, sdist, requirements or checksum files.")
    arguments = parser.parse_args(argv)
    if len(arguments.artifacts) > 64:
        print("Release artifact check failed: artifact-count-limit.", file=sys.stderr)
        return 2
    try:
        scanner = Scanner(load_canaries(arguments.canary_file))
    except (OSError, UnicodeError, Rejected):
        print("Release artifact check failed: invalid-canary-input.", file=sys.stderr)
        return 2
    for number, artifact in enumerate(arguments.artifacts, 1):
        scanner.artifact(artifact, number)
    if scanner.findings:
        print("Release artifact check failed:", file=sys.stderr)
        print("\n".join(scanner.findings), file=sys.stderr)
        if len(scanner.findings) == MAX_FINDINGS:
            print("Finding limit reached; additional findings may be omitted.", file=sys.stderr)
        return 1
    print(
        f"Release artifact check passed: {len(arguments.artifacts)} artifact(s), {scanner.members} archive member(s)."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
