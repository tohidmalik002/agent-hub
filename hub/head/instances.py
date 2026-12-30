"""Instance manager on AcpAdapter.

Each hub instance owns one AcpAdapter (one agent process) at a time. Turns run one at a
time per instance; messages sent while a turn is running are parked in the db FIFO and
delivered after the turn. Every HubEvent from the adapter reaches ``on_event`` and the
important kinds are appended to the db event log.
"""
from __future__ import annotations

import asyncio
import os
import re
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path

from ..acp import AcpAdapter, HarnessSpec, HubEvent, PermissionPolicy
from ..context import build_layers, render
from ..db import Db, Instance
from ..hubwrite import device_name
from ..messages import MessageError, parse

_LOG_KINDS = frozenset({"message", "tool_call", "done", "error"})
_HUB_BLOCK = re.compile(r"```hub\s*\n.*?\n```", re.DOTALL)


def _hub_home() -> Path:
    home = os.environ.get("HUB_HOME")
    return Path(home).expanduser() if home else Path.home() / ".agent-hub"


def _has_done_message(text: str) -> bool:
    """True if agent output contains a valid ``hub`` envelope of type ``done``."""
    for match in _HUB_BLOCK.finditer(text):
        try:
            message = parse(match.group(0))
        except MessageError:
            continue
        if message.type == "done":
            return True
    return False


@dataclass
class _Live:
    """One live adapter process and the per-turn state its event pump fills in."""

    adapter: AcpAdapter
    pump: asyncio.Task | None = None
    done_ev: asyncio.Event = field(default_factory=asyncio.Event)
    error_ev: asyncio.Event = field(default_factory=asyncio.Event)
    agent_chunks: list[str] = field(default_factory=list)
    turn_error: bool = False


@dataclass
class _Runtime:
    """Per-instance runtime: current process, queue runner and idle timer."""

    live: _Live | None = None
    runner: asyncio.Task | None = None
    idle: asyncio.Task | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class InstanceManager:
    """Start, message, stop and resume ACP instances backed by ``Db`` and ``AcpAdapter``."""

    def __init__(
        self,
        db: Db,
        *,
        harnesses: dict[str, HarnessSpec],
        policy: PermissionPolicy,
        on_event: Callable[[str, HubEvent], Awaitable[None]],
        idle_timeout: float = 900,
        max_queue: int = 20,
        spec_for: Callable[[Instance, HarnessSpec], HarnessSpec] | None = None,
        options_for: Callable[[Instance], dict[str, str]] | None = None,
    ) -> None:
        if max_queue < 1:
            raise ValueError(f"max_queue must be >= 1, got {max_queue}")
        if idle_timeout <= 0:
            raise ValueError(f"idle_timeout must be > 0, got {idle_timeout}")
        self.db = db
        self.harnesses = dict(harnesses)
        self.policy = policy
        self.on_event = on_event
        self.idle_timeout = float(idle_timeout)
        self.max_queue = int(max_queue)
        self.spec_for = spec_for  # per-instance harness tweak (e.g. the persona's permissions)
        self.options_for = options_for  # per-instance session options (model, effort), set on summon and resume
        self._runtimes: dict[str, _Runtime] = {}

    # ---- public interface -------------------------------------------------------------

    async def summon(
        self,
        persona: str,
        group: str,
        workdir: Path,
        task: str,
        *,
        harness: str = "opencode",
        model: str | None = None,
    ) -> Instance:
        """Create an instance, open a new ACP session, and send the brief plus task."""
        if harness not in self.harnesses:
            raise MessageError(f"unknown harness {harness!r}; known: {', '.join(sorted(self.harnesses))}")
        workdir = Path(workdir)
        groups_root = _hub_home() / "groups"
        layers = build_layers(project=workdir, groups_root=groups_root, group=group, persona=persona)
        brief = render(layers)
        prompt = f"{brief}\n\n{task}" if brief else task

        inst = self.db.add_instance(
            persona, group, node=device_name(), harness=harness, workdir=str(workdir), model=model
        )
        rt = _Runtime()
        self._runtimes[inst.id] = rt
        live: _Live | None = None
        try:
            async with rt.lock:
                live = await self._create_live(inst, rt)
                session_id = await live.adapter.summon(model=model)
                inst = self.db.update_instance(inst.id, session_id=session_id)
                await self._configure(inst, live)
        except Exception as exc:
            if live is not None:
                await self._close_live(rt, live)
            self.db.update_instance(inst.id, state="failed")
            self.db.log("error", inst.id, error=f"summon failed: {exc}")
            raise

        self.db.enqueue(inst.id, {"text": prompt})
        self.db.update_instance(inst.id, state="working")
        self._kick(inst.id)
        return self.db.instance(inst.id) or inst

    async def send(self, instance_id: str, text: str) -> None:
        """Queue ``text`` for the instance without blocking; starts a turn if it is idle."""
        inst = self.db.instance(instance_id)
        if inst is None:
            raise MessageError(f"unknown instance: {instance_id}")
        if self.db.queued(instance_id) >= self.max_queue:
            raise MessageError(f"queue full for {instance_id} (max {self.max_queue})")
        rt = self._runtimes.get(instance_id)
        if rt is not None:
            self._cancel_idle(rt)
        self.db.enqueue(instance_id, {"text": text})
        if inst.state != "paused":
            self._kick(instance_id)

    async def stop(self, instance_id: str) -> None:
        """Interrupt the running turn (if any) and put the instance in ``paused``."""
        inst = self.db.instance(instance_id)
        if inst is None:
            raise MessageError(f"unknown instance: {instance_id}")
        rt = self._runtimes.get(instance_id)
        if rt is not None:
            self._cancel_idle(rt)
        self.db.update_instance(instance_id, state="paused")
        live = rt.live if rt is not None else None
        if live is not None:
            await live.adapter.interrupt()

    async def resume(self, instance_id: str) -> None:
        """Unpause the instance; load its session on a fresh process if the old one ended."""
        inst = self.db.instance(instance_id)
        if inst is None:
            raise MessageError(f"unknown instance: {instance_id}")
        rt = self._runtimes.setdefault(instance_id, _Runtime())
        self._cancel_idle(rt)
        if inst.session_id and rt.live is None:
            async with rt.lock:
                current = self.db.instance(instance_id)
                if current is None:
                    raise MessageError(f"unknown instance: {instance_id}")
                if rt.live is None:
                    live = await self._create_live(current, rt)
                    try:
                        await live.adapter.resume(current.session_id or "")
                        await self._configure(current, live)
                    except Exception as exc:
                        await self._close_live(rt, live)
                        self.db.update_instance(instance_id, state="failed")
                        self.db.log("error", instance_id, error=f"resume failed: {exc}")
                        raise
        inst = self.db.instance(instance_id)
        if inst is not None and inst.state == "paused":
            self.db.update_instance(instance_id, state="idle")
        current = self.db.instance(instance_id)
        if current is not None and current.state != "paused" and self.db.queued(instance_id) > 0:
            self._kick(instance_id)
        else:
            if current is not None and current.state in ("idle", "done") and rt.live is not None:
                self._schedule_idle(instance_id, rt)

    async def shutdown(self) -> None:
        """Cancel timers/runners and close every agent process."""
        runtimes = list(self._runtimes.values())
        tasks: list[asyncio.Task] = []
        for rt in runtimes:
            if rt.idle is not None:
                rt.idle.cancel()
                tasks.append(rt.idle)
            if rt.runner is not None:
                rt.runner.cancel()
                tasks.append(rt.runner)
        for task in tasks:
            with suppress(asyncio.CancelledError, Exception):
                await task
        for rt in runtimes:
            live = rt.live
            if live is not None:
                await self._close_live(rt, live)
        self._runtimes.clear()

    # ---- process / event pump ---------------------------------------------------------

    async def _create_live(self, inst: Instance, rt: _Runtime) -> _Live:
        spec = self.harnesses[inst.harness]
        if self.spec_for is not None:
            spec = self.spec_for(inst, spec)
        adapter = AcpAdapter(spec, Path(inst.workdir), policy=self.policy)
        live = _Live(adapter=adapter)
        live.pump = asyncio.create_task(self._pump(inst.id, rt, live))
        rt.live = live
        await asyncio.sleep(0)  # let the pump open adapter.events() before any close()
        return live

    async def _pump(self, instance_id: str, rt: _Runtime, live: _Live) -> None:
        try:
            async for event in live.adapter.events():
                if not event.replay:
                    if event.kind == "error":
                        live.turn_error = True
                        live.error_ev.set()
                    elif event.kind == "message" and event.data.get("role") == "agent":
                        live.agent_chunks.append(event.text)
                    elif event.kind == "done":
                        live.done_ev.set()
                if event.kind in _LOG_KINDS:
                    self.db.log(
                        event.kind, instance_id, session_id=event.session_id,
                        text=event.text, data=event.data, replay=event.replay,
                    )
                try:
                    await self.on_event(instance_id, event)
                except Exception as exc:
                    self.db.log("error", instance_id, error=f"on_event failed: {exc}")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.db.log("error", instance_id, error=f"event stream failed: {exc}")
        finally:
            if rt.live is live:
                rt.live = None

    async def _close_live(self, rt: _Runtime, live: _Live) -> None:
        if rt.live is live:
            rt.live = None
        await live.adapter.close()
        await self._drain_pump(live)

    @staticmethod
    async def _drain_pump(live: _Live) -> None:
        pump = live.pump
        if pump is None:
            return
        try:
            await asyncio.wait_for(pump, 3.0)
        except asyncio.TimeoutError:
            pump.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await pump

    # ---- queue runner / idle timeout --------------------------------------------------

    def _kick(self, instance_id: str) -> None:
        rt = self._runtimes.setdefault(instance_id, _Runtime())
        if rt.runner is not None and not rt.runner.done():
            return
        self._cancel_idle(rt)
        rt.runner = asyncio.create_task(self._run_queue(instance_id, rt))

    def _cancel_idle(self, rt: _Runtime) -> None:
        if rt.idle is not None:
            rt.idle.cancel()
            rt.idle = None

    def _schedule_idle(self, instance_id: str, rt: _Runtime) -> None:
        self._cancel_idle(rt)
        live = rt.live
        if live is None:
            return
        rt.idle = asyncio.create_task(self._idle_close(instance_id, rt, live))

    async def _idle_close(self, instance_id: str, rt: _Runtime, live: _Live) -> None:
        try:
            await asyncio.sleep(self.idle_timeout)
        except asyncio.CancelledError:
            return
        async with rt.lock:
            if rt.live is not live:
                return
            inst = self.db.instance(instance_id)
            if inst is None or inst.state not in ("idle", "done"):
                return
            if self.db.queued(instance_id) > 0:
                return
            if rt.runner is not None and not rt.runner.done():
                return
            await self._close_live(rt, live)

    async def _ensure_live(self, instance_id: str, rt: _Runtime, inst: Instance) -> _Live:
        if rt.live is not None:
            return rt.live
        if not inst.session_id:
            raise MessageError(f"instance {instance_id} has no session to resume")
        live = await self._create_live(inst, rt)
        try:
            await live.adapter.resume(inst.session_id)
            await self._configure(inst, live)
        except Exception:
            await self._close_live(rt, live)
            raise
        return live

    async def _configure(self, inst: Instance, live: _Live) -> None:
        options = self.options_for(inst) if self.options_for is not None else {}
        if options and hasattr(live.adapter, "configure"):
            await live.adapter.configure(options)

    async def _run_queue(self, instance_id: str, rt: _Runtime) -> None:
        while True:
            inst = self.db.instance(instance_id)
            if inst is None or inst.state == "paused":
                break
            nxt = self.db.next_message(instance_id)
            if nxt is None:
                break
            msg_id, message = nxt
            text = str(message.get("text", ""))
            self._cancel_idle(rt)
            self.db.update_instance(instance_id, state="working")
            try:
                async with rt.lock:
                    current = self.db.instance(instance_id)
                    if current is None:
                        break
                    live = await self._ensure_live(instance_id, rt, current)
            except Exception as exc:
                self.db.log("error", instance_id, error=f"resume failed: {exc}")
                self.db.update_instance(instance_id, state="failed")
                break

            # Reset per-turn state after any resume/replay events have been queued.
            live.agent_chunks.clear()
            live.turn_error = False
            live.done_ev = asyncio.Event()
            live.error_ev = asyncio.Event()
            self.db.ack(msg_id)
            current = self.db.instance(instance_id)
            if current is not None and current.state == "paused":
                break
            try:
                await live.adapter.send(text)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                emitted = False
                try:
                    await asyncio.wait_for(live.error_ev.wait(), 0.5)
                    emitted = True
                except asyncio.TimeoutError:
                    pass
                if not emitted:
                    self.db.log("error", instance_id, error=f"send failed: {exc}")
                current = self.db.instance(instance_id)
                if current is not None and current.state != "paused":
                    self.db.update_instance(instance_id, state="failed")
                break
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(live.done_ev.wait(), 2.0)
            current = self.db.instance(instance_id)
            if current is None or current.state == "paused":
                break
            if live.turn_error:
                self.db.update_instance(instance_id, state="failed")
                break
            state = "done" if _has_done_message("".join(live.agent_chunks)) else "idle"
            self.db.update_instance(instance_id, state=state)

        current = self.db.instance(instance_id)
        if (
            current is not None
            and current.state in ("idle", "done")
            and self.db.queued(instance_id) == 0
            and rt.live is not None
        ):
            self._schedule_idle(instance_id, rt)
