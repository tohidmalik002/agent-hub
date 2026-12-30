"""AcpAdapter: drive any ACP-speaking harness (opencode acp, claude-agent-acp, codex-acp)
over stdio with the ``agent-client-protocol`` library.

One adapter = one agent process = at most one session. The adapter never blocks the
agent: updates go into a bounded EventQueue, stderr goes straight to a log file
(HUB_HOME/logs/<harness>.log), and permission requests are answered by a PermissionPolicy.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import shutil
import signal
import subprocess
import sys
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Any, Protocol

import yaml
from acp import PROTOCOL_VERSION, RequestError, default_environment
from acp.client.connection import ClientSideConnection
from acp.schema import (
    AllowedOutcome,
    ClientCapabilities,
    DeniedOutcome,
    FileSystemCapabilities,
    Implementation,
    RequestPermissionResponse,
    TextContentBlock,
)

from .events import EventQueue, HubEvent, from_update

logger = logging.getLogger(__name__)

CONFIG_DIR = Path(__file__).resolve().parent.parent.parent / "config"
LINE_LIMIT = 50 * 1024 * 1024  # one JSON-RPC line; tool output and replays can be large


class AdapterError(RuntimeError):
    """Misuse of the adapter or a failure talking to the agent process."""


@dataclass
class HarnessSpec:
    """How to start one ACP harness: argv, extra env, and the config option that picks the model."""

    name: str
    command: list[str]
    env: dict[str, str] = field(default_factory=dict)
    model_option: str = "model"
    session_meta: dict[str, Any] = field(default_factory=dict)  # sent as `_meta` on session/new and session/load


def load_harnesses(path: Path | None = None) -> dict[str, HarnessSpec]:
    """Read ``config/harnesses.yml`` (or ``path``) into ``{name: HarnessSpec}``."""
    path = path or CONFIG_DIR / "harnesses.yml"
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    specs: dict[str, HarnessSpec] = {}
    for name, entry in (data.get("harnesses") or {}).items():
        command = entry.get("command")
        if not command or not isinstance(command, list):
            raise ValueError(f"{path}: harness {name!r} needs a non-empty command list")
        specs[name] = HarnessSpec(
            name=name,
            command=[str(c) for c in command],
            env={str(k): str(v) for k, v in (entry.get("env") or {}).items()},
            model_option=str(entry.get("model_option", "model")),
            session_meta=dict(entry.get("session_meta") or {}),
        )
    return specs


class PermissionPolicy(Protocol):
    """Decides an agent's permission request: return the chosen option_id, or None to reject."""

    async def decide(self, session_id: str, tool: dict, options: list[dict]) -> str | None: ...


def _hub_home() -> Path:
    return Path(os.environ["HUB_HOME"]) if os.environ.get("HUB_HOME") else Path.home() / ".agent-hub"


def _dump(obj: Any) -> dict:
    return obj.model_dump(mode="json", by_alias=True, exclude_none=True)


class _HubClient:
    """ACP client side handed to the library: routes agent calls back into the adapter."""

    def __init__(self, adapter: "AcpAdapter") -> None:
        self._adapter = adapter

    async def session_update(self, session_id: str, update: Any, **kwargs: Any) -> None:
        self._adapter._on_update(session_id, update)

    async def request_permission(self, session_id: str, tool_call: Any, options: list, **kwargs: Any):
        return await self._adapter._on_permission(session_id, tool_call, options)

    # We advertise no fs/terminal capabilities, so a well-behaved agent never calls these.
    async def read_text_file(self, *args: Any, **kwargs: Any) -> Any:
        raise RequestError.method_not_found("fs/read_text_file")

    async def write_text_file(self, *args: Any, **kwargs: Any) -> Any:
        raise RequestError.method_not_found("fs/write_text_file")

    async def create_terminal(self, *args: Any, **kwargs: Any) -> Any:
        raise RequestError.method_not_found("terminal/create")

    async def auth_status_update(self, *args: Any, **kwargs: Any) -> None:
        return None

    async def ext_method(self, method: str, params: dict) -> dict:
        raise RequestError.method_not_found(method)

    async def ext_notification(self, method: str, params: dict) -> None:
        return None

    def on_connect(self, conn: Any) -> None:
        return None


class AcpAdapter:
    """One ACP agent process driving one session. Use ``async with`` or call ``close()``.

    Tunables (instance attributes): ``request_timeout`` for control requests (initialize,
    session/new, session/load, config), ``close_timeout`` before the process tree is killed,
    ``queue_size`` for the event queue (see ``hub.acp.events.EventQueue`` drop policy).
    """

    request_timeout: float = 60.0
    close_timeout: float = 3.0
    queue_size: int = 1000

    def __init__(self, harness: HarnessSpec, workdir: Path, *, policy: PermissionPolicy,
                 env: dict | None = None) -> None:
        self.harness = harness
        self.workdir = Path(workdir)
        self.policy = policy
        self.extra_env = dict(env or {})
        self.session_id: str | None = None
        self.log_path = _hub_home() / "logs" / f"{harness.name}.log"
        self._queue: EventQueue | None = None
        self._proc: asyncio.subprocess.Process | None = None
        self._conn: ClientSideConnection | None = None
        self._stderr: IO[bytes] | None = None
        self._init: Any = None
        self._session: Any = None  # NewSessionResponse / LoadSessionResponse
        self._replaying = False
        self._prompting = False
        self._decisions: set[asyncio.Task] = set()
        self._start_lock: asyncio.Lock | None = None
        self._closed = False

    # ---- lifecycle -------------------------------------------------------------------

    @property
    def pid(self) -> int | None:
        """PID of the agent process (None before start)."""
        return self._proc.pid if self._proc else None

    @property
    def dropped(self) -> int:
        """Number of droppable events discarded because the event queue was full."""
        return self._queue.dropped if self._queue is not None else 0

    async def __aenter__(self) -> "AcpAdapter":
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.close()

    def _build_env(self) -> dict[str, str]:
        env = default_environment()  # the library's allowlist (PATH, USERPROFILE, ...)
        env["PYTHONIOENCODING"] = "utf-8"
        env.update(self.harness.env)
        env.update({str(k): str(v) for k, v in self.extra_env.items()})
        return env

    def _resolve_command(self) -> list[str]:
        cmd = list(self.harness.command)
        exe = shutil.which(cmd[0])  # Windows: finds .exe/.cmd shims via PATHEXT
        if exe is None:
            raise AdapterError(f"harness {self.harness.name!r}: command {cmd[0]!r} not found on PATH")
        return [exe, *cmd[1:]]

    async def _ensure_started(self) -> ClientSideConnection:
        if self._closed:
            raise AdapterError("adapter is closed")
        if self._start_lock is None:
            self._start_lock = asyncio.Lock()
        async with self._start_lock:
            if self._conn is None:
                await self._start()
            if self._init is None:
                await self._initialize()
        assert self._conn is not None
        return self._conn

    async def _start(self) -> None:
        argv = self._resolve_command()
        if not self.workdir.is_dir():
            raise AdapterError(f"workdir does not exist: {self.workdir}")
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self._stderr = open(self.log_path, "ab")  # child writes directly: nothing to drain
        if self._queue is None:
            self._queue = EventQueue(self.queue_size)
        kwargs: dict[str, Any] = {}
        if sys.platform == "win32":
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        else:
            kwargs["start_new_session"] = True  # own process group, so close() can kill the tree
        try:
            self._proc = await asyncio.create_subprocess_exec(
                *argv, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=self._stderr,
                env=self._build_env(), cwd=str(self.workdir), limit=LINE_LIMIT, **kwargs)
        except OSError as exc:
            self._stderr.close()
            self._stderr = None
            raise AdapterError(f"harness {self.harness.name!r}: cannot start {argv[0]}: {exc}") from exc
        assert self._proc.stdin is not None and self._proc.stdout is not None
        self._conn = ClientSideConnection(_HubClient(self), self._proc.stdin, self._proc.stdout,
                                          use_unstable_protocol=True)

    async def _initialize(self) -> None:
        assert self._conn is not None
        self._init = await self._request(self._conn.initialize(
            protocol_version=PROTOCOL_VERSION,
            client_capabilities=ClientCapabilities(
                fs=FileSystemCapabilities(read_text_file=False, write_text_file=False), terminal=False),
            client_info=Implementation(name="agent-hub", version="0.0.1")), "initialize")

    async def _request(self, coro: Any, what: str) -> Any:
        """Await a control request with ``request_timeout``; wrap failures in AdapterError."""
        try:
            return await asyncio.wait_for(coro, self.request_timeout)
        except asyncio.TimeoutError as exc:
            raise AdapterError(f"{self.harness.name}: {what} timed out after {self.request_timeout}s") from exc
        except (RequestError, ConnectionError) as exc:
            raise AdapterError(f"{self.harness.name}: {what} failed: {exc}") from exc

    async def close(self) -> None:
        """End the agent process: close stdin, wait ``close_timeout``, then kill the whole tree.

        Idempotent; also ends ``events()`` iteration once buffered events are consumed.
        """
        if self._closed:
            return
        self._closed = True
        for task in list(self._decisions):
            task.cancel()
        try:
            if self._conn is not None:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(self._conn.close(), self.close_timeout)
            # ClientSideConnection.close() only stops its own tasks; close the agent's stdin
            # pipe so the agent sees EOF and can exit cleanly before we wait or kill the tree.
            if self._proc is not None and self._proc.stdin is not None:
                with contextlib.suppress(Exception):
                    self._proc.stdin.close()
            if self._proc is not None and self._proc.returncode is None:
                try:
                    await asyncio.wait_for(self._proc.wait(), self.close_timeout)
                except asyncio.TimeoutError:
                    await self._kill_tree()
        finally:
            if self._proc is not None and self._proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    self._proc.kill()
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(self._proc.wait(), self.close_timeout)
            if self._stderr is not None:
                self._stderr.close()
                self._stderr = None
            if self._queue is not None:
                self._queue.close()

    async def _kill_tree(self) -> None:
        """Kill the agent and its children (.cmd shims and node wrappers spawn grandchildren)."""
        assert self._proc is not None
        pid = self._proc.pid
        if sys.platform == "win32":
            # Let taskkill finish before killing the parent ourselves: /T finds children by
            # parent PID, so killing the parent first would orphan its grandchildren.
            with contextlib.suppress(OSError):
                killer = await asyncio.create_subprocess_exec(
                    "taskkill", "/F", "/T", "/PID", str(pid),
                    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                    creationflags=subprocess.CREATE_NO_WINDOW)
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(killer.wait(), max(self.close_timeout, 10.0))
        else:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(pid, signal.SIGKILL)
        if self._proc.returncode is None:
            with contextlib.suppress(OSError):
                self._proc.kill()
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self._proc.wait(), self.close_timeout)

    # ---- engine adapter interface --------------------------------------------------------

    async def health(self) -> dict:
        """Start the agent if needed and return what initialize reported."""
        await self._ensure_started()
        init = self._init
        info = init.agent_info
        return {
            "protocol": init.protocol_version,
            "agent": _dump(info) if info else {},
            "capabilities": _dump(init.agent_capabilities) if init.agent_capabilities else {},
            "auth": [_dump(m) for m in (init.auth_methods or [])],
        }

    async def summon(self, prompt: str | None = None, *, model: str | None = None,
                     mode: str | None = None) -> str:
        """Start a new session in ``workdir`` (optionally pick model/mode), run ``prompt`` if
        given (waits for the turn to end), and return the session id."""
        conn = await self._ensure_started()
        self._require_no_session("summon")
        resp = await self._request(conn.new_session(cwd=str(self.workdir), mcp_servers=[], **self.harness.session_meta), "session/new")
        self.session_id = resp.session_id
        self._session = resp
        if model:
            await self._set_model(model)
        if mode:
            await self._set_mode(mode)
        if prompt is not None:
            await self.send(prompt)
        return self.session_id

    async def resume(self, session_id: str) -> None:
        """Reopen an existing session with session/load; its replayed history arrives as
        events with ``replay=True``, everything after with ``replay=False``."""
        conn = await self._ensure_started()
        self._require_no_session("resume")
        caps = self._init.agent_capabilities
        if not (caps and caps.load_session):
            raise AdapterError(f"harness {self.harness.name!r} does not support session/load")
        self._replaying = True
        try:
            resp = await self._request(
                conn.load_session(cwd=str(self.workdir), session_id=session_id, mcp_servers=[],
                                  **self.harness.session_meta), "session/load")
        finally:
            # Replayed notifications are delivered before the load response is processed.
            self._replaying = False
        self.session_id = session_id
        self._session = resp

    async def send(self, text: str) -> str:
        """Send one user prompt and wait for the turn to end; returns the stop reason
        (``end_turn``, ``cancelled``, ``max_tokens``, ...). Emits a ``done`` event."""
        if self._conn is None or self.session_id is None:
            raise AdapterError("no session: call summon() or resume() before send()")
        if self._closed:
            raise AdapterError("adapter is closed")
        if self._prompting:
            raise AdapterError("a prompt is already running in this session; interrupt() it or wait")
        self._prompting = True
        sid = self.session_id
        try:
            resp = await self._conn.prompt(session_id=sid, prompt=[TextContentBlock(type="text", text=text)])
        except (RequestError, ConnectionError) as exc:
            self._emit(HubEvent("error", sid, text=f"prompt failed: {exc}", data={"stage": "prompt"}))
            raise AdapterError(f"{self.harness.name}: prompt failed: {exc}") from exc
        finally:
            self._prompting = False
        stop = str(resp.stop_reason)
        self._emit(HubEvent("done", sid, text=stop, data={"stop_reason": stop, "dropped": self.dropped}))
        return stop

    async def interrupt(self) -> None:
        """Cancel the running turn (session/cancel). The pending ``send`` then returns
        ``cancelled``; open permission requests are answered as cancelled. No-op when idle."""
        if self._conn is None or self.session_id is None or self._closed:
            return
        for task in list(self._decisions):
            task.cancel()
        with contextlib.suppress(ConnectionError):
            await self._conn.cancel(session_id=self.session_id)

    async def events(self) -> AsyncIterator[HubEvent]:
        """Live event stream (single consumer). Ends after ``close()`` once drained."""
        if self._queue is None:
            self._queue = EventQueue(self.queue_size)
        while True:
            event = await self._queue.get()
            if event is None:
                return
            yield event

    # ---- internals -------------------------------------------------------------------

    def _require_no_session(self, what: str) -> None:
        if self.session_id is not None:
            raise AdapterError(
                f"{what}: this adapter already drives session {self.session_id}; "
                "one session per process, create a new AcpAdapter")

    def _config_options(self) -> list:
        return [getattr(o, "root", o) for o in (getattr(self._session, "config_options", None) or [])]

    async def _set_model(self, model: str) -> None:
        opt_id = self.harness.model_option
        ids = [o.id for o in self._config_options()]
        if opt_id not in ids:
            raise AdapterError(f"harness {self.harness.name!r} offers no {opt_id!r} config option (has: {ids})")
        assert self._conn is not None and self.session_id is not None
        await self._request(self._conn.set_config_option(config_id=opt_id, session_id=self.session_id,
                                                         value=model), f"set {opt_id}={model}")

    async def configure(self, options: dict[str, str]) -> None:
        """Set session config options (e.g. {"model": ..., "effort": "medium"}) on the open session.
        `model` maps to the harness's model option and must succeed; other options are best effort
        (an option the agent doesn't offer for this model is skipped with a warning)."""
        assert self._conn is not None and self.session_id is not None
        options = dict(options)
        fallback = options.pop("fallback", None)
        for key, value in options.items():
            if not value:
                continue
            opt_id = self.harness.model_option if key == "model" else key
            try:
                await self._request(self._conn.set_config_option(config_id=opt_id, session_id=self.session_id,
                                                                 value=value), f"set {opt_id}={value}")
            except Exception as exc:
                if key != "model":
                    logger.warning("harness %s: could not set %s=%s: %s", self.harness.name, opt_id, value, exc)
                    continue
                if not fallback:
                    raise AdapterError(f"harness {self.harness.name!r} could not use model {value!r}: {exc}") from exc
                logger.warning("harness %s: model %s unavailable (%s); using fallback %s",
                               self.harness.name, value, exc, fallback)
                await self._request(self._conn.set_config_option(config_id=opt_id, session_id=self.session_id,
                                                                 value=fallback), f"set {opt_id}={fallback}")

    async def _set_mode(self, mode: str) -> None:
        assert self._conn is not None and self.session_id is not None
        if getattr(self._session, "modes", None) is not None:
            await self._request(self._conn.set_session_mode(session_id=self.session_id, mode_id=mode),
                                f"set mode {mode}")
        elif "mode" in [o.id for o in self._config_options()]:
            await self._request(self._conn.set_config_option(config_id="mode", session_id=self.session_id,
                                                             value=mode), f"set mode {mode}")
        else:
            raise AdapterError(f"harness {self.harness.name!r} has no session modes")

    def _emit(self, event: HubEvent) -> None:
        if self._queue is None:
            self._queue = EventQueue(self.queue_size)
        self._queue.put(event)

    def _on_update(self, session_id: str, update: Any) -> None:
        # Synchronous on purpose: the replay flag is read in the same step the library
        # dispatches the notification, before the session/load response resumes resume().
        event = from_update(session_id, update, replay=self._replaying)
        if event is not None:
            self._emit(event)

    async def _on_permission(self, session_id: str, tool_call: Any, options: list) -> RequestPermissionResponse:
        tool = _dump(tool_call)
        opts = [_dump(o) for o in options]
        title = tool.get("title") or ""
        self._emit(HubEvent("permission", session_id, text=title,
                            data={"status": "pending", "tool": tool, "options": opts}))
        decision = asyncio.ensure_future(self.policy.decide(session_id, tool, opts))
        self._decisions.add(decision)
        try:
            await asyncio.wait({decision})
        finally:
            self._decisions.discard(decision)
            if not decision.done():  # we ourselves were cancelled (connection closing)
                decision.cancel()
        if decision.cancelled():  # interrupt() or close(): the turn is being cancelled
            self._emit(HubEvent("permission", session_id, text=title,
                                data={"status": "cancelled", "tool": tool, "option_id": None}))
            return RequestPermissionResponse(outcome=DeniedOutcome(outcome="cancelled"))
        option_id: str | None = None
        exc = decision.exception()
        if exc is None:
            option_id = decision.result()
            valid = {o.option_id for o in options}
            if option_id is not None and option_id not in valid:
                exc = ValueError(f"policy chose unknown option {option_id!r} (valid: {sorted(valid)})")
                option_id = None
        if exc is not None:
            self._emit(HubEvent("error", session_id, text=f"permission policy failed: {exc}",
                                data={"stage": "permission", "tool": tool}))
        if option_id is None:
            return self._reject(session_id, tool, options)
        self._emit(HubEvent("permission", session_id, text=title,
                            data={"status": "allowed", "tool": tool, "option_id": option_id}))
        return RequestPermissionResponse(outcome=AllowedOutcome(outcome="selected", option_id=option_id))

    def _reject(self, session_id: str, tool: dict, options: list) -> RequestPermissionResponse:
        """Reject by picking the agent's reject option (reject_once preferred)."""
        reject = next((o for o in options if o.kind == "reject_once"), None) or \
            next((o for o in options if o.kind == "reject_always"), None)
        self._emit(HubEvent("permission", session_id, text=tool.get("title") or "",
                            data={"status": "rejected", "tool": tool,
                                  "option_id": reject.option_id if reject else None}))
        if reject is None:  # agent offered no reject option: the only "no" left is cancelled
            return RequestPermissionResponse(outcome=DeniedOutcome(outcome="cancelled"))
        return RequestPermissionResponse(outcome=AllowedOutcome(outcome="selected", option_id=reject.option_id))
