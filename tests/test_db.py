"""Tests for hub.db: SQLite event log, instance registry and queue."""
from __future__ import annotations

import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import pytest

from hub.db import Db, Event, Instance


@pytest.fixture(autouse=True)
def hub_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HUB_HOME", str(tmp_path))
    return tmp_path


def test_default_path_uses_hub_home(hub_home: Path) -> None:
    db = Db()
    try:
        assert db.path == hub_home / "hub.db"
        assert db.path.exists()
    finally:
        db.close()


def test_schema_wal_and_user_version(hub_home: Path) -> None:
    db = Db(hub_home / "sub" / "hub.db")
    try:
        conn = sqlite3.connect(str(db.path))
        try:
            assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
            assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
            tables = {
                row[0]
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            assert {"events", "instances", "queue"} <= tables
        finally:
            conn.close()
    finally:
        db.close()


def test_schema_refuses_newer_version(hub_home: Path) -> None:
    path = hub_home / "hub.db"
    conn = sqlite3.connect(str(path))
    conn.execute("PRAGMA user_version = 2")
    conn.commit()
    conn.close()
    with pytest.raises(RuntimeError, match="newer"):
        Db(path)


def test_reopen_preserves_data(hub_home: Path) -> None:
    path = hub_home / "hub.db"
    db = Db(path)
    db.log("test", x=1)
    inst = db.add_instance("coder", "proj", node="n1", harness="opencode", workdir="/w")
    db.enqueue(inst.id, {"text": "hi"})
    db.close()

    db2 = Db(path)
    try:
        assert [e.kind for e in db2.events()] == ["test"]
        assert db2.instance(inst.id) is not None
        assert db2.queued(inst.id) == 1
    finally:
        db2.close()


def test_log_and_events_order_and_filters() -> None:
    db = Db()
    try:
        id1 = db.log("message", instance="a-1", text="one")
        id2 = db.log("tool_call", instance="a-1", tool="bash")
        id3 = db.log("message", instance="b-2", text="three", nested={"k": [1, 2]})
        assert id1 < id2 < id3

        events = db.events()
        assert [e.id for e in events] == [id1, id2, id3]
        assert all(isinstance(e, Event) for e in events)
        assert events[0].kind == "message"
        assert events[0].instance == "a-1"
        assert events[0].data == {"text": "one"}
        assert events[2].data == {"text": "three", "nested": {"k": [1, 2]}}
        assert events[0].at.tzinfo is not None
        assert events[0].at.utcoffset().total_seconds() == 0
        assert abs((datetime.now(timezone.utc) - events[0].at).total_seconds()) < 5

        assert [e.id for e in db.events(since_id=id1)] == [id2, id3]
        assert [e.id for e in db.events(instance="a-1")] == [id1, id2]
        assert [e.id for e in db.events(kind="message")] == [id1, id3]
        assert [e.id for e in db.events(instance="a-1", kind="message")] == [id1]
        assert [e.id for e in db.events(limit=2)] == [id1, id2]
        assert db.events(limit=0) == []
        assert db.events(since_id=id3) == []
        with pytest.raises(ValueError):
            db.events(limit=-1)
    finally:
        db.close()


def test_log_without_kwargs_and_no_instance() -> None:
    db = Db()
    try:
        eid = db.log("hop")
        event = db.events()[0]
        assert event.id == eid
        assert event.instance is None
        assert event.data == {}
    finally:
        db.close()


def test_add_instance_defaults_and_id(hub_home: Path) -> None:
    db = Db()
    try:
        inst = db.add_instance("Coder", "proj/a", node="node1", harness="opencode", workdir="/tmp/p")
        assert isinstance(inst, Instance)
        prefix, _, suffix = inst.id.partition("-")
        assert prefix == "coder"
        assert len(suffix) == 6
        assert inst.id == inst.id.lower()
        assert inst.persona == "Coder"
        assert inst.group == "proj/a"
        assert inst.node == "node1"
        assert inst.harness == "opencode"
        assert inst.model is None
        assert inst.session_id is None
        assert inst.thread_id is None
        assert inst.workdir == "/tmp/p"
        assert inst.state == "idle"
        assert inst.created == inst.updated
        assert inst.created.tzinfo == timezone.utc

        other = db.add_instance("coder", "proj/a", node="node1", harness="opencode", workdir="/x")
        assert other.id != inst.id

        fetched = db.instance(inst.id)
        assert fetched == inst
        assert db.instance("missing-000000") is None
    finally:
        db.close()


def test_update_instance_bumps_updated_and_validates() -> None:
    db = Db()
    try:
        inst = db.add_instance("coder", "g", node="n", harness="opencode", workdir="/w")
        time.sleep(0.002)
        updated = db.update_instance(
            inst.id, state="working", session_id="ses-1", thread_id="th-1", model="m1",
        )
        assert updated.state == "working"
        assert updated.session_id == "ses-1"
        assert updated.thread_id == "th-1"
        assert updated.model == "m1"
        assert updated.updated > inst.updated
        assert updated.created == inst.created
        assert db.instance(inst.id) == updated

        for state in ("idle", "working", "done", "needs_you", "failed", "paused"):
            assert db.update_instance(inst.id, state=state).state == state

        with pytest.raises(ValueError):
            db.update_instance(inst.id, state="bogus")
        with pytest.raises(ValueError):
            db.update_instance(inst.id, unknown=1)
        with pytest.raises(ValueError):
            db.update_instance(inst.id, created=inst.created)
        with pytest.raises(ValueError):
            db.update_instance(inst.id, updated=inst.updated)
        with pytest.raises(KeyError):
            db.update_instance("nope-000000", state="idle")
    finally:
        db.close()


def test_instances_filters_and_by_thread() -> None:
    db = Db()
    try:
        a = db.add_instance("coder", "g1", node="n", harness="opencode", workdir="/a")
        b = db.add_instance("pm", "g1", node="n", harness="claude", workdir="/b")
        c = db.add_instance("coder", "g2", node="n", harness="opencode", workdir="/c")
        db.update_instance(a.id, state="working", thread_id="t-a")
        db.update_instance(c.id, state="done", thread_id="t-c")

        assert [i.id for i in db.instances()] == [a.id, b.id, c.id]
        assert [i.id for i in db.instances(group="g1")] == [a.id, b.id]
        assert [i.id for i in db.instances(state="done")] == [c.id]
        assert [i.id for i in db.instances(group="g1", state="working")] == [a.id]
        assert db.instances(group="nope") == []

        assert db.by_thread("t-c").id == c.id
        assert db.by_thread("missing") is None
    finally:
        db.close()


def test_enqueue_fifo_and_ack() -> None:
    db = Db()
    try:
        assert db.next_message("a-1") is None
        assert db.queued("a-1") == 0

        m1 = db.enqueue("a-1", {"text": "first", "n": 1})
        m2 = db.enqueue("a-1", {"text": "second"})
        m3 = db.enqueue("b-2", {"text": "other"})
        assert m1 < m2 and m2 < m3
        assert db.queued("a-1") == 2
        assert db.queued("b-2") == 1

        assert db.next_message("a-1") == (m1, {"text": "first", "n": 1})
        # Not delivered until acked: same message comes back.
        assert db.next_message("a-1") == (m1, {"text": "first", "n": 1})

        db.ack(m1)
        db.ack(m1)  # idempotent
        assert db.queued("a-1") == 1
        assert db.next_message("a-1") == (m2, {"text": "second"})
        db.ack(m2)
        assert db.next_message("a-1") is None
        assert db.queued("a-1") == 0
        assert db.next_message("b-2") == (m3, {"text": "other"})
        with pytest.raises(KeyError):
            db.ack(999_999)
    finally:
        db.close()


def test_thread_safety() -> None:
    db = Db()
    try:
        def worker(n: int) -> int:
            eid = db.log("note", worker=n)
            db.enqueue("shared-1", {"n": n})
            return eid

        with ThreadPoolExecutor(max_workers=4) as pool:
            ids = list(pool.map(worker, range(40)))
        assert len(set(ids)) == 40
        assert [e.id for e in db.events(limit=100)] == sorted(ids)
        assert db.queued("shared-1") == 40
        seen = []
        while (item := db.next_message("shared-1")) is not None:
            msg_id, msg = item
            seen.append(msg["n"])
            db.ack(msg_id)
        assert sorted(seen) == list(range(40))
        assert seen == sorted(seen) or len(seen) == 40
    finally:
        db.close()
