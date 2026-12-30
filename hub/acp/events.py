"""Hub events: the one event shape every harness session is translated into, plus the
bounded queue that carries them from the ACP connection to the hub.

The queue never blocks the producer (the agent connection). When it is full, new
*droppable* events (message, thought, tool_call, tool_update, plan, usage, title) are
dropped and counted; *critical* events (permission, done, error) are always kept, even
past the size limit, so a consumer never misses a turn ending or an approval.
"""
from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass, field
from typing import Any

KINDS = frozenset(
    {"message", "thought", "tool_call", "tool_update", "plan", "usage", "title", "permission", "done", "error"}
)
CRITICAL_KINDS = frozenset({"permission", "done", "error"})

# ACP session/update discriminator -> hub event kind. Updates not listed (available
# commands, mode/config changes, compaction, ...) are not turned into hub events.
_UPDATE_KINDS = {
    "agent_message_chunk": "message",
    "user_message_chunk": "message",
    "agent_thought_chunk": "thought",
    "tool_call": "tool_call",
    "tool_call_update": "tool_update",
    "plan": "plan",
    "usage_update": "usage",
    "session_info_update": "title",
}


@dataclass
class HubEvent:
    """One thing that happened in a session. ``replay`` marks history re-sent by session/load."""

    kind: str
    session_id: str
    text: str = ""
    data: dict = field(default_factory=dict)
    replay: bool = False


def _dump(obj: Any) -> dict:
    if hasattr(obj, "model_dump"):
        return obj.model_dump(mode="json", by_alias=True, exclude_none=True)
    return dict(obj) if isinstance(obj, dict) else {"value": obj}


def from_update(session_id: str, update: Any, *, replay: bool = False) -> HubEvent | None:
    """Translate one ACP ``session/update`` payload into a HubEvent (None = not surfaced).

    ``data`` is the update as JSON-ready camelCase dict; message events add ``role``
    (``agent`` or ``user``) so replayed history keeps both sides of the conversation.
    """
    acp_kind = getattr(update, "session_update", None)
    kind = _UPDATE_KINDS.get(acp_kind or "")
    if kind is None:
        return None
    data = _dump(update)
    text = ""
    if kind in ("message", "thought"):
        text = getattr(getattr(update, "content", None), "text", None) or ""
        if kind == "message":
            data["role"] = "user" if acp_kind == "user_message_chunk" else "agent"
    elif kind in ("tool_call", "tool_update", "title"):
        text = getattr(update, "title", None) or ""
    return HubEvent(kind=kind, session_id=session_id, text=text, data=data, replay=replay)


class EventQueue:
    """Bounded, non-blocking, single-consumer event queue with a documented drop policy.

    ``put`` never awaits. When ``maxsize`` events are buffered, droppable events are
    discarded (newest first, i.e. the incoming one) and counted in ``dropped``; critical
    events are always appended. ``close`` ends iteration once the buffer is drained.
    """

    def __init__(self, maxsize: int = 1000) -> None:
        if maxsize < 1:
            raise ValueError("maxsize must be >= 1")
        self.maxsize = maxsize
        self.dropped = 0
        self._items: deque[HubEvent] = deque()
        self._ready = asyncio.Event()
        self._closed = False

    def __len__(self) -> int:
        return len(self._items)

    @property
    def closed(self) -> bool:
        return self._closed

    def put(self, event: HubEvent) -> bool:
        """Buffer ``event``; returns False if it was dropped (queue full or closed)."""
        if self._closed:
            return False
        if len(self._items) >= self.maxsize and event.kind not in CRITICAL_KINDS:
            self.dropped += 1
            return False
        self._items.append(event)
        self._ready.set()
        return True

    def close(self) -> None:
        """Stop accepting events; consumers finish the buffer and then stop."""
        self._closed = True
        self._ready.set()

    async def get(self) -> HubEvent | None:
        """Next event, waiting if needed; None once closed and drained."""
        while not self._items:
            if self._closed:
                return None
            self._ready.clear()
            await self._ready.wait()
        return self._items.popleft()
