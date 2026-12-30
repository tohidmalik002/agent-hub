"""Head routing: code first, no AI.

Precedence for one inbound Discord message:

1. author is not the owner -> reject
2. text starts with "/" -> head (slash commands)
3. thread has an owner instance -> that instance
4. exactly one @persona -> that persona's live instance in the channel's group,
   else ``summon:<persona>``
5. everything else -> operator
"""
from __future__ import annotations

from dataclasses import dataclass, field

from hub.db import Db
from hub.personas import canonical

#: Instance states that can still take work. ``done``/``failed`` are finished and
#: ``paused`` was stopped by the owner.
LIVE_STATES = frozenset({"idle", "working", "needs_you"})


@dataclass
class Inbound:
    """One message arriving from Discord, before any AI sees it."""

    text: str
    author_id: str
    channel: str
    thread_id: str | None = None
    mentions: list[str] = field(default_factory=list)  # persona names @mentioned


@dataclass
class Route:
    """Where a message goes: an instance id, ``operator``, ``head`` or ``reject``."""

    target: str
    reason: str


DEFAULT_PERSONA = "pm"  # Chief: plain messages from the owner go straight to the project's PM

def _clean_mentions(mentions: list[str]) -> list[str]:
    names: list[str] = []
    for raw in mentions:
        name = canonical(raw)
        if name:
            names.append(name)
    return names


def route(msg: Inbound, db: Db, *, owner_id: str) -> Route:
    """Route one inbound message using code rules only, with a one-line reason."""
    if msg.author_id != owner_id:
        return Route("reject", "author is not the owner")
    if msg.text.startswith("/"):
        return Route("head", "slash command")
    if msg.thread_id:
        owner = db.by_thread(msg.thread_id)
        if owner is not None:
            return Route(owner.id, f"thread owner {owner.id}")
    names = _clean_mentions(msg.mentions)
    if len(names) == 1:
        return _to_persona(names[0], msg, db, f"@mention {names[0]}")
    if len(names) > 1:
        return _to_persona(DEFAULT_PERSONA, msg, db, "several @mentions; Chief triages")
    return _to_persona(DEFAULT_PERSONA, msg, db, "plain message; Chief answers")


def _to_persona(persona: str, msg: Inbound, db: Db, why: str) -> Route:
    """The newest live instance of ``persona`` in this channel's group, else summon one."""
    live = [
        inst
        for inst in db.instances(group=msg.channel)
        if inst.persona.lower() == persona and inst.state in LIVE_STATES
    ]
    if live:
        chosen = max(live, key=lambda inst: (inst.updated, inst.created))
        return Route(chosen.id, f"{why}: live instance {chosen.id}")
    return Route(f"summon:{persona}", f"{why}: no live instance in {msg.channel}")
