"""Local, cross-process admission without sharing jobs or conversation state.

Every stdio process owns its jobs. This catalogue only schedules explicit resource
keys and canonical workspaces. A grant lasts until the caller confirms that worker
cleanup has finished. Owner death *quarantines* grants; time and PID reuse never
prove that an external worker has stopped. There is deliberately no TTL reclaim.

Linux process identities, advisory owner locks and pidfd notifications complement
SQLite's atomic admission. Datagram wakeups are hints; every admission rechecks
the catalogue in a transaction. No provider, credential, prompt or model call is
needed. The catalogue must reside in a private local directory, not on NFS.
"""

from __future__ import annotations

import asyncio
import fcntl
import json
import math
import os
import re
import secrets
import socket
import sqlite3
import stat
import time
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .errors import BackendError

_SCHEMA_VERSION = 1
_OWNER_RECHECK_SECONDS = 0.5
_OWNER_ID = re.compile(r"[0-9a-f]{32}")
_SCHEMA = """
CREATE TABLE IF NOT EXISTS scheduler_meta(version INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS owners(
    owner_id TEXT PRIMARY KEY, pid INTEGER NOT NULL, identity TEXT NOT NULL,
    address TEXT NOT NULL, state TEXT NOT NULL CHECK(state IN ('active', 'closed', 'dead'))
);
CREATE TABLE IF NOT EXISTS resources(resource_key TEXT PRIMARY KEY, capacity INTEGER NOT NULL CHECK(capacity > 0));
CREATE TABLE IF NOT EXISTS tickets(
    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id TEXT NOT NULL UNIQUE, generation TEXT NOT NULL,
    owner_id TEXT NOT NULL REFERENCES owners(owner_id),
    state TEXT NOT NULL CHECK(state IN ('queued', 'granted', 'quarantined')),
    workspace TEXT, write_access INTEGER NOT NULL CHECK(write_access IN (0, 1)),
    deadline_ns INTEGER NOT NULL, paths TEXT
);
CREATE TABLE IF NOT EXISTS ticket_resources(
    ticket_id TEXT NOT NULL REFERENCES tickets(ticket_id) ON DELETE CASCADE,
    resource_key TEXT NOT NULL REFERENCES resources(resource_key),
    PRIMARY KEY(ticket_id, resource_key)
);
CREATE INDEX IF NOT EXISTS ticket_owner ON tickets(owner_id);
"""


@dataclass(frozen=True)
class _Ticket:
    ticket_id: str
    owner_id: str
    state: str
    workspace: Path | None
    write: bool
    resources: frozenset[str]
    paths: tuple[Path, ...] | None = None

    @property
    def scope(self) -> tuple[Path, ...]:
        if self.paths:
            return self.paths
        return (self.workspace,) if self.workspace is not None else ()


@dataclass(frozen=True)
class Reservation:
    """An owner- and generation-bound grant; release only after actual teardown."""

    ticket_id: str
    generation: str
    owner_id: str
    queue_seconds: float
    _scheduler: SharedScheduler

    def release(self, *, cleanup_confirmed: bool = False) -> None:
        """Confirm that no worker using this grant remains, including descendants.

        Cancellation or a shutdown grace deadline alone is not cleanup evidence.
        An uncertain teardown must leave this reservation held or quarantined.
        Repeated release of this same reservation is harmless.
        """
        if cleanup_confirmed is not True:
            raise BackendError("scheduler_cleanup_required")
        self._scheduler._release(self)

    def quarantine(self) -> None:
        """Keep the grant unavailable when the worker cannot confirm teardown."""
        self._scheduler._quarantine(self)


def _process_identity(pid: int) -> str | None:
    """Boot identity plus /proc start ticks protects against stale PID reuse."""
    try:
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        # fields starts at stat field 3; process start time is stat field 22.
        if fields[0] == "Z":
            return None
        return f"{boot}:{fields[19]}"
    except (OSError, IndexError):
        return None


def _private_directory(path: Path) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise BackendError("scheduler_state_permissions")


def _private_file(path: Path, *, exclusive: bool = False) -> int:
    flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC
    if exclusive:
        flags |= os.O_EXCL
    fd = os.open(path, flags, 0o600)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        os.close(fd)
        raise BackendError("scheduler_state_permissions")
    return fd


def _overlap(first: Path, second: Path) -> bool:
    return first.is_relative_to(second) or second.is_relative_to(first)


def _workspace_conflict(first: _Ticket, second: _Ticket) -> bool:
    return (
        first.workspace is not None
        and second.workspace is not None
        and (first.write or second.write)
        and any(_overlap(a, b) for a in first.scope for b in second.scope)
    )


class SharedScheduler:
    """One trusted process owner attached to a shared local scheduling catalogue.

    Resource keys are operator configuration identifiers, never inferred from
    endpoint URLs or credentials. Every process using a constrained backend must
    use the same directory, resource key and capacity. Conflicting declarations
    fail closed. Construction and SQLite failures never fall back to local limits.
    """

    def __init__(self, state_dir: Path) -> None:
        self.state_dir = Path(state_dir).absolute()
        self.owner_id = secrets.token_hex(16)
        self._pid = os.getpid()
        self._identity = _process_identity(self._pid)
        self._closed = False
        self._lock_fd: int | None = None
        self._socket: socket.socket | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._event = asyncio.Event()
        self._pidfds: dict[str, int] = {}
        self._handed_out: set[str] = set()
        self._db = self.state_dir / "scheduler.sqlite3"
        try:
            if self._identity is None:
                raise BackendError("scheduler_process_identity_unavailable")
            _private_directory(self.state_dir)
            _private_directory(self.state_dir / "owners")
            fd = _private_file(self._db)
            os.close(fd)
            self._lock_fd = _private_file(self.state_dir / "owners" / self.owner_id, exclusive=True)
            fcntl.flock(self._lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._socket = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
            self._socket.setblocking(False)
            # Abstract Linux sockets avoid the short sockaddr_un filesystem path
            # limit. The random address is recorded only in the private catalogue;
            # messages carry no authority and can only trigger an atomic recheck.
            self._address = "\0frontierease-" + self.owner_id
            self._socket.bind(self._address)
            with self._connection() as db:
                db.execute("PRAGMA journal_mode=WAL")
                db.executescript(_SCHEMA)
                # Additive column: older processes sharing this catalogue ignore it and
                # treat such tickets as whole-workspace grants, which is only stricter.
                if "paths" not in {row[1] for row in db.execute("PRAGMA table_info(tickets)")}:
                    try:
                        db.execute("ALTER TABLE tickets ADD COLUMN paths TEXT")
                    except sqlite3.OperationalError:
                        # Another process added it concurrently.
                        if "paths" not in {row[1] for row in db.execute("PRAGMA table_info(tickets)")}:
                            raise
            with self._transaction() as db:
                versions = db.execute("SELECT version FROM scheduler_meta").fetchall()
                if not versions:
                    db.execute("INSERT INTO scheduler_meta VALUES (?)", (_SCHEMA_VERSION,))
                elif len(versions) != 1 or versions[0][0] != _SCHEMA_VERSION:
                    raise BackendError("scheduler_schema_mismatch")
                db.execute(
                    "INSERT INTO owners VALUES (?, ?, ?, ?, 'active')",
                    (self.owner_id, self._pid, self._identity, self._address),
                )
                self._dispatch(db)
                addresses = self._addresses(db)
            self._notify(addresses)
        except (OSError, sqlite3.Error) as exc:
            self._dispose()
            raise BackendError("scheduler_unavailable") from exc
        except BaseException:
            self._dispose()
            raise

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self._db, isolation_level=None, timeout=1.0)
        try:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA synchronous=FULL")
            db.execute("PRAGMA busy_timeout=1000")
            yield db
        finally:
            db.close()

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        try:
            with self._connection() as db:
                db.execute("BEGIN IMMEDIATE")
                try:
                    yield db
                    db.execute("COMMIT")
                except BaseException:
                    db.execute("ROLLBACK")
                    raise
        except sqlite3.Error as exc:
            raise BackendError("scheduler_unavailable") from exc

    def _assert_process(self) -> None:
        if os.getpid() != self._pid or _process_identity(self._pid) != self._identity:
            raise BackendError("scheduler_process_changed")

    def _assert_open(self) -> None:
        self._assert_process()
        if self._closed:
            raise BackendError("scheduler_closed")

    def _owner_alive(self, owner: sqlite3.Row) -> bool:
        if owner["state"] != "active" or not _OWNER_ID.fullmatch(owner["owner_id"]):
            return False
        if _process_identity(owner["pid"]) != owner["identity"]:
            return False
        try:
            fd = os.open(self.state_dir / "owners" / owner["owner_id"], os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC)
            try:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return True
                fcntl.flock(fd, fcntl.LOCK_UN)
                return False
            finally:
                os.close(fd)
        except OSError:
            return False

    def _reconcile(self, db: sqlite3.Connection) -> None:
        for owner in db.execute("SELECT * FROM owners WHERE state = 'active'").fetchall():
            if not self._owner_alive(owner):
                db.execute("UPDATE owners SET state = 'dead' WHERE owner_id = ?", (owner["owner_id"],))
                db.execute("DELETE FROM tickets WHERE owner_id = ? AND state = 'queued'", (owner["owner_id"],))
                db.execute(
                    "UPDATE tickets SET state = 'quarantined' WHERE owner_id = ? AND state = 'granted'",
                    (owner["owner_id"],),
                )
        db.execute("DELETE FROM tickets WHERE state = 'queued' AND deadline_ns <= ?", (time.monotonic_ns(),))

    @staticmethod
    def _tickets(db: sqlite3.Connection) -> list[_Ticket]:
        resources: dict[str, set[str]] = {}
        for row in db.execute("SELECT ticket_id, resource_key FROM ticket_resources"):
            resources.setdefault(row["ticket_id"], set()).add(row["resource_key"])
        return [
            _Ticket(
                row["ticket_id"],
                row["owner_id"],
                row["state"],
                Path(row["workspace"]) if row["workspace"] is not None else None,
                bool(row["write_access"]),
                frozenset(resources.get(row["ticket_id"], set())),
                tuple(Path(item) for item in json.loads(row["paths"])) if row["paths"] else None,
            )
            for row in db.execute("SELECT * FROM tickets ORDER BY sequence")
        ]

    def _dispatch(self, db: sqlite3.Connection) -> None:
        self._reconcile(db)
        tickets = self._tickets(db)
        capacities = {row["resource_key"]: row["capacity"] for row in db.execute("SELECT * FROM resources")}
        held = [ticket for ticket in tickets if ticket.state != "queued"]
        used = Counter(key for ticket in held for key in ticket.resources)
        # Preserve sequence among conflicting requests. An older waiter holds
        # no running capacity, so work requiring disjoint resources can proceed.
        waiting: list[_Ticket] = []
        for ticket in tickets:
            if ticket.state != "queued":
                continue
            if (
                any(used[key] >= capacities[key] for key in ticket.resources)
                or any(_workspace_conflict(ticket, other) for other in held)
                or any(ticket.resources & other.resources or _workspace_conflict(ticket, other) for other in waiting)
            ):
                waiting.append(ticket)
                continue
            db.execute("UPDATE tickets SET state = 'granted' WHERE ticket_id = ?", (ticket.ticket_id,))
            held.append(ticket)
            used.update(ticket.resources)

    @staticmethod
    def _addresses(db: sqlite3.Connection) -> list[str]:
        return [row[0] for row in db.execute("SELECT address FROM owners WHERE state = 'active'")]

    def _notify(self, addresses: list[str]) -> None:
        if self._socket is None:
            return
        for address in addresses:
            if address == self._address:
                self._event.set()
                continue
            try:
                self._socket.sendto(b"!", address)
            except OSError:
                # Wakeups are hints. pidfd events and the separate queue deadline
                # bound recovery from owner death or a dropped datagram.
                pass

    def _drain(self) -> None:
        if self._socket is None:
            return
        while True:
            try:
                self._socket.recv(1)
            except (BlockingIOError, OSError):
                break
        self._event.set()

    def _ensure_loop(self) -> None:
        loop = asyncio.get_running_loop()
        if self._loop is loop:
            return
        if self._loop is not None and not self._loop.is_closed():
            raise BackendError("scheduler_loop_changed")
        self._event = asyncio.Event()
        self._loop = loop
        if self._socket is not None:
            loop.add_reader(self._socket.fileno(), self._drain)

    def _watch_owners(self, owners: list[sqlite3.Row]) -> bool:
        """Return whether any peer lacks kernel exit notification."""
        if self._loop is None:
            return bool(owners)
        needs_recheck = False
        live = {owner["owner_id"] for owner in owners if owner["owner_id"] != self.owner_id}
        for owner_id in set(self._pidfds) - live:
            self._loop.remove_reader(self._pidfds[owner_id])
            os.close(self._pidfds.pop(owner_id))
        for owner in owners:
            owner_id = owner["owner_id"]
            if owner_id == self.owner_id or owner_id in self._pidfds:
                continue
            try:
                fd = os.pidfd_open(owner["pid"], 0)
            except (OSError, AttributeError):
                needs_recheck = True
                continue
            if _process_identity(owner["pid"]) != owner["identity"]:
                os.close(fd)
                self._event.set()
                continue
            try:
                self._loop.add_reader(fd, self._owner_exit, owner_id)
            except (OSError, NotImplementedError):
                os.close(fd)
                needs_recheck = True
            else:
                self._pidfds[owner_id] = fd
        return needs_recheck

    def _owner_exit(self, owner_id: str) -> None:
        fd = self._pidfds.pop(owner_id, None)
        if fd is not None:
            if self._loop is not None:
                self._loop.remove_reader(fd)
            os.close(fd)
        self._event.set()

    @staticmethod
    def _validated_resources(resources: Mapping[str, int]) -> dict[str, int]:
        values = dict(resources)
        if len(values) > 128 or any(
            not isinstance(key, str)
            or not key
            or len(key) > 256
            or any(ord(char) < 32 or ord(char) == 127 for char in key)
            or not isinstance(capacity, int)
            or isinstance(capacity, bool)
            or not 1 <= capacity <= 100000
            for key, capacity in values.items()
        ):
            raise BackendError("scheduler_invalid_resources")
        return values

    async def acquire(
        self,
        resources: Mapping[str, int],
        *,
        workspace: Path | None = None,
        write: bool = False,
        paths: Sequence[Path] | None = None,
        queue_timeout_seconds: float = 600.0,
    ) -> Reservation:
        """Queue one atomic grant; execution timeout starts after this returns.

        Cancelling this await only removes its unstarted request. It cannot revoke
        a reservation already returned to a worker. Queue waiters use local
        notifications and owner-death events. When pidfds are blocked, the scheduler
        rechecks owner identity locally while clients stay in the same blocking call.
        """
        self._assert_open()
        self._ensure_loop()
        values = self._validated_resources(resources)
        if not math.isfinite(queue_timeout_seconds) or not 0 < queue_timeout_seconds <= 86400:
            raise BackendError("scheduler_invalid_queue_timeout")
        try:
            canonical = Path(workspace).resolve(strict=True) if workspace is not None else None
        except (OSError, RuntimeError) as exc:
            raise BackendError("scheduler_invalid_workspace") from exc
        if canonical is not None and not canonical.is_dir():
            raise BackendError("scheduler_invalid_workspace")
        scoped: list[str] | None = None
        if paths:
            # Declared paths narrow a write grant inside its workspace; they may not exist yet.
            if canonical is None or not write:
                raise BackendError("invalid_paths")
            scoped = []
            for item in paths:
                resolved = Path(item).resolve(strict=False)
                if resolved == canonical or not resolved.is_relative_to(canonical):
                    raise BackendError("invalid_paths")
                scoped.append(str(resolved))
        ticket_id, generation = secrets.token_hex(16), secrets.token_hex(24)
        started = time.monotonic()
        deadline = started + queue_timeout_seconds
        with self._transaction() as db:
            for key, capacity in values.items():
                current = db.execute("SELECT capacity FROM resources WHERE resource_key = ?", (key,)).fetchone()
                if current is not None and current[0] != capacity:
                    # Operators may raise capacity after config changes, but an active
                    # grant or waiter must never see its limit change under it. Adopt
                    # the new capacity only when no queued, granted or quarantined
                    # ticket currently references this resource key.
                    active = db.execute(
                        "SELECT 1 FROM ticket_resources JOIN tickets USING(ticket_id) "
                        "WHERE resource_key = ? AND tickets.state IN ('queued', 'granted', 'quarantined')",
                        (key,),
                    ).fetchone()
                    if active is not None:
                        raise BackendError("scheduler_capacity_mismatch")
                    db.execute("UPDATE resources SET capacity = ? WHERE resource_key = ?", (capacity, key))
                    continue
                db.execute("INSERT OR IGNORE INTO resources VALUES (?, ?)", (key, capacity))
            db.execute(
                "INSERT INTO tickets(ticket_id, generation, owner_id, state, workspace, write_access, deadline_ns, paths) "
                "VALUES (?, ?, ?, 'queued', ?, ?, ?, ?)",
                (
                    ticket_id,
                    generation,
                    self.owner_id,
                    str(canonical) if canonical else None,
                    int(write),
                    int(deadline * 1e9),
                    json.dumps(sorted(set(scoped))) if scoped else None,
                ),
            )
            db.executemany("INSERT INTO ticket_resources VALUES (?, ?)", [(ticket_id, key) for key in values])
            self._dispatch(db)
            addresses = self._addresses(db)
        self._notify(addresses)
        try:
            while True:
                self._assert_open()
                self._event.clear()
                with self._transaction() as db:
                    self._dispatch(db)
                    row = db.execute("SELECT state FROM tickets WHERE ticket_id = ?", (ticket_id,)).fetchone()
                    owners = db.execute("SELECT * FROM owners WHERE state = 'active'").fetchall()
                    if row is not None and row["state"] == "queued":
                        tickets = self._tickets(db)
                        current_ticket = next(ticket for ticket in tickets if ticket.ticket_id == ticket_id)
                        quarantined = [ticket for ticket in tickets if ticket.state == "quarantined"]
                        quarantined_use = Counter(key for ticket in quarantined for key in ticket.resources)
                        # A partial quarantine leaves usable capacity. Preserve the
                        # queue while active grants or older waiters temporarily
                        # consume it; fail only when quarantine itself blocks us.
                        if any(quarantined_use[key] >= values[key] for key in current_ticket.resources) or any(
                            _workspace_conflict(current_ticket, other) for other in quarantined
                        ):
                            raise BackendError("scheduler_quarantined")
                needs_recheck = self._watch_owners(owners)
                if row is None:
                    raise BackendError("queue_timeout")
                if row["state"] == "granted":
                    self._handed_out.add(ticket_id)
                    return Reservation(ticket_id, generation, self.owner_id, time.monotonic() - started, self)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise BackendError("queue_timeout")
                try:
                    wait = min(remaining, _OWNER_RECHECK_SECONDS) if needs_recheck else remaining
                    async with asyncio.timeout(wait):
                        await self._event.wait()
                except TimeoutError:
                    # Reconcile a missed notification without extending the queue deadline.
                    continue
        except BaseException:
            self._discard_unstarted(ticket_id, generation)
            raise

    def _discard_unstarted(self, ticket_id: str, generation: str) -> None:
        with self._transaction() as db:
            db.execute(
                "DELETE FROM tickets WHERE ticket_id = ? AND generation = ? AND owner_id = ?",
                (ticket_id, generation, self.owner_id),
            )
            self._dispatch(db)
            addresses = self._addresses(db)
        self._notify(addresses)

    def _release(self, reservation: Reservation) -> None:
        self._assert_process()
        if reservation.owner_id != self.owner_id:
            raise BackendError("scheduler_reservation_owner_mismatch")
        with self._transaction() as db:
            row = db.execute("SELECT * FROM tickets WHERE ticket_id = ?", (reservation.ticket_id,)).fetchone()
            if row is not None:
                if row["owner_id"] != self.owner_id or row["generation"] != reservation.generation:
                    raise BackendError("scheduler_reservation_owner_mismatch")
                db.execute("DELETE FROM tickets WHERE ticket_id = ?", (reservation.ticket_id,))
            self._dispatch(db)
            addresses = self._addresses(db)
        self._handed_out.discard(reservation.ticket_id)
        self._notify(addresses)

    def _quarantine(self, reservation: Reservation) -> None:
        self._assert_open()
        with self._transaction() as db:
            result = db.execute(
                "UPDATE tickets SET state = 'quarantined' WHERE ticket_id = ? AND generation = ? AND owner_id = ?",
                (reservation.ticket_id, reservation.generation, self.owner_id),
            )
            if result.rowcount != 1:
                raise BackendError("scheduler_reservation_owner_mismatch")
            self._dispatch(db)
            addresses = self._addresses(db)
        self._handed_out.discard(reservation.ticket_id)
        self._notify(addresses)

    def diagnostics(self) -> dict[str, Any]:
        """Sanitized local operator counters; no job result or payload access."""
        self._assert_open()
        with self._transaction() as db:
            self._dispatch(db)
            counts = {row[0]: row[1] for row in db.execute("SELECT state, COUNT(*) FROM tickets GROUP BY state")}
            addresses = self._addresses(db)
        self._notify(addresses)
        return {
            "queued": counts.get("queued", 0),
            "running": counts.get("granted", 0),
            "quarantined": counts.get("quarantined", 0),
        }

    def quarantine_ids(self) -> tuple[str, ...]:
        """List quarantine identifiers for the local operator."""
        self._assert_open()
        with self._transaction() as db:
            self._dispatch(db)
            return tuple(row[0] for row in db.execute("SELECT ticket_id FROM tickets WHERE state = 'quarantined'"))

    def clear_quarantine(self, ticket_id: str, *, cleanup_confirmed: bool = False) -> None:
        """Allow the local operator to clear one quarantined grant after teardown."""
        self._assert_open()
        if cleanup_confirmed is not True:
            raise BackendError("scheduler_cleanup_required")
        with self._transaction() as db:
            result = db.execute("DELETE FROM tickets WHERE ticket_id = ? AND state = 'quarantined'", (ticket_id,))
            if result.rowcount != 1:
                raise BackendError("scheduler_quarantine_not_found")
            self._dispatch(db)
            addresses = self._addresses(db)
        self._notify(addresses)

    def close(self) -> None:
        """Cancel unstarted requests and quarantine grants still awaiting cleanup."""
        self._assert_process()
        if self._closed:
            return
        with self._transaction() as db:
            for row in db.execute(
                "SELECT ticket_id FROM tickets WHERE owner_id = ? AND state != 'quarantined'", (self.owner_id,)
            ).fetchall():
                if row["ticket_id"] in self._handed_out:
                    db.execute("UPDATE tickets SET state = 'quarantined' WHERE ticket_id = ?", (row["ticket_id"],))
                else:
                    db.execute("DELETE FROM tickets WHERE ticket_id = ?", (row["ticket_id"],))
            db.execute("UPDATE owners SET state = 'closed' WHERE owner_id = ?", (self.owner_id,))
            self._dispatch(db)
            addresses = self._addresses(db)
        self._closed = True
        self._event.set()
        self._notify(addresses)
        self._dispose()

    def _dispose(self) -> None:
        if self._loop is not None and not self._loop.is_closed():
            if self._socket is not None:
                self._loop.remove_reader(self._socket.fileno())
            for fd in self._pidfds.values():
                self._loop.remove_reader(fd)
        for fd in self._pidfds.values():
            os.close(fd)
        self._pidfds.clear()
        if self._socket is not None:
            self._socket.close()
            self._socket = None
        if self._lock_fd is not None:
            os.close(self._lock_fd)
            self._lock_fd = None
