"""SQLite event log, instance registry and per-instance queue.

One database file per hub: ``HUB_HOME/hub.db`` (WAL mode, schema ``user_version`` = 1).
A single connection guarded by a lock makes ``Db`` safe to share between threads in one process.
All datetimes are timezone-aware UTC.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .hubwrite import new_ulid

SCHEMA_VERSION = 1
STATES = ("idle", "working", "done", "needs_you", "failed", "paused")

_INSTANCE_COLUMNS = (
    "id", "persona", "group", "node", "harness", "model",
    "session_id", "thread_id", "workdir", "state", "created", "updated",
)
_MUTABLE_FIELDS = frozenset({
    "persona", "group", "node", "harness", "model",
    "session_id", "thread_id", "workdir", "state",
})

_SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    kind TEXT NOT NULL,
    instance TEXT,
    data TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_events_instance ON events(instance, id);
CREATE INDEX IF NOT EXISTS idx_events_kind ON events(kind, id);

CREATE TABLE IF NOT EXISTS instances (
    id TEXT PRIMARY KEY,
    persona TEXT NOT NULL,
    "group" TEXT NOT NULL,
    node TEXT NOT NULL,
    harness TEXT NOT NULL,
    model TEXT,
    session_id TEXT,
    thread_id TEXT,
    workdir TEXT NOT NULL,
    state TEXT NOT NULL,
    created TEXT NOT NULL,
    updated TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_instances_group ON instances("group");
CREATE INDEX IF NOT EXISTS idx_instances_thread ON instances(thread_id);

CREATE TABLE IF NOT EXISTS queue (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    instance TEXT NOT NULL,
    message TEXT NOT NULL,
    enqueued_at TEXT NOT NULL,
    acked_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_queue_pending ON queue(instance, id);
"""

#: Task tracker (added after schema v1 shipped; CREATE IF NOT EXISTS keeps old databases working).
_TASKS_SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    "group" TEXT NOT NULL,
    owner TEXT,
    persona TEXT,
    status TEXT NOT NULL,
    branch TEXT,
    summary TEXT,
    nudged INTEGER NOT NULL DEFAULT 0,
    created TEXT NOT NULL,
    updated TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tasks_group ON tasks("group", updated);
"""
#: working = an agent holds it; you = waiting on the owner (question, PR, halt); stuck = the watchdog gave up.
TASK_STATUSES = ("working", "you", "stuck", "done", "failed")
OPEN_TASK_STATUSES = ("working", "you", "stuck")
_TASK_FIELDS = frozenset({"group", "owner", "persona", "status", "branch", "summary", "nudged"})


@dataclass
class Instance:
    """A running or finished agent instance registered in the hub."""

    id: str
    persona: str
    group: str
    node: str
    harness: str
    model: str | None
    session_id: str | None
    thread_id: str | None
    workdir: str
    state: str
    created: datetime
    updated: datetime


@dataclass
class Task:
    """One piece of work moving between agents, keyed by its chain name (the hub block's `task`)."""

    id: str
    group: str
    owner: str | None  # instance id holding it, or "you"
    persona: str | None
    status: str
    branch: str | None
    summary: str | None
    nudged: int
    created: datetime
    updated: datetime


@dataclass
class Event:
    """One row of the append-only event log."""

    id: int
    at: datetime
    kind: str
    instance: str | None
    data: dict[str, Any]


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _dt_to_text(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def _text_to_dt(value: str) -> datetime:
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _default_path() -> Path:
    home = os.environ.get("HUB_HOME")
    base = Path(home).expanduser() if home else Path.home() / ".agent-hub"
    return base / "hub.db"


class Db:
    """Hub state stored in SQLite: events, instances and per-instance message queues."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = Path(path) if path is not None else _default_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False, timeout=10.0)
        self._conn.row_factory = sqlite3.Row
        try:
            self._init_schema()
        except Exception:
            self._conn.close()
            raise

    def _init_schema(self) -> None:
        with self._lock:
            version = self._conn.execute("PRAGMA user_version").fetchone()[0]
            if version > SCHEMA_VERSION:
                raise RuntimeError(
                    f"{self.path} uses schema version {version}, newer than supported "
                    f"version {SCHEMA_VERSION}; update Agent Hub or point HUB_HOME elsewhere"
                )
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            if version == 0:
                self._conn.executescript(_SCHEMA)
                self._conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
                self._conn.commit()
            self._conn.executescript(_TASKS_SCHEMA)
            self._conn.commit()

    def close(self) -> None:
        """Close the underlying database connection."""
        with self._lock:
            self._conn.close()

    # -- event log ---------------------------------------------------------

    def log(self, kind: str, instance: str | None = None, **data: Any) -> int:
        """Append an event to the log and return its id."""
        at = _dt_to_text(_utcnow())
        payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO events (at, kind, instance, data) VALUES (?, ?, ?, ?)",
                (at, kind, instance, payload),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def events(
        self,
        *,
        since_id: int = 0,
        instance: str | None = None,
        kind: str | None = None,
        limit: int = 200,
    ) -> list[Event]:
        """Return events with id > since_id, oldest first, optionally filtered."""
        if limit < 0:
            raise ValueError(f"limit must be >= 0, got {limit}")
        sql = "SELECT id, at, kind, instance, data FROM events WHERE id > ?"
        params: list[Any] = [since_id]
        if instance is not None:
            sql += " AND instance = ?"
            params.append(instance)
        if kind is not None:
            sql += " AND kind = ?"
            params.append(kind)
        sql += " ORDER BY id ASC LIMIT ?"
        params.append(limit)
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [
            Event(
                id=int(row["id"]),
                at=_text_to_dt(row["at"]),
                kind=row["kind"],
                instance=row["instance"],
                data=json.loads(row["data"]),
            )
            for row in rows
        ]

    # -- instance registry -------------------------------------------------

    def add_instance(
        self,
        persona: str,
        group: str,
        *,
        node: str,
        harness: str,
        workdir: str,
        model: str | None = None,
    ) -> Instance:
        """Register a new instance in state ``idle`` and return it."""
        now = _utcnow()
        instance = Instance(
            id=f"{persona}-{new_ulid()[-6:]}".lower(),
            persona=persona,
            group=group,
            node=node,
            harness=harness,
            model=model,
            session_id=None,
            thread_id=None,
            workdir=str(workdir),
            state="idle",
            created=now,
            updated=now,
        )
        with self._lock:
            self._conn.execute(
                'INSERT INTO instances (id, persona, "group", node, harness, model, '
                "session_id, thread_id, workdir, state, created, updated) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    instance.id, instance.persona, instance.group, instance.node,
                    instance.harness, instance.model, instance.session_id, instance.thread_id,
                    instance.workdir, instance.state, _dt_to_text(instance.created),
                    _dt_to_text(instance.updated),
                ),
            )
            self._conn.commit()
        return instance

    def update_instance(self, id: str, **fields: Any) -> Instance:
        """Update mutable fields of an instance and bump ``updated``."""
        bad = set(fields) - _MUTABLE_FIELDS
        if bad:
            raise ValueError(f"cannot update instance field(s): {', '.join(sorted(bad))}")
        if "state" in fields and fields["state"] not in STATES:
            raise ValueError(
                f"invalid state {fields['state']!r}; expected one of {', '.join(STATES)}"
            )
        with self._lock:
            row = self._conn.execute("SELECT * FROM instances WHERE id = ?", (id,)).fetchone()
            if row is None:
                raise KeyError(f"unknown instance: {id}")
            if fields:
                assignments = ", ".join(f'"{name}" = ?' for name in fields)
                params = list(fields.values())
                params.extend([_dt_to_text(_utcnow()), id])
                self._conn.execute(
                    f"UPDATE instances SET {assignments}, updated = ? WHERE id = ?",
                    params,
                )
                self._conn.commit()
                row = self._conn.execute(
                    "SELECT * FROM instances WHERE id = ?", (id,)
                ).fetchone()
        return self._row_to_instance(row)

    def instance(self, id: str) -> Instance | None:
        """Return the instance with this id, or None."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM instances WHERE id = ?", (id,)
            ).fetchone()
        return self._row_to_instance(row) if row is not None else None

    def instances(self, *, group: str | None = None, state: str | None = None) -> list[Instance]:
        """List instances (oldest first), optionally filtered by group and/or state."""
        sql = "SELECT * FROM instances"
        clauses: list[str] = []
        params: list[Any] = []
        if group is not None:
            clauses.append('"group" = ?')
            params.append(group)
        if state is not None:
            clauses.append("state = ?")
            params.append(state)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY created ASC, rowid ASC"  # rowid: insertion order breaks same-instant ties
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [self._row_to_instance(row) for row in rows]

    def by_thread(self, thread_id: str) -> Instance | None:
        """Return the instance that owns a Discord thread, if any."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM instances WHERE thread_id = ? ORDER BY updated DESC LIMIT 1",
                (thread_id,),
            ).fetchone()
        return self._row_to_instance(row) if row is not None else None

    @staticmethod
    def _row_to_instance(row: sqlite3.Row) -> Instance:
        return Instance(
            id=row["id"],
            persona=row["persona"],
            group=row["group"],
            node=row["node"],
            harness=row["harness"],
            model=row["model"],
            session_id=row["session_id"],
            thread_id=row["thread_id"],
            workdir=row["workdir"],
            state=row["state"],
            created=_text_to_dt(row["created"]),
            updated=_text_to_dt(row["updated"]),
        )

    # -- per-instance queue ------------------------------------------------

    # -- task tracker -------------------------------------------------------

    def set_task(self, id: str, group: str, **fields: Any) -> Task:
        """Create the task or update its fields; ``updated`` is bumped either way."""
        bad = set(fields) - _TASK_FIELDS
        if bad:
            raise ValueError(f"cannot set task field(s): {', '.join(sorted(bad))}")
        if "status" in fields and fields["status"] not in TASK_STATUSES:
            raise ValueError(f"invalid task status {fields['status']!r}")
        now = _dt_to_text(_utcnow())
        with self._lock:
            row = self._conn.execute("SELECT * FROM tasks WHERE id = ?", (id,)).fetchone()
            if row is None:
                values = {"group": group, "status": "working", "nudged": 0, **fields}
                cols = ", ".join(f'"{c}"' for c in values)
                self._conn.execute(
                    f'INSERT INTO tasks (id, {cols}, created, updated) VALUES (?, {", ".join("?" * len(values))}, ?, ?)',
                    [id, *values.values(), now, now],
                )
            else:
                sets = "".join(f'"{c}" = ?, ' for c in fields)
                self._conn.execute(f"UPDATE tasks SET {sets}updated = ? WHERE id = ?", [*fields.values(), now, id])
            self._conn.commit()
            row = self._conn.execute("SELECT * FROM tasks WHERE id = ?", (id,)).fetchone()
        return self._row_to_task(row)

    def task(self, id: str) -> Task | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM tasks WHERE id = ?", (id,)).fetchone()
        return self._row_to_task(row) if row is not None else None

    def tasks(self, *, group: str | None = None, open_only: bool = False) -> list[Task]:
        """Tasks, most recently updated first."""
        sql, params = "SELECT * FROM tasks", []
        clauses = []
        if group is not None:
            clauses.append('"group" = ?')
            params.append(group)
        if open_only:
            clauses.append(f"status IN ({', '.join('?' * len(OPEN_TASK_STATUSES))})")
            params.extend(OPEN_TASK_STATUSES)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY updated DESC, rowid DESC"
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [self._row_to_task(r) for r in rows]

    @staticmethod
    def _row_to_task(row: sqlite3.Row) -> Task:
        return Task(id=row["id"], group=row["group"], owner=row["owner"], persona=row["persona"],
                    status=row["status"], branch=row["branch"], summary=row["summary"], nudged=int(row["nudged"]),
                    created=_text_to_dt(row["created"]), updated=_text_to_dt(row["updated"]))

    def enqueue(self, instance: str, message: dict[str, Any]) -> int:
        """Append a message to an instance's FIFO queue and return its id."""
        payload = json.dumps(message, ensure_ascii=False, separators=(",", ":"))
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO queue (instance, message, enqueued_at) VALUES (?, ?, ?)",
                (instance, payload, _dt_to_text(_utcnow())),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def next_message(self, instance: str) -> tuple[int, dict[str, Any]] | None:
        """Return the oldest unacknowledged (id, message) for an instance, or None."""
        with self._lock:
            row = self._conn.execute(
                "SELECT id, message FROM queue "
                "WHERE instance = ? AND acked_at IS NULL ORDER BY id ASC LIMIT 1",
                (instance,),
            ).fetchone()
        if row is None:
            return None
        return int(row["id"]), json.loads(row["message"])

    def ack(self, msg_id: int) -> None:
        """Mark a queued message as delivered."""
        with self._lock:
            cur = self._conn.execute(
                "UPDATE queue SET acked_at = ? WHERE id = ? AND acked_at IS NULL",
                (_dt_to_text(_utcnow()), msg_id),
            )
            self._conn.commit()
            if cur.rowcount == 0:
                exists = self._conn.execute(
                    "SELECT 1 FROM queue WHERE id = ?", (msg_id,)
                ).fetchone()
                if exists is None:
                    raise KeyError(f"unknown message: {msg_id}")

    def queued(self, instance: str) -> int:
        """Count unacknowledged messages for an instance."""
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM queue WHERE instance = ? AND acked_at IS NULL",
                (instance,),
            ).fetchone()
        return int(row["n"])
