"""Tests for hub.head.instances against tests/fake_acp_agent.py."""
from __future__ import annotations

import asyncio
import os
import sys
import time
from collections import defaultdict
from pathlib import Path

import pytest

from hub.acp import AdapterError, HarnessSpec, HubEvent
from hub.db import Db
from hub.head.instances import InstanceManager
from hub.messages import MessageError

FAKE = Path(__file__).with_name("fake_acp_agent.py")


def fake_spec(**env: str) -> HarnessSpec:
    # -S skips site-packages: the fake agent is stdlib-only and starts fast.
    return HarnessSpec(name="fake", command=[sys.executable, "-S", str(FAKE)], env=dict(env))


class Policy:
    """Permission policy: fixed choice, optional gate to hold a turn open."""

    def __init__(self, choice=None) -> None:
        self.choice = choice
        self.calls: list[tuple[str, dict, list]] = []
        self.called = asyncio.Event()
        self.gate: asyncio.Event | None = None

    async def decide(self, session_id, tool, options):
        self.calls.append((session_id, tool, options))
        self.called.set()
        if self.gate is not None:
            await self.gate.wait()
        if isinstance(self.choice, Exception):
            raise self.choice
        return self.choice


class Recorder:
    """Collects every HubEvent passed to on_event."""

    def __init__(self) -> None:
        self.seen: list[tuple[str, HubEvent]] = []
        self.by_instance: dict[str, list[HubEvent]] = defaultdict(list)

    async def __call__(self, instance_id: str, event: HubEvent) -> None:
        self.seen.append((instance_id, event))
        self.by_instance[instance_id].append(event)

    def agent_text(self, instance_id: str, *, replay: bool | None = None) -> str:
        return "".join(
            e.text for e in self.by_instance[instance_id]
            if e.kind == "message" and e.data.get("role") == "agent"
            and (replay is None or e.replay is replay)
        )


async def until(predicate, what: str, timeout: float = 5.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError(f"timed out waiting for {what}")
        await asyncio.sleep(0.02)


def _alive(pid: int) -> bool:
    if sys.platform == "win32":
        import ctypes
        k = ctypes.windll.kernel32
        h = k.OpenProcess(0x1000 | 0x00100000, False, pid)
        if not h:
            return False
        try:
            return k.WaitForSingleObject(h, 0) == 0x102
        finally:
            k.CloseHandle(h)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    h = tmp_path / "home"
    h.mkdir()
    monkeypatch.setenv("HUB_HOME", str(h))
    return h


@pytest.fixture
def work(tmp_path: Path) -> Path:
    w = tmp_path / "work"
    w.mkdir()
    (w / "AGENTS.md").write_text("# Project\nPROJECT RULE ONE\n", encoding="utf-8")
    return w


def test_summon_creates_instance_session_and_sends_brief_plus_task(home, work):
    groups = home / "groups" / "demo"
    groups.mkdir(parents=True)
    (groups / "brief.md").write_text("GROUP BRIEF ONE\n", encoding="utf-8")
    db = Db(home / "hub.db")
    rec = Recorder()
    mgr = InstanceManager(db, harnesses={"fake": fake_spec()}, policy=Policy("yes"), on_event=rec)

    async def go():
        try:
            inst = await mgr.summon("coder", "demo", work, "say hello", harness="fake")
            assert inst.id.startswith("coder-")
            assert inst.session_id and inst.session_id.startswith("fake-")
            assert inst.workdir == str(work)
            assert db.instance(inst.id).session_id == inst.session_id

            await until(lambda: db.instance(inst.id).state == "idle", "summon turn to finish")
            text = rec.agent_text(inst.id, replay=False)
            assert "say hello" in text
            assert "GROUP BRIEF ONE" in text
            assert "PROJECT RULE ONE" in text

            events = rec.by_instance[inst.id]
            assert {"thought", "message", "usage", "done"} <= {e.kind for e in events}
            assert all(iid == inst.id for iid, _ in rec.seen)
            logged = db.events(instance=inst.id)
            assert any(e.kind == "message" for e in logged)
            assert any(e.kind == "done" for e in logged)
        finally:
            await mgr.shutdown()
            db.close()

    asyncio.run(go())


def test_send_queues_during_turn_delivers_after_and_rejects_when_full(home, work):
    db = Db(home / "hub.db")
    rec = Recorder()
    policy = Policy("yes")
    mgr = InstanceManager(
        db, harnesses={"fake": fake_spec()}, policy=policy, on_event=rec, max_queue=2
    )

    async def go():
        try:
            inst = await mgr.summon("coder", "demo", work, "start", harness="fake")
            await until(lambda: db.instance(inst.id).state == "idle", "initial turn")
            rec.by_instance[inst.id].clear()

            policy.gate = asyncio.Event()  # hold the permission request open
            await mgr.send(inst.id, "perm")
            await asyncio.wait_for(policy.called.wait(), 5)
            assert db.instance(inst.id).state == "working"

            await mgr.send(inst.id, "queued one")
            assert db.queued(inst.id) == 1
            await mgr.send(inst.id, "queued two")
            assert db.queued(inst.id) == 2
            with pytest.raises(MessageError):
                await mgr.send(inst.id, "overflow")

            await asyncio.sleep(0.15)
            assert "queued one" not in rec.agent_text(inst.id)
            assert "queued two" not in rec.agent_text(inst.id)

            policy.gate.set()
            await until(
                lambda: db.instance(inst.id).state == "idle" and db.queued(inst.id) == 0,
                "queued turns to finish",
            )
            text = rec.agent_text(inst.id)
            assert "allowed:yes" in text
            assert text.index("echo: queued one") < text.index("echo: queued two")
            kinds = {e.kind for e in rec.by_instance[inst.id]}
            assert {"permission", "tool_call", "tool_update", "done"} <= kinds
        finally:
            await mgr.shutdown()
            db.close()

    asyncio.run(go())


def test_stop_interrupts_sets_paused_and_resume_delivers_paused_queue(home, work):
    db = Db(home / "hub.db")
    rec = Recorder()
    mgr = InstanceManager(db, harnesses={"fake": fake_spec()}, policy=Policy("yes"), on_event=rec)

    async def go():
        try:
            inst = await mgr.summon("coder", "demo", work, "hello", harness="fake")
            await until(lambda: db.instance(inst.id).state == "idle", "initial turn")
            rec.by_instance[inst.id].clear()

            await mgr.send(inst.id, "slow")
            await until(lambda: "tick" in rec.agent_text(inst.id), "slow turn ticks")
            await until(lambda: db.instance(inst.id).state == "working", "working state")

            t0 = time.monotonic()
            await mgr.stop(inst.id)
            assert db.instance(inst.id).state == "paused"
            await until(
                lambda: any(
                    e.kind == "done" and e.data.get("stop_reason") == "cancelled"
                    for e in rec.by_instance[inst.id]
                ),
                "cancelled done event",
            )
            assert time.monotonic() - t0 < 2.0

            await mgr.send(inst.id, "after pause")
            assert db.queued(inst.id) == 1
            await asyncio.sleep(0.15)
            assert db.instance(inst.id).state == "paused"
            assert "after pause" not in rec.agent_text(inst.id)

            await mgr.resume(inst.id)
            await until(
                lambda: "echo: after pause" in rec.agent_text(inst.id)
                and db.instance(inst.id).state == "idle",
                "resumed queued turn",
            )
            assert db.queued(inst.id) == 0
        finally:
            await mgr.shutdown()
            db.close()

    asyncio.run(go())


def test_idle_timeout_closes_process_keeps_session_and_next_send_resumes(home, work):
    db = Db(home / "hub.db")
    rec = Recorder()
    mgr = InstanceManager(
        db, harnesses={"fake": fake_spec()}, policy=Policy("yes"), on_event=rec, idle_timeout=0.2
    )

    async def go():
        try:
            inst = await mgr.summon("coder", "demo", work, "hello", harness="fake")
            await until(lambda: db.instance(inst.id).state == "idle", "initial turn")
            rt = mgr._runtimes[inst.id]
            live = rt.live
            assert live is not None and live.adapter.pid is not None
            old_pid = live.adapter.pid
            session_id = inst.session_id

            await until(lambda: rt.live is None, "idle timeout to close the process", timeout=4)
            await until(lambda: not _alive(old_pid), "agent process to exit", timeout=3)
            assert db.instance(inst.id).session_id == session_id

            rec.by_instance[inst.id].clear()
            await mgr.send(inst.id, "after idle")
            await until(
                lambda: "echo: after idle" in rec.agent_text(inst.id, replay=False)
                and db.instance(inst.id).state == "idle",
                "resumed reply after idle timeout",
            )
            assert db.instance(inst.id).session_id == session_id
            replayed = rec.agent_text(inst.id, replay=True)
            assert replayed.endswith("hello")
            assert any(e.replay and e.kind == "message" for e in rec.by_instance[inst.id])
            assert rt.live is not None and rt.live.adapter.pid != old_pid
        finally:
            await mgr.shutdown()
            db.close()

    asyncio.run(go())


def test_errors_set_failed_and_are_logged(home, work):
    db = Db(home / "hub.db")
    rec = Recorder()
    policy = Policy(RuntimeError("policy boom"))
    harnesses = {
        "fake": fake_spec(),
        "bad": HarnessSpec(name="bad", command=["definitely-not-a-real-acp-agent"]),
    }
    mgr = InstanceManager(db, harnesses=harnesses, policy=policy, on_event=rec)

    async def go():
        try:
            inst = await mgr.summon("coder", "demo", work, "hello", harness="fake")
            await until(lambda: db.instance(inst.id).state == "idle", "initial turn")
            rec.by_instance[inst.id].clear()

            await mgr.send(inst.id, "perm")
            await until(lambda: db.instance(inst.id).state == "failed", "failed state")
            assert any(e.kind == "error" for e in rec.by_instance[inst.id])
            errors = db.events(instance=inst.id, kind="error")
            assert errors and any("policy boom" in str(e.data) for e in errors)
            await asyncio.sleep(0.15)
            assert db.instance(inst.id).state == "failed"

            with pytest.raises(AdapterError):
                await mgr.summon("coder", "demo", work, "task", harness="bad")
            bad = [i for i in db.instances(state="failed") if i.harness == "bad"]
            assert len(bad) == 1
            bad_errors = db.events(instance=bad[0].id, kind="error")
            assert bad_errors and "not found on PATH" in str(bad_errors[-1].data)
        finally:
            await mgr.shutdown()
            db.close()

    asyncio.run(go())
