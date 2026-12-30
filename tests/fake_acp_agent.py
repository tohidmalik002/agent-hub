"""A tiny stdlib-only ACP agent over stdio for tests. No models, no network.

Stdlib-only on purpose: importing the ``acp`` library in the child process takes several
seconds on a slow machine (pydantic builds its whole schema), which would dominate the
test run. This speaks just enough ACP JSON-RPC 2.0 for the adapter's tests.

Prompt text drives behaviour:
  "slow"        stream "tick N" chunks every 50 ms until cancelled (stop_reason cancelled)
  "perm"        announce a fake tool call, ask permission, reply "allowed:<id>" / "rejected:<id>" / "cancelled"
  "flood N"     emit N message chunks as fast as possible, then end_turn
  anything else a thought, then "[<model>] echo: <text>" in two chunks, a usage update, end_turn

Sessions persist to <cwd>/.fake_acp/<id>.json so a new process can session/load (replay) them.
Env: FAKE_ACP_STUBBORN=1 spawns a sleeping grandchild (pid in <cwd>/grandchild.pid) and keeps
running after stdin closes, to test that the client kills the whole process tree.
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any

MODELS = ["fake/small", "fake/large"]
MODES = ["build", "plan"]


class RpcError(Exception):
    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


class Connection:
    """Newline-delimited JSON-RPC over stdin/stdout (writes are synchronous and atomic)."""

    def __init__(self) -> None:
        self._next_id = 1000
        self._pending: dict[int, asyncio.Future] = {}

    def send(self, message: dict) -> None:
        data = json.dumps(message, separators=(",", ":")).encode("utf-8") + b"\n"
        sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()

    def respond(self, request_id: Any, result: Any) -> None:
        self.send({"jsonrpc": "2.0", "id": request_id, "result": result})

    def respond_error(self, request_id: Any, error: RpcError) -> None:
        body: dict[str, Any] = {"code": error.code, "message": error.message}
        if error.data is not None:
            body["data"] = error.data
        self.send({"jsonrpc": "2.0", "id": request_id, "error": body})

    def notify(self, method: str, params: dict) -> None:
        self.send({"jsonrpc": "2.0", "method": method, "params": params})

    async def call(self, method: str, params: dict) -> dict:
        request_id = self._next_id
        self._next_id += 1
        future: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        self.send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
        try:
            return await future
        finally:
            self._pending.pop(request_id, None)

    def resolve(self, message: dict) -> None:
        future = self._pending.pop(message.get("id"), None)
        if future is None or future.done():
            return
        if "error" in message:
            err = message["error"]
            future.set_exception(RpcError(err.get("code", -32603), err.get("message", ""), err.get("data")))
        else:
            future.set_result(message.get("result") or {})


class FakeAgent:
    def __init__(self, conn: Connection) -> None:
        self.conn = conn
        self.sessions: dict[str, dict] = {}
        self.cancelled: dict[str, asyncio.Event] = {}

    # ---- storage ----
    def _path(self, cwd: str, sid: str) -> Path:
        return Path(cwd) / ".fake_acp" / f"{sid}.json"

    def _save(self, sid: str) -> None:
        s = self.sessions[sid]
        p = self._path(s["cwd"], sid)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(s), encoding="utf-8")

    def _config(self, sid: str) -> list:
        s = self.sessions[sid]
        return [{
            "id": "model", "name": "Model", "category": "model", "type": "select",
            "currentValue": s["model"],
            "options": [{"value": m, "name": m} for m in MODELS],
        }]

    def _modes(self, sid: str) -> dict:
        return {"currentModeId": self.sessions[sid]["mode"],
                "availableModes": [{"id": m, "name": m} for m in MODES]}

    # ---- ACP methods ----
    async def initialize(self, params: dict) -> dict:
        sys.stderr.write("fake-acp noise " * 20000 + "\n")  # ~300 KB: deadlocks an undrained pipe
        sys.stderr.flush()
        return {"protocolVersion": params.get("protocolVersion", 1),
                "agentCapabilities": {"loadSession": True},
                "agentInfo": {"name": "fake-acp", "version": "1.0"}}

    async def new_session(self, cwd: str, **kw: Any) -> dict:
        sid = "fake-" + uuid.uuid4().hex[:12]
        self.sessions[sid] = {"cwd": cwd, "model": MODELS[0], "mode": MODES[0], "history": []}
        self.cancelled[sid] = asyncio.Event()
        self._save(sid)
        return {"sessionId": sid, "configOptions": self._config(sid), "modes": self._modes(sid)}

    async def load_session(self, cwd: str, session_id: str, **kw: Any) -> dict:
        p = self._path(cwd, session_id)
        if not p.exists():
            raise RpcError(-32002, "Resource not found", {"uri": session_id})
        self.sessions[session_id] = json.loads(p.read_text(encoding="utf-8"))
        self.cancelled[session_id] = asyncio.Event()
        for role, text in self.sessions[session_id]["history"]:
            update = "user_message_chunk" if role == "user" else "agent_message_chunk"
            await self._update(session_id, update, {"type": "text", "text": text})
        return {"configOptions": self._config(session_id), "modes": self._modes(session_id)}

    async def set_config_option(self, config_id: str, session_id: str, value: Any, **kw: Any) -> dict:
        if config_id != "model" or value not in MODELS:
            raise RpcError(-32602, "Invalid params", {"config_id": config_id, "value": value})
        self.sessions[session_id]["model"] = value
        self._save(session_id)
        return {"configOptions": self._config(session_id)}

    async def set_mode(self, session_id: str, mode_id: str, **kw: Any) -> dict:
        if mode_id not in MODES:
            raise RpcError(-32602, "Invalid params", {"mode_id": mode_id})
        self.sessions[session_id]["mode"] = mode_id
        return {}

    async def _update(self, sid: str, session_update: str, content: dict | None = None, **fields: Any) -> None:
        update: dict[str, Any] = {"sessionUpdate": session_update, **fields}
        if content is not None:
            update["content"] = content
        self.conn.notify("session/update", {"sessionId": sid, "update": update})

    async def _say(self, sid: str, text: str) -> None:
        await self._update(sid, "agent_message_chunk", {"type": "text", "text": text})

    async def prompt(self, prompt: list, session_id: str, **kw: Any) -> dict:
        sid = session_id
        s = self.sessions[sid]
        cancel = self.cancelled[sid]
        cancel.clear()
        text = "".join(b.get("text", "") for b in prompt)
        s["history"].append(["user", text])
        reply: list[str] = []
        stop = "end_turn"
        if text == "slow":
            for i in range(400):
                if cancel.is_set():
                    stop = "cancelled"
                    break
                reply.append(f"tick {i} ")
                await self._say(sid, reply[-1])
                await asyncio.sleep(0.05)
        elif text == "perm":
            await self._update(sid, "tool_call", toolCallId="t1", title="write fake.txt",
                               kind="edit", status="pending")
            resp = await self.conn.call("session/request_permission", {
                "sessionId": sid,
                "toolCall": {"toolCallId": "t1", "title": "write fake.txt", "kind": "edit"},
                "options": [{"optionId": "yes", "name": "Allow", "kind": "allow_once"},
                            {"optionId": "no", "name": "Reject", "kind": "reject_once"}],
            })
            out = resp.get("outcome") or {}
            if out.get("outcome") == "cancelled":
                reply.append("cancelled")
                stop = "cancelled"
            else:
                option_id = out.get("optionId", "")
                reply.append(("allowed:" if option_id == "yes" else "rejected:") + option_id)
            await self._update(sid, "tool_call_update", toolCallId="t1",
                               status="completed" if reply[0].startswith("allowed") else "failed")
            await self._say(sid, reply[0])
        elif text.startswith("flood "):
            for i in range(int(text.split()[1])):
                await self._say(sid, f"{i} ")
            reply.append("flood")
        else:
            await self._update(sid, "agent_thought_chunk", {"type": "text", "text": "thinking"})
            reply = [f"[{s['model']}|{s['mode']}] ", f"echo: {text}"]
            for part in reply:
                await self._say(sid, part)
            await self._update(sid, "usage_update", used=10, size=1000)
        s["history"].append(["agent", "".join(reply)])
        self._save(sid)
        return {"stopReason": stop}

    async def handle_request(self, msg: dict) -> None:
        request_id = msg.get("id")
        method = msg.get("method")
        p = msg.get("params") or {}
        try:
            if method == "initialize":
                result = await self.initialize(p)
            elif method == "session/new":
                result = await self.new_session(cwd=p["cwd"], mcp_servers=p.get("mcpServers"))
            elif method == "session/load":
                result = await self.load_session(cwd=p["cwd"], session_id=p["sessionId"],
                                                 mcp_servers=p.get("mcpServers"))
            elif method == "session/set_config_option":
                result = await self.set_config_option(config_id=p["configId"], session_id=p["sessionId"],
                                                      value=p.get("value"))
            elif method == "session/set_mode":
                result = await self.set_mode(session_id=p["sessionId"], mode_id=p["modeId"])
            elif method == "session/prompt":
                result = await self.prompt(prompt=p["prompt"], session_id=p["sessionId"])
            else:
                raise RpcError(-32601, "Method not found", {"method": method})
        except RpcError as exc:
            self.conn.respond_error(request_id, exc)
        except Exception as exc:  # keep the agent alive; report the failure to the client
            self.conn.respond_error(request_id, RpcError(-32603, f"Internal error: {exc}"))
        else:
            self.conn.respond(request_id, result)

    def handle_notification(self, msg: dict) -> None:
        if msg.get("method") == "session/cancel":
            sid = (msg.get("params") or {}).get("sessionId")
            if sid in self.cancelled:
                self.cancelled[sid].set()


def _stubborn() -> None:
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    Path("grandchild.pid").write_text(str(child.pid), encoding="utf-8")


def _read_stdin(loop: asyncio.AbstractEventLoop, queue: asyncio.Queue) -> None:
    try:
        while True:
            line = sys.stdin.buffer.readline()
            if not line:
                break
            if line.strip():
                loop.call_soon_threadsafe(queue.put_nowait, line)
    finally:
        loop.call_soon_threadsafe(queue.put_nowait, None)


async def serve() -> None:
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue = asyncio.Queue()
    threading.Thread(target=_read_stdin, args=(loop, queue), daemon=True).start()
    conn = Connection()
    agent = FakeAgent(conn)
    tasks: set[asyncio.Task] = set()
    while True:
        line = await queue.get()
        if line is None:
            break
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        method = msg.get("method")
        if method is None:
            conn.resolve(msg)
        elif "id" in msg:
            task = asyncio.create_task(agent.handle_request(msg))
            tasks.add(task)
            task.add_done_callback(tasks.discard)
        else:
            agent.handle_notification(msg)
    for task in list(tasks):
        task.cancel()


def main() -> None:
    stubborn = os.environ.get("FAKE_ACP_STUBBORN") == "1"
    if stubborn:
        _stubborn()
    asyncio.run(serve())
    if stubborn:
        time.sleep(60)  # ignore stdin EOF: the client must kill us


if __name__ == "__main__":
    main()
