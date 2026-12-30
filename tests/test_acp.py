"""Tests for hub.acp (AcpAdapter) against tests/fake_acp_agent.py. Live test: HUB_ACP_LIVE=1."""
from __future__ import annotations

import asyncio
import os
import sys
import time
from pathlib import Path

import pytest
from acp.schema import AgentMessageChunk, AvailableCommandsUpdate, TextContentBlock

from hub.acp import AcpAdapter, AdapterError, EventQueue, HarnessSpec, HubEvent, from_update, load_harnesses

FAKE = Path(__file__).with_name("fake_acp_agent.py")


@pytest.fixture
def home(tmp_path, monkeypatch) -> Path:
    h = tmp_path / "home"
    monkeypatch.setenv("HUB_HOME", str(h))
    return h


@pytest.fixture
def work(tmp_path) -> Path:
    w = tmp_path / "work"
    w.mkdir()
    return w


def fake_spec(**env: str) -> HarnessSpec:
    # -S skips site-packages: the fake agent is stdlib-only, and this keeps startup fast.
    return HarnessSpec(name="fake", command=[sys.executable, "-S", str(FAKE)], env=dict(env))


class Policy:
    """Returns a fixed choice (or raises it if it is an exception) and records calls."""

    def __init__(self, choice=None, wait: bool = False) -> None:
        self.choice = choice
        self.wait = wait
        self.calls: list[tuple[str, dict, list]] = []
        self.called = asyncio.Event()

    async def decide(self, session_id, tool, options):
        self.calls.append((session_id, tool, options))
        self.called.set()
        if self.wait:
            await asyncio.Event().wait()
        if isinstance(self.choice, Exception):
            raise self.choice
        return self.choice


async def drain(adapter: AcpAdapter) -> list[HubEvent]:
    """Close the adapter and return every event it buffered."""
    await adapter.close()
    return [e async for e in adapter.events()]


def texts(events, kind="message", role=None, replay=None) -> str:
    return "".join(e.text for e in events if e.kind == kind
                   and (role is None or e.data.get("role") == role)
                   and (replay is None or e.replay is replay))


def _alive(pid: int) -> bool:
    if sys.platform == "win32":
        import ctypes
        k = ctypes.windll.kernel32
        h = k.OpenProcess(0x1000 | 0x00100000, False, pid)  # QUERY_LIMITED_INFORMATION | SYNCHRONIZE
        if not h:
            return False
        try:
            return k.WaitForSingleObject(h, 0) == 0x102  # WAIT_TIMEOUT: still running
        finally:
            k.CloseHandle(h)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


# ---- config, events, env ----------------------------------------------------------------

def test_load_harnesses_default():
    specs = load_harnesses()
    assert set(specs) >= {"opencode", "claude", "codex"}
    assert specs["opencode"].command == ["opencode", "acp"]
    assert specs["claude"].command == ["claude-agent-acp"]
    assert specs["codex"].model_option == "model"


def test_load_harnesses_rejects_missing_command(tmp_path):
    p = tmp_path / "h.yml"
    p.write_text("harnesses:\n  bad:\n    env: {}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="bad"):
        load_harnesses(p)


def test_event_queue_drop_policy():
    async def go():
        q = EventQueue(maxsize=3)
        for i in range(5):
            q.put(HubEvent("message", "s", text=str(i)))
        assert len(q) == 3 and q.dropped == 2
        for kind in ("permission", "error", "done"):
            assert q.put(HubEvent(kind, "s"))  # critical: never dropped, even past the limit
        q.close()
        assert not q.put(HubEvent("done", "s"))
        got = []
        while (e := await q.get()) is not None:
            got.append(e.text or e.kind)
        assert got == ["0", "1", "2", "permission", "error", "done"]
    asyncio.run(go())


def test_from_update_maps_and_skips():
    ev = from_update("s", AgentMessageChunk(session_update="agent_message_chunk",
                                            content=TextContentBlock(type="text", text="hi")), replay=True)
    assert (ev.kind, ev.text, ev.replay, ev.data["role"]) == ("message", "hi", True, "agent")
    assert ev.data["sessionUpdate"] == "agent_message_chunk"
    assert from_update("s", AvailableCommandsUpdate(session_update="available_commands_update",
                                                    available_commands=[])) is None


def test_env_is_explicit(home, work, monkeypatch):
    monkeypatch.setenv("HUB_TEST_SHOULD_NOT_LEAK", "x")
    a = AcpAdapter(fake_spec(A="harness", B="harness"), work, policy=Policy(), env={"B": "caller"})
    env = a._build_env()
    assert env["PYTHONIOENCODING"] == "utf-8"
    assert env["A"] == "harness" and env["B"] == "caller"
    assert "HUB_TEST_SHOULD_NOT_LEAK" not in env
    assert "PATH" in env or "Path" in env


# ---- end to end with the fake agent ------------------------------------------------------

def test_health_summon_send_model_mode(home, work):
    async def go():
        async with AcpAdapter(fake_spec(), work, policy=Policy()) as a:
            h = await a.health()
            assert h["agent"]["name"] == "fake-acp"
            assert h["capabilities"]["loadSession"] is True
            assert isinstance(h["protocol"], int) and h["auth"] == []
            sid = await a.summon(model="fake/large", mode="plan")
            assert sid.startswith("fake-") and a.session_id == sid
            assert await a.send("hi") == "end_turn"
        return a, [e async for e in a.events()]
    a, events = asyncio.run(go())
    assert texts(events) == "[fake/large|plan] echo: hi"
    kinds = [e.kind for e in events]
    assert "thought" in kinds and "usage" in kinds and kinds[-1] == "done"
    assert events[-1].data["stop_reason"] == "end_turn"
    assert not any(e.replay for e in events)
    # ~300 KB of stderr went to the log file instead of filling (and blocking) a pipe
    assert a.log_path == home / "logs" / "fake.log"
    assert a.log_path.stat().st_size > 200_000


def test_summon_with_prompt_waits_for_turn(home, work):
    async def go():
        a = AcpAdapter(fake_spec(), work, policy=Policy())
        sid = await a.summon("hello")
        return sid, await drain(a)
    sid, events = asyncio.run(go())
    assert texts(events) == "[fake/small|build] echo: hello"
    assert events[-1].kind == "done" and events[-1].session_id == sid


def test_one_session_per_process(home, work):
    async def go():
        async with AcpAdapter(fake_spec(), work, policy=Policy()) as a:
            with pytest.raises(AdapterError, match="summon"):
                await a.send("too early")
            await a.summon()
            with pytest.raises(AdapterError, match="one session per process"):
                await a.summon()
            with pytest.raises(AdapterError, match="one session per process"):
                await a.resume("other")
        with pytest.raises(AdapterError, match="closed"):
            await a.send("after close")
        await a.close()  # idempotent
    asyncio.run(go())


def test_clear_errors(home, work):
    async def go():
        a = AcpAdapter(HarnessSpec("nope", ["definitely-not-a-real-acp-agent"], {}), work, policy=Policy())
        with pytest.raises(AdapterError, match="not found on PATH"):
            await a.health()
        await a.close()
        async with AcpAdapter(fake_spec(), work, policy=Policy()) as b:
            with pytest.raises(AdapterError, match="set model"):
                await b.summon(model="no/such-model")
        async with AcpAdapter(HarnessSpec("fake", fake_spec().command, {}, model_option="engine"), work,
                              policy=Policy()) as c:
            with pytest.raises(AdapterError, match="no 'engine' config option"):
                await c.summon(model="fake/large")
    asyncio.run(go())


@pytest.mark.parametrize("choice, reply, status, error", [
    ("yes", "allowed:yes", "allowed", False),
    (None, "rejected:no", "rejected", False),
    (RuntimeError("policy blew up"), "rejected:no", "rejected", True),
    ("bogus-option", "rejected:no", "rejected", True),
])
def test_permission_paths(home, work, choice, reply, status, error):
    policy = Policy(choice)

    async def go():
        a = AcpAdapter(fake_spec(), work, policy=policy)
        await a.summon()
        assert await a.send("perm") == "end_turn"
        return await drain(a)
    events = asyncio.run(go())
    assert texts(events) == reply
    (sid, tool, options), = policy.calls
    assert tool["title"] == "write fake.txt" and {o["optionId"] for o in options} == {"yes", "no"}
    perms = [e.data["status"] for e in events if e.kind == "permission"]
    assert perms == ["pending", status]
    errors = [e for e in events if e.kind == "error"]
    assert bool(errors) is error
    if error:
        assert errors[0].data["stage"] == "permission"
    tool_events = [e for e in events if e.kind in ("tool_call", "tool_update")]
    assert [e.kind for e in tool_events] == ["tool_call", "tool_update"]


def test_interrupt_mid_prompt(home, work):
    async def go():
        async with AcpAdapter(fake_spec(), work, policy=Policy()) as a:
            await a.summon()
            task = asyncio.create_task(a.send("slow"))
            async for e in a.events():
                if e.kind == "message":
                    break
            t0 = time.monotonic()
            await a.interrupt()
            stop = await asyncio.wait_for(task, 5)
            return stop, time.monotonic() - t0
    stop, took = asyncio.run(go())
    assert stop == "cancelled"
    assert took < 1.0


def test_interrupt_while_waiting_for_permission(home, work):
    policy = Policy(wait=True)

    async def go():
        a = AcpAdapter(fake_spec(), work, policy=policy)
        await a.summon()
        task = asyncio.create_task(a.send("perm"))
        await asyncio.wait_for(policy.called.wait(), 5)
        await a.interrupt()
        stop = await asyncio.wait_for(task, 5)
        return stop, await drain(a)
    stop, events = asyncio.run(go())
    assert stop == "cancelled"
    assert [e.data["status"] for e in events if e.kind == "permission"] == ["pending", "cancelled"]


def test_resume_replays_history(home, work):
    async def go():
        async with AcpAdapter(fake_spec(), work, policy=Policy()) as a:
            sid = await a.summon("one")
        b = AcpAdapter(fake_spec(), work, policy=Policy())
        await b.resume(sid)
        assert b.session_id == sid
        assert await b.send("two") == "end_turn"
        return sid, await drain(b)
    sid, events = asyncio.run(go())
    assert texts(events, role="user", replay=True) == "one"
    assert texts(events, role="agent", replay=True) == "[fake/small|build] echo: one"
    assert texts(events, replay=False) == "[fake/small|build] echo: two"
    first_live = next(i for i, e in enumerate(events) if not e.replay)
    assert all(e.replay for e in events[:first_live])
    assert not any(e.replay for e in events[first_live:])
    assert all(e.session_id == sid for e in events)


def test_resume_unknown_session_is_clear_error(home, work):
    async def go():
        async with AcpAdapter(fake_spec(), work, policy=Policy()) as a:
            with pytest.raises(AdapterError, match="session/load failed"):
                await a.resume("fake-missing")
    asyncio.run(go())


def test_bounded_queue_never_blocks_agent(home, work):
    async def go():
        a = AcpAdapter(fake_spec(), work, policy=Policy())
        a.queue_size = 10
        await a.summon()
        assert await a.send("flood 300") == "end_turn"  # nobody consumes: must still finish
        return a, await drain(a)
    a, events = asyncio.run(go())
    assert a.dropped > 0
    assert events[-1].kind == "done" and events[-1].data["dropped"] == a.dropped
    assert len(events) <= 11


def test_close_kills_stubborn_process_tree(home, work):
    async def go():
        a = AcpAdapter(fake_spec(FAKE_ACP_STUBBORN="1"), work, policy=Policy())
        a.close_timeout = 0.3
        await a.health()
        pid = a.pid
        grandchild = int((work / "grandchild.pid").read_text())
        assert _alive(pid) and _alive(grandchild)
        t0 = time.monotonic()
        await a.close()
        return pid, grandchild, time.monotonic() - t0
    pid, grandchild, took = asyncio.run(go())
    assert took < 4
    deadline = time.monotonic() + 3
    while (_alive(pid) or _alive(grandchild)) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not _alive(pid), "agent process survived close()"
    assert not _alive(grandchild), "grandchild survived close() (orphan)"


def test_close_after_exception_terminates_process(home, work):
    async def go():
        pid = None
        with pytest.raises(ZeroDivisionError):
            async with AcpAdapter(fake_spec(), work, policy=Policy()) as a:
                await a.summon()
                pid = a.pid
                1 / 0
        return pid
    pid = asyncio.run(go())
    assert pid and not _alive(pid)


# ---- live (opt-in) ----------------------------------------------------------------------

@pytest.mark.skipif(os.environ.get("HUB_ACP_LIVE") != "1", reason="live ACP test: set HUB_ACP_LIVE=1")
def test_live_opencode(home, work):
    spec = load_harnesses()["opencode"]

    async def go():
        a = AcpAdapter(spec, work, policy=Policy(None))
        a.request_timeout = 120
        try:
            h = await a.health()
            await a.summon(model="opencode-go/deepseek-v4.1-flash")
            stop = await asyncio.wait_for(a.send("Reply with only the word: ok"), 180)
        finally:
            events = await drain(a)
        return h, stop, events
    h, stop, events = asyncio.run(go())
    assert h["agent"].get("name")
    assert stop == "end_turn"
    assert "ok" in texts(events, role="agent").lower()
