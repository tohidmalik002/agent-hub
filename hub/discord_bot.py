"""The only Discord bot for Agent Hub.

Responsibilities:
- read ``HUB_HOME/discord.yml`` (guild, owner, group channels, ``#needs-you``);
- answer the owner's slash commands (``/status``, ``/summon``, ``/ask``, ``/stop``,
  ``/pause``, ``/resume``, ``/brief``) and ignore everybody else;
- implement the ACP permission policy with Approve / Reject buttons on ``#needs-you``
  cards (``ApprovalPolicy.decide(...) -> option_id | None``, timeout → ``None``);
- post instance output through channel webhooks under the persona's name, streaming
  text edits batched every 1.5 s, and stop an instance on a 🛑 reaction to its message.

The instance manager is injected through :class:`InstanceManagerProtocol`; this module
never imports ``hub.head``.  The token comes from ``DISCORD_TOKEN`` only and is never
printed or logged.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Mapping, NoReturn, Protocol

import discord
import yaml
from discord import app_commands, ui

from . import messages as messages_mod
from .db import Db, Instance
from .hubwrite import new_ulid
from hub.personas import canonical, display

logger = logging.getLogger(__name__)

TOKEN_ENV = "DISCORD_TOKEN"
CONFIG_NAME = "discord.yml"
DEFAULT_NEEDS_YOU = "needs-you"
DEFAULT_LAUNCH = "launch"
STOP_EMOJI = "🛑"
FLUSH_INTERVAL = 1.5
DEFAULT_APPROVAL_TIMEOUT = 300.0
WEBHOOK_NAME = "Agent Hub"
LIVE_STATES = frozenset({"idle", "working", "needs_you"})
DEFAULT_PROJECTS_ROOT = Path.home() / "Projects"
PROJECTS_ROOT_ENV = "HUB_PROJECTS_ROOT"
_SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")

_EMBED_TOTAL_LIMIT = 6000
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]+")


class ConfigError(ValueError):
    """The Discord config or token is missing or invalid."""


# --------------------------------------------------------------------- config


def hub_home() -> Path:
    """Return ``HUB_HOME`` (or ``~/.agent-hub``). Tests point it at a temp folder."""
    home = os.environ.get("HUB_HOME")
    return Path(home).expanduser() if home else Path.home() / ".agent-hub"


@dataclass(frozen=True)
class BotConfig:
    """Validated ``discord.yml`` settings (never contains the token)."""

    guild_id: int
    owner_id: int
    needs_you_channel: str = DEFAULT_NEEDS_YOU
    groups: dict[str, str] = field(default_factory=dict)
    launch_channel: str = DEFAULT_LAUNCH  # where projects are launched; every launch is logged there

    def channel_for_group(self, group: str) -> str | None:
        """Return the channel name mapped to ``group``, or None."""
        if group in self.groups:
            return self.groups[group]
        wanted = group.strip().lower()
        for name, channel in self.groups.items():
            if name.lower() == wanted:
                return channel
        return None

    def group_for_channel(self, channel_name: str) -> str | None:
        """Return the group mapped to ``channel_name``, or None."""
        wanted = channel_name.strip().lstrip("#").strip().lower()
        for group, channel in self.groups.items():
            if channel == wanted:
                return group
        return None


def _parse_id(value: Any, field_name: str, path: Path) -> int:
    if isinstance(value, bool):
        raise ConfigError(f"{field_name} in {path} must be a Discord ID (integer)")
    if isinstance(value, int) and value > 0:
        return value
    if isinstance(value, str) and value.strip().isdigit():
        parsed = int(value.strip())
        if parsed > 0:
            return parsed
    raise ConfigError(f"{field_name} in {path} must be a Discord ID (integer)")


def _parse_channel(value: Any, field_name: str, path: Path) -> str:
    if not isinstance(value, str):
        raise ConfigError(f"{field_name} in {path} must be a channel name")
    name = value.strip().lstrip("#").strip().lower()
    if not name or any(ch.isspace() for ch in name) or "#" in name:
        raise ConfigError(f"{field_name} in {path} is not a valid channel name: {value!r}")
    return name


def load_config(path: Path | None = None) -> BotConfig:
    """Load and validate ``HUB_HOME/discord.yml`` (or ``path``)."""
    cfg_path = Path(path) if path is not None else hub_home() / CONFIG_NAME
    if not cfg_path.is_file():
        raise ConfigError(f"Discord config not found: {cfg_path}")
    try:
        raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ConfigError(f"cannot read {cfg_path}: {exc.__class__.__name__}") from exc
    except yaml.YAMLError as exc:
        raise ConfigError(f"{cfg_path} is not valid YAML: {exc.__class__.__name__}") from exc
    if not isinstance(raw, dict):
        raise ConfigError(f"{cfg_path} must be a YAML mapping")
    if "token" in raw:
        raise ConfigError(
            f"the Discord token must come from the {TOKEN_ENV} environment variable, not {CONFIG_NAME}"
        )
    guild_id = _parse_id(raw.get("guild_id"), "guild_id", cfg_path)
    owner_id = _parse_id(raw.get("owner_id"), "owner_id", cfg_path)
    needs_you = _parse_channel(
        raw.get("needs_you_channel", DEFAULT_NEEDS_YOU), "needs_you_channel", cfg_path
    )
    launch = _parse_channel(raw.get("launch_channel", DEFAULT_LAUNCH), "launch_channel", cfg_path)
    groups_raw = raw.get("groups")
    if groups_raw is None:
        groups_raw = {}
    if not isinstance(groups_raw, dict):
        raise ConfigError(f"groups in {cfg_path} must be a mapping of group -> channel name")
    groups: dict[str, str] = {}
    used_channels: dict[str, str] = {}
    for raw_group, raw_channel in groups_raw.items():
        if not isinstance(raw_group, str) or not raw_group.strip():
            raise ConfigError(f"group names in {cfg_path} must be non-empty strings")
        group = raw_group.strip()
        if group in groups:
            raise ConfigError(f"duplicate group {group!r} in {cfg_path}")
        channel = _parse_channel(raw_channel, f"groups[{group}]", cfg_path)
        if channel in used_channels:
            raise ConfigError(
                f"channel #{channel} in {cfg_path} is mapped to both "
                f"{used_channels[channel]!r} and {group!r}"
            )
        groups[group] = channel
        used_channels[channel] = group
    return BotConfig(
        guild_id=guild_id, owner_id=owner_id, needs_you_channel=needs_you, groups=groups,
        launch_channel=launch,
    )


def load_token(env: Mapping[str, str] | None = None) -> str:
    """Return the bot token from ``DISCORD_TOKEN`` only; raise ConfigError if unset/blank."""
    source = os.environ if env is None else env
    token = (source.get(TOKEN_ENV) or "").strip()
    if not token:
        raise ConfigError(f"{TOKEN_ENV} is not set")
    return token


def default_projects_root() -> Path:
    """Where new projects are created: ``HUB_PROJECTS_ROOT`` or ``~/Projects``."""
    raw = (os.environ.get(PROJECTS_ROOT_ENV) or "").strip()
    return Path(raw).expanduser() if raw else DEFAULT_PROJECTS_ROOT


def validate_project_name(name: Any) -> str:
    """Validate a project ``name`` as a lowercase slug; raise ValueError with a clear reason."""
    if not isinstance(name, str) or not name.strip():
        raise ValueError("project name is required (lowercase letters, digits, hyphens)")
    if name != name.strip():
        raise ValueError(f"invalid project name {name!r}: no leading or trailing spaces")
    if name in (".", "..") or "/" in name or "\\" in name or ":" in name or Path(name).is_absolute():
        raise ValueError(f"invalid project name {name!r}: path separators and dots are not allowed")
    if not _SLUG_RE.match(name):
        raise ValueError(
            f"invalid project name {name!r}: use a lowercase slug (letters, digits, single hyphens)"
        )
    return name


@dataclass(frozen=True)
class NewProjectResult:
    """What creating a project did, for the ephemeral ``/new-project`` reply."""

    name: str
    path: str
    mode: str  # "local" or "github"
    scaffold: list[str] = field(default_factory=list)
    config_files: list[str] = field(default_factory=list)
    channel: str = ""
    channel_created: bool = False
    registration_error: str | None = None
    note: str | None = None


class NewProjectServiceProtocol(Protocol):
    """Creates a project on disk, updates configs and makes it live in Discord/head."""

    async def create_project(self, name: str, *, github: bool = False) -> NewProjectResult: ...

    async def add_project(self, source: str, name: str | None = None) -> NewProjectResult: ...


def format_new_project(result: NewProjectResult) -> str:
    """Human summary of a :class:`NewProjectResult` for the owner's ephemeral reply."""
    scaffold = ", ".join(result.scaffold) if result.scaffold else "(already present)"
    configs = ", ".join(result.config_files) if result.config_files else "none"
    remote = {"github": "github private repo", "local": "local bare remote", "cloned": "cloned",
              "folder": "existing folder (its own remote)"}.get(result.mode, result.mode)
    channel_state = "created" if result.channel_created else "linked"
    channel = result.channel or result.name
    verb = "Created" if result.mode in ("local", "github") else "Added"
    lines = [
        f"{verb} project `{result.name}` at `{result.path}`.",
        f"Remote: {remote}",
        f"Scaffold: {scaffold}",
        f"Configs updated: {configs}",
        f"Channel: #{channel} ({channel_state})",
    ]
    if result.registration_error:
        if "origin" in result.registration_error:
            lines.append("Note: the project works here. It isn't in the hub's project list for other PCs yet, "
                         "because the repo has no `origin` remote; add one, then run `hub adopt` in the folder.")
        else:
            lines.append(f"Note: the project works here, but it isn't in the hub's project list for other PCs: "
                         f"{result.registration_error}")
    if result.note:
        lines.append(result.note)
    return "\n".join(lines)


def build_intents() -> discord.Intents:
    """Intents the bot needs: guilds, guild messages, message content, reactions."""
    intents = discord.Intents.none()
    intents.guilds = True
    intents.guild_messages = True
    intents.message_content = True
    intents.reactions = True
    return intents


# --------------------------------------------------------------- pure helpers


def _truncate(text: str, limit: int) -> str:
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    if limit == 1:
        return "…"
    return text[: limit - 1] + "…"


def _one_line(text: str, limit: int) -> str:
    """Collapse control characters/whitespace to single spaces and truncate."""
    cleaned = " ".join(_CONTROL_RE.sub(" ", str(text)).split())
    return _truncate(cleaned, limit)


def _id_of(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return -1


def split_message(text: str, limit: int = 2000) -> list[str]:
    """Split ``text`` into Discord-sized chunks (each at most ``limit`` characters).

    Prefers paragraph, then line, then word boundaries, falling back to a hard cut.
    Whitespace at chunk boundaries is trimmed; all other characters are preserved in
    order. Blank text returns an empty list.
    """
    if limit <= 0:
        raise ValueError(f"limit must be > 0, got {limit}")
    rest = (text or "").strip()
    if not rest:
        return []
    chunks: list[str] = []
    while len(rest) > limit:
        window = rest[:limit]
        cut: tuple[int, int] | None = None
        for sep in ("\n\n", "\n", " "):
            idx = window.rfind(sep)
            if idx > 0 and rest[:idx].strip():
                cut = (idx, len(sep))
                break
        if cut is None:
            left, rest = rest[:limit], rest[limit:]
        else:
            idx, sep_len = cut
            left, rest = rest[:idx], rest[idx + sep_len :]
        left = left.rstrip()
        rest = rest.lstrip()
        if left:
            chunks.append(left)
    if rest:
        chunks.append(rest)
    return chunks


def thread_name(instance: Instance | str) -> str:
    """Discord thread name for an instance: ``"<persona> · <id>"`` (1–100 chars)."""
    if hasattr(instance, "persona") and hasattr(instance, "id"):
        raw = f"{display(getattr(instance, 'persona'))} · {getattr(instance, 'id')}"
    else:
        raw = str(instance)
    cleaned = " ".join(_CONTROL_RE.sub(" ", raw).split())
    if not cleaned:
        cleaned = "instance"
    if len(cleaned) > 100:
        cleaned = cleaned[:99] + "…"
    return cleaned


def status_table(instances: Any) -> str:
    """Render instances as an aligned plain-text table for ``/status``."""
    rows = list(instances)
    if not rows:
        return "No instances."
    headers = ("id", "persona", "group", "state", "node", "harness", "model")
    attrs = ("id", "persona", "group", "state", "node", "harness", "model")
    table: list[list[str]] = []
    for inst in rows:
        cells = []
        for attr in attrs:
            value = getattr(inst, attr, None)
            if attr == "model" and not value:
                value = "—"
            cells.append(_one_line(str(value if value is not None else "—"), 60))
        table.append(cells)
    widths = [len(headers[i]) for i in range(len(headers))]
    for row in table:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(cell))
    lines = ["  ".join(headers[i].ljust(widths[i]) for i in range(len(headers))).rstrip()]
    lines.append("  ".join("-" * widths[i] for i in range(len(headers))).rstrip())
    for row in table:
        lines.append("  ".join(row[i].ljust(widths[i]) for i in range(len(headers))).rstrip())
    return "\n".join(lines)


def _iter_options(options: Any) -> list[tuple[str, str, str]]:
    result: list[tuple[str, str, str]] = []
    if not isinstance(options, list):
        return result
    for opt in options:
        if not isinstance(opt, dict):
            continue
        oid = opt.get("optionId") or opt.get("id")
        if isinstance(oid, str) and oid:
            result.append(
                (oid, str(opt.get("kind") or "").lower(), str(opt.get("name") or "").lower())
            )
    return result


def approve_option_id(options: list[dict]) -> str | None:
    """Pick the ACP option id for Approve (prefers allow_once, then allow_always)."""
    opts = _iter_options(options)
    for wanted in ("allow_once", "allow_always"):
        for oid, kind, _name in opts:
            if kind == wanted:
                return oid
    for oid, kind, name in opts:
        if "allow" in kind or "approve" in name:
            return oid
    return opts[0][0] if opts else None


def always_option_id(options: list[dict]) -> str | None:
    """The ACP option id for "Always allow" (kind allow_always), or None when the agent offers none."""
    return next((oid for oid, kind, _name in _iter_options(options) if kind == "allow_always"), None)


def option_status(options: list[dict], option_id: str | None) -> str:
    """Card result text for the chosen option, from its kind (never "Approved" for a reject)."""
    if option_id is None:
        return "Rejected"
    kind = next((k for oid, k, _n in _iter_options(options) if oid == option_id), "")
    if kind.startswith("reject") or any(w in kind for w in ("deny", "cancel")):
        return "Rejected"
    if kind == "allow_always":
        return "Always allowed (this agent session)"
    return "Approved (once)" if kind == "allow_once" else f"Approved ({option_id})"


def reject_option_id(options: list[dict]) -> str | None:
    """Pick the ACP option id for Reject (prefers reject_once, then reject_always); None if none."""
    opts = _iter_options(options)
    for wanted in ("reject_once", "reject_always"):
        for oid, kind, _name in opts:
            if kind == wanted:
                return oid
    for oid, kind, name in opts:
        if any(word in kind for word in ("reject", "deny", "cancel")):
            return oid
        if any(word in name for word in ("reject", "deny", "cancel")):
            return oid
    return None


_TASK_ICON = {"working": "🔨", "you": "🙋", "stuck": "⚠️", "done": "✅", "failed": "❌"}


def _ago(when: Any, now: Any = None) -> str:
    from datetime import datetime, timezone

    secs = int(((now or datetime.now(timezone.utc)) - when).total_seconds())
    if secs < 60:
        return "just now"
    if secs < 3600:
        return f"{secs // 60}m ago"
    if secs < 86400:
        return f"{secs // 3600}h ago"
    return f"{secs // 86400}d ago"


def task_board(tasks: list[Any], *, markdown: bool = True, now: Any = None) -> str:
    """One line per task: status, name, who holds it, branch, last movement, summary."""
    if not tasks:
        return "No open tasks."
    tick = "`" if markdown else ""
    lines = []
    for t in tasks:
        holder = "you" if t.owner == "you" else f"{display(t.persona or '?')} {tick}{t.owner or '?'}{tick}"
        bits = [f"{_TASK_ICON.get(t.status, '•')} {tick}{t.id}{tick} · {t.status} · {holder}"]
        if t.branch:
            bits.append(f"{tick}{t.branch}{tick}")
        bits.append(_ago(t.updated, now))
        line = " · ".join(bits)
        if t.summary:
            line += f"\n    {_one_line(t.summary, 150)}"
        lines.append(line)
    return "\n".join(lines)


def tool_preview(tool: dict, *, limit: int = 300) -> str:
    """Short sanitized description of a permission request's tool (never its input/output)."""
    if not isinstance(tool, dict):
        return "tool"
    source = tool.get("toolCall") if isinstance(tool.get("toolCall"), dict) else tool
    parts: list[str] = []
    for key in ("kind", "title", "name"):
        value = source.get(key)
        if isinstance(value, str) and value.strip():
            cleaned = _one_line(value, limit)
            if cleaned and cleaned not in parts:
                parts.append(cleaned)
    if not parts:
        value = tool.get("tool") or tool.get("type")
        if isinstance(value, str) and value.strip():
            parts.append(_one_line(value, limit))
    return _truncate(" · ".join(parts), limit) if parts else "tool"


# ----------------------------------------------------------------- approvals


@dataclass
class Approval:
    """One pending ACP permission request waiting for the owner's button press."""

    id: str
    session_id: str
    tool: dict[str, Any]
    options: list[dict[str, Any]]
    note: str = ""  # why auto mode left this to the owner, if it was consulted


#: Auto mode hook: (approval) -> (option_id, reason) to approve without asking, (None, reason) to ask anyway
#: with that reason on the card, or None when auto mode is off for this request.
AutoDecider = Callable[["Approval"], Awaitable["tuple[str | None, str] | None"]]
AutoNotifier = Callable[["Approval", str, str], Awaitable[None]]

ApprovalNotifier = Callable[[Approval], Awaitable[None]]
ApprovalResolver = Callable[[Approval, str | None, bool], Awaitable[None]]


class ApprovalPolicy:
    """``PermissionPolicy`` backed by Discord Approve / Reject buttons.

    ``decide`` posts a card through the notifier, waits for the owner's first answer, and
    returns the chosen ACP ``optionId``; timeout or a failed card post returns ``None``
    (reject).  Buttons call :meth:`resolve`, which enforces the owner ID allowlist and
    first-answer-wins.
    """

    def __init__(self, *, owner_id: int, timeout: float = DEFAULT_APPROVAL_TIMEOUT) -> None:
        if timeout <= 0:
            raise ValueError(f"timeout must be > 0, got {timeout}")
        self.owner_id = owner_id
        self.timeout = float(timeout)
        self._pending: dict[str, Approval] = {}
        self._futures: dict[str, asyncio.Future[str | None]] = {}
        self._on_request: ApprovalNotifier | None = None
        self._on_resolved: ApprovalResolver | None = None
        self._auto: AutoDecider | None = None
        self._on_auto: AutoNotifier | None = None

    def set_auto(self, decider: AutoDecider | None, on_auto: AutoNotifier | None = None) -> None:
        """Consult `decider` before asking the owner; `on_auto` logs each automatic approval."""
        self._auto = decider
        if on_auto is not None:
            self._on_auto = on_auto

    def set_notifier(
        self, on_request: ApprovalNotifier | None = None, on_resolved: ApprovalResolver | None = None
    ) -> None:
        """Register async callbacks for posting a request card and updating it when resolved."""
        self._on_request = on_request
        self._on_resolved = on_resolved

    def pending(self) -> list[Approval]:
        """Return currently pending approvals."""
        return list(self._pending.values())

    def get(self, approval_id: str) -> Approval | None:
        """Return the pending approval with this short id, or None."""
        return self._pending.get(approval_id)

    def _new_id(self) -> str:
        for _ in range(20):
            request_id = new_ulid()[-6:].upper()
            if request_id not in self._pending:
                return request_id
        raise RuntimeError("could not allocate an approval id")

    async def decide(self, session_id: str, tool: dict, options: list[dict]) -> str | None:
        """Ask the owner; return the chosen ``optionId`` or ``None`` (reject / timeout)."""
        loop = asyncio.get_running_loop()
        approval = Approval(
            id=self._new_id(),
            session_id=str(session_id or ""),
            tool=dict(tool) if isinstance(tool, dict) else {},
            options=list(options) if isinstance(options, list) else [],
        )
        if self._auto is not None:
            try:
                verdict = await self._auto(approval)
            except Exception:  # noqa: BLE001 - a broken rule never approves; the owner decides
                logger.exception("auto mode failed for %s", approval.id)
                verdict = (None, "auto mode error")
            if verdict is not None:
                option_id, reason = verdict
                if option_id is not None:
                    if self._on_auto is not None:
                        try:
                            await self._on_auto(approval, option_id, reason)
                        except Exception:  # noqa: BLE001 - the log line is best effort
                            logger.warning("failed to log auto approval %s", approval.id)
                    return option_id
                approval.note = reason
        fut: asyncio.Future[str | None] = loop.create_future()
        self._pending[approval.id] = approval
        self._futures[approval.id] = fut
        result: str | None = None
        timed_out = False
        try:
            if self._on_request is not None:
                try:
                    await self._on_request(approval)
                except Exception:
                    logger.exception("failed to post approval card %s", approval.id)
                    return None
            try:
                result = await asyncio.wait_for(asyncio.shield(fut), self.timeout)
            except asyncio.TimeoutError:
                if fut.done() and not fut.cancelled():
                    result = fut.result()
                else:
                    timed_out = True
                    result = None
                    fut.cancel()
            if self._on_resolved is not None:
                try:
                    await self._on_resolved(approval, result, timed_out)
                except Exception:
                    logger.exception("failed to update approval card %s", approval.id)
            return result
        except asyncio.CancelledError:
            if not fut.done():
                fut.cancel()
            raise
        finally:
            self._pending.pop(approval.id, None)
            self._futures.pop(approval.id, None)

    async def resolve(self, approval_id: str, option_id: str | None, *, user_id: int) -> bool:
        """Resolve a pending approval if pressed by the owner; first answer wins."""
        if _id_of(user_id) != self.owner_id:
            return False
        approval = self._pending.get(approval_id)
        fut = self._futures.get(approval_id)
        if approval is None or fut is None or fut.done():
            return False
        fut.set_result(option_id)
        return True


def approval_card(approval: Approval) -> dict:
    """Discord embed dict for an approval card: short id, sanitized preview, options."""
    fields: list[dict[str, Any]] = [
        {"name": "request", "value": _truncate(approval.id, 100), "inline": True},
        {"name": "session", "value": _truncate(approval.session_id or "—", 200), "inline": True},
        {"name": "tool", "value": _one_line(tool_preview(approval.tool), 1024), "inline": False},
    ]
    if approval.note:
        fields.append({"name": "auto mode asked because", "value": _one_line(approval.note, 1024), "inline": False})
    option_lines: list[str] = []
    for opt in approval.options:
        if isinstance(opt, dict):
            oid = str(opt.get("optionId") or opt.get("id") or "?")
            name = _one_line(str(opt.get("name") or ""), 80)
            kind = _one_line(str(opt.get("kind") or ""), 40)
            label = name or oid
            if kind and kind != label:
                label = f"{label} ({kind})"
            option_lines.append(f"- `{oid}` {label}".rstrip())
        else:
            option_lines.append(f"- {_one_line(str(opt), 100)}")
    if option_lines:
        fields.append(
            {"name": "options", "value": _truncate("\n".join(option_lines), 1024), "inline": False}
        )
    return {"title": _truncate(f"Approval needed · {approval.id}", 256), "fields": fields}


def _embed_size(embed: dict) -> int:
    total = len(str(embed.get("title", ""))) + len(str(embed.get("description", "")))
    for item in embed.get("fields", []):
        total += len(str(item.get("name", ""))) + len(str(item.get("value", "")))
    return total


def _append_embed_field(embed: dict, name: str, value: str) -> None:
    """Append a field while keeping the embed under Discord's 6000-character budget."""
    field_name = _truncate(_one_line(name, 256), 256) or "field"
    field_value = _truncate(_one_line(value, 1024), 1024)
    room = _EMBED_TOTAL_LIMIT - _embed_size(embed) - len(field_name)
    if room <= 0:
        return
    fields = embed.setdefault("fields", [])
    fields.append(
        {"name": field_name, "value": _truncate(field_value, min(1024, room)), "inline": False}
    )


# ------------------------------------------------------------------- batching


class Batcher:
    """Coalesce streaming text updates per message and edit at most once per flush interval."""

    def __init__(
        self,
        edit: Callable[[str, str], Awaitable[None]],
        *,
        flush_interval: float = FLUSH_INTERVAL,
    ) -> None:
        if flush_interval <= 0:
            raise ValueError(f"flush_interval must be > 0, got {flush_interval}")
        self._edit = edit
        self.flush_interval = float(flush_interval)
        self._pending: dict[str, str] = {}
        self._task: asyncio.Task[None] | None = None
        self._closed = False

    def push(self, key: str, text: str) -> None:
        """Record the latest text for ``key``; pending updates flush together after the interval."""
        if self._closed:
            raise RuntimeError("batcher is closed")
        if self._pending.get(key) == text:
            return
        self._pending[key] = text
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run())

    async def _run(self) -> None:
        while self._pending:
            await asyncio.sleep(self.flush_interval)
            if self._pending:
                await self.flush()

    async def flush(self) -> None:
        """Edit every pending message once with its latest text."""
        batch, self._pending = self._pending, {}
        for key, text in batch.items():
            try:
                await self._edit(key, text)
            except Exception as exc:
                logger.warning("batched edit failed for %s: %s", key, exc.__class__.__name__)

    async def close(self) -> None:
        """Stop the timer and flush anything still pending."""
        if self._closed:
            return
        self._closed = True
        task, self._task = self._task, None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        if self._pending:
            await self.flush()


# ------------------------------------------------------------- Discord views


def _button(
    label: str,
    style: discord.ButtonStyle,
    custom_id: str,
    callback: Callable[[discord.Interaction], Awaitable[None]] | None = None,
    *,
    disabled: bool = False,
) -> ui.Button:
    button = ui.Button(
        label=_one_line(label, 80) or "Button",
        style=style,
        custom_id=custom_id[:100],
        disabled=disabled,
    )
    if callback is not None:
        button.callback = callback  # type: ignore[method-assign]
    return button


async def _noop(interaction: discord.Interaction) -> None:  # pragma: no cover - disabled buttons only
    return None


class _ApprovalView(ui.View):
    """Approve / Always allow / Reject buttons for one pending ACP permission request."""

    def __init__(self, approval: Approval, policy: ApprovalPolicy, *, disabled: bool = False) -> None:
        super().__init__(timeout=None)
        allow = approve_option_id(approval.options)
        always = always_option_id(approval.options)
        reject = reject_option_id(approval.options)
        buttons = [("Approve", discord.ButtonStyle.success, "approve", allow)]
        if always is not None and always != allow:  # the agent stops asking for this kind of action
            buttons.append(("Always allow", discord.ButtonStyle.primary, "always", always))
        buttons.append(("Reject", discord.ButtonStyle.danger, "reject", reject))
        for label, style, prefix, option_id in buttons:
            if disabled:
                callback: Callable[[discord.Interaction], Awaitable[None]] = _noop
            else:
                callback = self._resolver(policy, approval.id, option_id)
            self.add_item(_button(label, style, f"{prefix}:{approval.id}", callback, disabled=disabled))

    @staticmethod
    def _resolver(
        policy: ApprovalPolicy, approval_id: str, option_id: str | None
    ) -> Callable[[discord.Interaction], Awaitable[None]]:
        async def callback(interaction: discord.Interaction) -> None:
            user = getattr(interaction, "user", None)
            ok = await policy.resolve(
                approval_id, option_id, user_id=_id_of(getattr(user, "id", None))
            )
            if not ok:
                await interaction.response.send_message(
                    "Only the owner can answer, and only once.", ephemeral=True
                )
            else:
                await interaction.response.defer()

        return callback


class _QuestionView(ui.View):
    """One Answer button per option of a ``question`` card addressed to the owner."""

    def __init__(
        self,
        msg: messages_mod.Message,
        owner_id: int,
        on_answer: Callable[[messages_mod.Message, str, discord.Interaction], Awaitable[None]],
        *,
        disabled: bool = False,
    ) -> None:
        super().__init__(timeout=None)
        raw_options = msg.body.get("options") if isinstance(msg.body, dict) else None
        options = raw_options if isinstance(raw_options, list) else []
        prefix = new_ulid()[-8:]
        for index, raw in enumerate(options[:25]):
            option = str(raw)
            callback: Callable[[discord.Interaction], Awaitable[None]] | None = None
            if not disabled:

                async def callback(
                    interaction: discord.Interaction, chosen: str = option
                ) -> None:
                    user = getattr(interaction, "user", None)
                    if _id_of(getattr(user, "id", None)) != owner_id:
                        await interaction.response.send_message("Not allowed.", ephemeral=True)
                        return
                    await on_answer(msg, chosen, interaction)

            self.add_item(
                _button(
                    option or f"Option {index + 1}",
                    discord.ButtonStyle.primary,
                    f"answer:{prefix}:{index}",
                    callback,
                    disabled=disabled,
                )
            )


# ------------------------------------------------------------- bot itself


class InstanceManagerProtocol(Protocol):
    """The head's instance manager as the bot needs it."""

    async def summon(
        self,
        persona: str,
        group: str,
        workdir: Path,
        task: str,
        *,
        harness: str = "opencode",
        model: str | None = None,
    ) -> Instance: ...

    async def send(self, instance_id: str, text: str) -> None: ...

    async def stop(self, instance_id: str) -> None: ...

    async def resume(self, instance_id: str) -> None: ...


#: Personas that talk to the owner in the group's main channel instead of a thread of their own.
MAIN_CHANNEL_PERSONAS = frozenset({"pm", "operator"})


class _HubClient(discord.Client):
    """discord.Client that forwards gateway events to a :class:`HubBot`."""

    def __init__(self, bot: HubBot, *, intents: discord.Intents) -> None:
        super().__init__(intents=intents)
        self.bot = bot

    async def setup_hook(self) -> None:
        await self.bot.sync_commands()

    async def on_ready(self) -> None:
        logger.info("discord bot ready as %s", getattr(self.user, "name", "?"))

    async def on_message(self, message: discord.Message) -> None:
        await self.bot.on_message(message)

    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent) -> None:
        await self.bot.on_raw_reaction_add(payload)


class HubBot:
    """The owner-only Discord surface for Agent Hub.

    ``manager`` is any object implementing :class:`InstanceManagerProtocol`;
    ``approvals`` should be the same :class:`ApprovalPolicy` passed to the manager as its
    ``PermissionPolicy`` (a fresh one is created when omitted).
    """

    def __init__(
        self,
        config: BotConfig,
        db: Db,
        manager: InstanceManagerProtocol,
        *,
        approvals: ApprovalPolicy | None = None,
        flush_interval: float = FLUSH_INTERVAL,
        approval_timeout: float = DEFAULT_APPROVAL_TIMEOUT,
        project_service: NewProjectServiceProtocol | None = None,
        serve: list[str] | None = None,
    ) -> None:
        self.config = config
        self.db = db
        self.manager = manager
        self.project_service = project_service
        self.serve = serve  # groups this PC serves (head.yml serve:); None = all groups
        self.approvals = approvals if approvals is not None else ApprovalPolicy(
            owner_id=config.owner_id, timeout=approval_timeout
        )
        self.approvals.set_notifier(self._post_approval_card, self._update_approval_card)
        self.approvals._on_auto = self._post_auto_note  # the head sets the decider (it knows the rules)
        self._client = _HubClient(self, intents=build_intents())
        self.client = self._client
        self._guild = discord.Object(id=config.guild_id)
        self.tree = app_commands.CommandTree(self._client)
        self._batcher = Batcher(self._edit_stream, flush_interval=flush_interval)
        self._stream_buf: dict[str, str] = {}
        self._stream_messages: dict[str, tuple[Any, int, Any]] = {}
        self._webhooks: dict[Any, Any] = {}
        self._approval_messages: dict[str, Any] = {}
        self._register_commands()

    # -- wiring -------------------------------------------------------------

    def _register_commands(self) -> None:
        guild = self._guild
        for name, description, callback in (
            ("status", "Show hub instances and their states", self.cmd_status),
            ("summon", "Summon a persona instance in this group", self.cmd_summon),
            ("ask", "Send a message to the instance in this thread or group", self.cmd_ask),
            ("stop", "Stop (pause) an instance", self.cmd_stop),
            ("pause", "Pause all active instances", self.cmd_pause),
            ("resume", "Resume a paused instance", self.cmd_resume),
            ("brief", "Show a group brief", self.cmd_brief),
            ("tasks", "Show who holds which task in this group", self.cmd_tasks),

            (
                "new-project",
                "Create a new project and wire it into the hub",
                self.cmd_new_project,
            ),
            (
                "add-project",
                "Add an existing folder or git/GitHub repo as a hub project",
                self.cmd_add_project,
            ),
        ):
            self.tree.command(name=name, description=description, guild=guild)(callback)

    async def sync_commands(self) -> None:
        """Sync this guild's slash commands with Discord."""
        try:
            await self.tree.sync(guild=self._guild)
        except Exception as exc:
            logger.warning("failed to sync slash commands: %s", exc.__class__.__name__)

    def run(self, token: str) -> None:
        """Connect to Discord and run until stopped. The token is never logged."""
        if not token:
            raise ConfigError("token is empty")
        self._client.run(token)

    # -- interaction helpers ------------------------------------------------

    def _is_owner(self, interaction: Any) -> bool:
        user = getattr(interaction, "user", None)
        if user is None or getattr(user, "bot", False):
            return False
        if _id_of(getattr(user, "id", None)) != self.config.owner_id:
            return False
        guild_id = getattr(interaction, "guild_id", None)
        if guild_id is None:
            guild_id = getattr(getattr(interaction, "guild", None), "id", None)
        return guild_id is not None and _id_of(guild_id) == self.config.guild_id

    async def _defer(self, interaction: Any) -> None:
        try:
            await interaction.response.defer(ephemeral=True)
        except Exception:
            logger.debug("could not defer interaction", exc_info=True)

    async def _send_reply(self, interaction: Any, text: str, *, deferred: bool = False) -> None:
        chunks = split_message(text) or ["(empty)"]
        for index, chunk in enumerate(chunks):
            if deferred or index > 0:
                await interaction.followup.send(chunk, ephemeral=True)
            else:
                await interaction.response.send_message(chunk, ephemeral=True)

    async def _guard(self, interaction: Any) -> bool:
        """Defer the interaction when the caller is the owner in the configured guild."""
        if self._is_owner(interaction):
            await self._defer(interaction)
            return True
        await self._send_reply(interaction, "Not allowed.")
        return False

    # -- slash commands -----------------------------------------------------

    async def cmd_status(self, interaction: discord.Interaction) -> None:
        """Show every hub instance and its state."""
        if not await self._guard(interaction):
            return
        await self._send_reply(interaction, status_table(self.db.instances()), deferred=True)

    async def cmd_summon(
        self,
        interaction: discord.Interaction,
        persona: str,
        task: str | None = None,
        harness: str | None = None,
        model: str | None = None,
    ) -> None:
        """Summon a persona instance in this channel's group and open its thread."""
        if not await self._guard(interaction):
            return
        try:
            text = await self._do_summon(
                getattr(interaction, "channel", None), persona, task, harness, model
            )
        except Exception as exc:
            logger.warning("summon command failed: %s", exc)
            text = f"error: {exc}"
        await self._send_reply(interaction, text, deferred=True)

    async def cmd_ask(self, interaction: discord.Interaction, text: str) -> None:
        """Send a message to the thread's instance, or the group's PM / single instance."""
        if not await self._guard(interaction):
            return
        try:
            reply = await self._do_ask(getattr(interaction, "channel", None), text)
        except Exception as exc:
            logger.warning("ask command failed: %s", exc)
            reply = f"error: {exc}"
        await self._send_reply(interaction, reply, deferred=True)

    async def cmd_stop(self, interaction: discord.Interaction, instance: str) -> None:
        """Stop (pause) one instance by id."""
        if not await self._guard(interaction):
            return
        try:
            reply = await self._do_stop(instance)
        except Exception as exc:
            logger.warning("stop command failed: %s", exc)
            reply = f"error: {exc}"
        await self._send_reply(interaction, reply, deferred=True)

    async def cmd_pause(self, interaction: discord.Interaction) -> None:
        """Pause every active (idle, working, needs-you) instance."""
        if not await self._guard(interaction):
            return
        try:
            active = [inst for inst in self.db.instances() if inst.state in LIVE_STATES]
            if not active:
                reply = "No active instances to pause."
            else:
                paused: list[str] = []
                failed: list[str] = []
                for inst in active:
                    try:
                        await self.manager.stop(inst.id)
                        paused.append(inst.id)
                    except Exception as exc:
                        failed.append(f"{inst.id}: {exc}")
                reply = f"Paused {len(paused)} instance(s)" + (
                    ": " + ", ".join(f"`{i}`" for i in paused) if paused else ""
                )
                if failed:
                    reply += "\nFailed: " + "; ".join(failed)
        except Exception as exc:
            logger.warning("pause command failed: %s", exc)
            reply = f"error: {exc}"
        await self._send_reply(interaction, reply, deferred=True)

    async def cmd_resume(self, interaction: discord.Interaction, instance: str) -> None:
        """Resume a paused instance by id."""
        if not await self._guard(interaction):
            return
        try:
            inst_id = (instance or "").strip()
            inst = self.db.instance(inst_id)
            if inst is None:
                raise ValueError(f"unknown instance: {inst_id}")
            await self.manager.resume(inst.id)
            reply = f"Resumed `{inst.id}`."
        except Exception as exc:
            logger.warning("resume command failed: %s", exc)
            reply = f"error: {exc}"
        await self._send_reply(interaction, reply, deferred=True)

    async def cmd_brief(self, interaction: discord.Interaction, group: str | None = None) -> None:
        """Show the rendered brief/state for a group (default: this channel's group)."""
        if not await self._guard(interaction):
            return
        try:
            reply = self._do_brief(getattr(interaction, "channel", None), group)
        except Exception as exc:
            logger.warning("brief command failed: %s", exc)
            reply = f"error: {exc}"
        await self._send_reply(interaction, reply, deferred=True)

    async def cmd_tasks(self, interaction: discord.Interaction, everything: bool = False) -> None:
        """Task board for this channel's group: open tasks (and recent finished ones with everything)."""
        if not await self._guard(interaction):
            return
        group = self._group_for_channel(getattr(interaction, "channel", None))
        tasks = self.db.tasks(group=group, open_only=not everything)[:25]
        title = f"Tasks in {group}" if group else "Tasks (all groups)"
        await self._send_reply(interaction, f"**{title}**\n" + task_board(tasks), deferred=True)

    async def cmd_new_project(
        self, interaction: discord.Interaction, name: str, github: bool = False
    ) -> None:
        """Create a new project folder + hub layout, configs and Discord channel."""
        if not await self._guard(interaction):
            return
        try:
            slug = validate_project_name(name)
            if self.project_service is None:
                raise RuntimeError("project creation is not wired into this bot")
            result = await self.project_service.create_project(slug, github=bool(github))
            reply = format_new_project(result)
            await self._announce_launch(result)
        except Exception as exc:
            logger.warning("new-project command failed: %s", exc)
            reply = f"error: {exc}"
        await self._send_reply(interaction, reply, deferred=True)

    async def cmd_add_project(
        self, interaction: discord.Interaction, source: str, name: str | None = None
    ) -> None:
        """Link an existing folder (absolute path) or clone a git/GitHub repo, then wire it like /new-project."""
        if not await self._guard(interaction):
            return
        try:
            if self.project_service is None:
                raise RuntimeError("project creation is not wired into this bot")
            result = await self.project_service.add_project(source, name or None)
            reply = format_new_project(result)
            await self._announce_launch(result)
        except Exception as exc:
            logger.warning("add-project command failed: %s", exc)
            reply = await self._reopen_known_project(source, name) or f"error: {exc}"
        await self._send_reply(interaction, reply, deferred=True)

    async def _reopen_known_project(self, source: str, name: str | None) -> str | None:
        """A project the hub already has: bring back its channels if they were deleted, instead of an error."""
        from .head.daemon import classify_source, repo_slug

        try:
            kind, src = classify_source(source)
            slug = validate_project_name(name if name else repo_slug(src))
        except Exception:  # noqa: BLE001 - not a usable source; the original error stands
            return None
        chan = self.config.groups.get(slug)
        if not chan:
            return None
        made = []
        for ch in (chan, self.needs_you_name(slug)):
            channel, created = await self.ensure_text_channel(ch)
            if created:
                made.append(ch)
        target = await self._find_text_channel(chan)
        where = f"<#{target.id}>" if target is not None else f"#{chan}"
        if made:
            return (f"`{slug}` is already in the hub; I made its missing channels again: "
                    + ", ".join(f"#{m}" for m in made) + f". Talk to it in {where}.")
        return f"`{slug}` is already in the hub: talk to it in {where}."

    async def _announce_launch(self, result: NewProjectResult) -> None:
        """One public line per launched project in #launch: the log of every project and its channel."""
        try:
            channel, _ = await self.ensure_text_channel(self.config.launch_channel)
            if channel is None:
                return
            how = {"local": "new, local remote", "github": "new, private GitHub repo", "cloned": "cloned",
                   "folder": "existing folder"}.get(result.mode, result.mode)
            ch = self.config.channel_for_group(result.name) or result.channel or result.name
            mention = next((f"<#{c.id}>" for c in [await self._find_text_channel(ch)] if c is not None), f"#{ch}")
            await channel.send(_truncate(f"🚀 `{result.name}` ({how}) → {mention} · `{result.path}`", 2000))
        except Exception:  # noqa: BLE001 - the project is live either way
            logger.warning("could not post to #%s", self.config.launch_channel, exc_info=True)

    # -- command bodies -----------------------------------------------------

    def _group_for_channel(self, channel: Any) -> str | None:
        if channel is None:
            return None
        group: str | None = None
        name = getattr(channel, "name", None)
        if isinstance(name, str):
            group = self.config.group_for_channel(name)
        if group is None:
            parent = getattr(channel, "parent", None)
            parent_name = getattr(parent, "name", None)
            if isinstance(parent_name, str):
                group = self.config.group_for_channel(parent_name)
        if group is not None and self.serve is not None and group not in self.serve:
            return None  # another PC serves this team
        return group

    def add_group(self, group: str, channel: str | None = None) -> None:
        """Make ``group`` live in memory (config lookups) without a restart."""
        mapped = (channel or group).strip().lstrip("#").strip().lower()
        self.config.groups[group] = mapped

    async def ensure_text_channel(self, channel_name: str) -> tuple[Any | None, bool]:
        """Find or create ``#channel_name`` in the configured guild. Returns (channel, created)."""
        clean = (channel_name or "").strip().lstrip("#").strip()
        if not clean:
            return None, False
        channel = await self._find_text_channel(clean)
        if channel is not None:
            return channel, False
        guild = self._client.get_guild(self.config.guild_id)
        if guild is None:
            try:
                guild = await self._client.fetch_guild(self.config.guild_id)
            except Exception:
                return None, False
        if guild is None:
            return None, False
        try:
            created = await guild.create_text_channel(clean, reason="Agent Hub new project")
        except Exception as exc:
            logger.warning("could not create channel #%s: %s", clean, exc)
            return None, False
        return created, True

    def _channel_for_group(self, channel: Any, group: str) -> Any | None:
        if channel is not None:
            name = getattr(channel, "name", None)
            if isinstance(name, str) and self.config.group_for_channel(name) == group:
                if callable(getattr(channel, "create_thread", None)):
                    return channel
        parent = getattr(channel, "parent", None) if channel is not None else None
        if parent is not None:
            parent_name = getattr(parent, "name", None)
            if isinstance(parent_name, str) and self.config.group_for_channel(parent_name) == group:
                if callable(getattr(parent, "create_thread", None)):
                    return parent
        return None

    async def _do_summon(
        self,
        channel: Any,
        persona: str,
        task: str | None,
        harness: str | None,
        model: str | None,
    ) -> str:
        persona_name = canonical(persona or "")
        if not persona_name:
            raise ValueError("persona is required")
        group = self._group_for_channel(channel)
        if group is None:
            raise ValueError("this channel is not mapped to a group in discord.yml")
        workdir = _group_dir(group)
        chosen_harness = (harness or "").strip() or "opencode"
        chosen_model = (model or "").strip() or None
        inst = await self.manager.summon(
            persona_name,
            group,
            workdir,
            (task or "").strip(),
            harness=chosen_harness,
            model=chosen_model,
        )
        thread: Any = None
        target = self._channel_for_group(channel, group)
        if target is not None and persona_name not in MAIN_CHANNEL_PERSONAS:
            try:
                thread = await target.create_thread(
                    name=thread_name(inst),
                    type=discord.ChannelType.public_thread,
                    auto_archive_duration=1440,
                )
                thread_id = getattr(thread, "id", None)
                if thread_id is not None:
                    try:
                        self.db.update_instance(inst.id, thread_id=str(thread_id))
                    except KeyError:
                        logger.warning("summoned instance %s is not in the database", inst.id)
            except Exception as exc:
                logger.warning("could not create thread for %s: %s", inst.id, exc)
                thread = None
        details = f"harness {chosen_harness}" + (f", model {chosen_model}" if chosen_model else "")
        reply = (
            f"Summoned **{display(inst.persona)}** ({inst.persona}) as `{inst.id}` in group `{group}` ({details})."
        )
        if thread is not None:
            mention = getattr(thread, "mention", None)
            if not mention:
                thread_id = getattr(thread, "id", None)
                mention = f"<#{thread_id}>" if thread_id is not None else ""
            if mention:
                reply += f"\nThread: {mention}"
        return reply

    async def _do_ask(self, channel: Any, text: str) -> str:
        content = (text or "").strip()
        if not content:
            raise ValueError("text is required")
        channel_id = str(getattr(channel, "id", "")) if channel is not None else ""
        inst = self.db.by_thread(channel_id) if channel_id else None
        if inst is None:
            group = self._group_for_channel(channel)
            if group is None:
                raise ValueError("use this in an instance thread or a mapped group channel")
            live = [i for i in self.db.instances(group=group) if i.state in LIVE_STATES]
            pms = [i for i in live if i.persona.lower() == "pm"]
            if pms:
                inst = max(pms, key=lambda i: (i.updated, i.created))
            elif len(live) == 1:
                inst = live[0]
        if inst is None:
            raise ValueError("no single live instance here; use an instance thread or /summon one first")
        await self.manager.send(inst.id, content)
        return f"Sent to `{inst.id}`."

    async def _do_stop(self, instance: str) -> str:
        inst_id = (instance or "").strip()
        inst = self.db.instance(inst_id)
        if inst is None:
            raise ValueError(f"unknown instance: {inst_id}")
        await self.manager.stop(inst.id)
        return f"Stopped `{inst.id}` (paused)."

    def _do_brief(self, channel: Any, group: str | None) -> str:
        chosen = (group or "").strip().strip("/") or None
        if chosen is None:
            chosen = self._group_for_channel(channel)
        if chosen is None:
            raise ValueError("pass a group or use a mapped group channel")
        from . import context as context_mod

        groups_root = hub_home() / "groups"
        layers = context_mod.build_layers(project=None, groups_root=groups_root, group=chosen)
        text = context_mod.render(layers)
        if not text.strip():
            return f"No brief found for group `{chosen}`."
        return text

    # -- gateway events -----------------------------------------------------

    async def on_message(self, message: Any) -> None:
        """Route the owner's plain messages; ignore everyone else, bots and slash-like text."""
        author = getattr(message, "author", None)
        if author is None or getattr(author, "bot", False):
            return
        if _id_of(getattr(author, "id", None)) != self.config.owner_id:
            return
        guild = getattr(message, "guild", None)
        if guild is None or _id_of(getattr(guild, "id", None)) != self.config.guild_id:
            return
        content = (getattr(message, "content", "") or "").strip()
        if not content or content.startswith("/"):
            return
        channel = getattr(message, "channel", None)
        if channel is None:
            return
        channel_id = str(getattr(channel, "id", ""))
        inst = self.db.by_thread(channel_id) if channel_id else None
        from_channel = inst is None  # typed in the group channel, not in the agent's own thread
        if inst is None:
            group = self._group_for_channel(channel)
            if group is None:
                return
            live = [i for i in self.db.instances(group=group) if i.state in LIVE_STATES]
            pms = [i for i in live if i.persona.lower() == "pm"]
            if pms:
                inst = max(pms, key=lambda i: (i.updated, i.created))
            elif len(live) == 1:
                inst = live[0]
        if inst is None:
            return
        try:
            await self.manager.send(inst.id, content)
        except Exception as exc:
            logger.warning("could not send message to %s: %s", inst.id, exc)
            return
        if from_channel and inst.thread_id:
            # The agent answers in its own thread; say where, or a channel message looks ignored.
            try:
                await channel.send(f"→ sent to {display(inst.persona)} · answering in <#{inst.thread_id}>")
            except Exception as exc:  # noqa: BLE001 - the pointer is a courtesy, never fatal
                logger.warning("could not post thread pointer: %s", exc.__class__.__name__)

    async def on_raw_reaction_add(self, payload: Any) -> None:
        """Owner's 🛑 reaction on an instance's webhook message stops that instance."""
        if _id_of(getattr(payload, "user_id", None)) != self.config.owner_id:
            return
        emoji = getattr(payload, "emoji", None)
        emoji_name = getattr(emoji, "name", emoji)
        if str(emoji_name) != STOP_EMOJI:
            return
        guild_id = getattr(payload, "guild_id", None)
        if guild_id is not None and _id_of(guild_id) != self.config.guild_id:
            return
        channel_id = _id_of(getattr(payload, "channel_id", None))
        if channel_id < 0:
            return
        inst = self.db.by_thread(str(channel_id))
        if inst is None:
            return
        channel = await self._channel_by_id(channel_id)
        if channel is None:
            return
        message_id = getattr(payload, "message_id", None)
        if message_id is None:
            return
        try:
            message = await channel.fetch_message(message_id)
        except Exception as exc:
            logger.warning("could not fetch reacted message %s: %s", message_id, exc)
            return
        if getattr(message, "webhook_id", None) is None:
            return  # only messages posted by an instance webhook
        try:
            await self.manager.stop(inst.id)
        except Exception as exc:
            logger.warning("could not stop %s: %s", inst.id, exc)

    # -- agent events, streaming and cards ----------------------------------

    async def on_agent_event(self, instance_id: str, event: object) -> None:
        """Stream text deltas/cards for one instance event; never post tool output or code."""
        kind = str(getattr(event, "kind", "") or "")
        text = str(getattr(event, "text", "") or "")
        if kind == "message":
            msg: messages_mod.Message | None = None
            if text.strip():
                try:
                    msg = messages_mod.parse(text)
                except messages_mod.MessageError:
                    msg = None
            if msg is not None:
                await self._finish_stream(instance_id)
                await self.post_card(msg, instance_id)
                return
            await self._stream_delta(instance_id, text)
        elif kind == "error":
            await self._finish_stream(instance_id)
            await self._post_error(instance_id, text)
        elif kind == "done":
            await self._finish_stream(instance_id)
        # thought/tool_call/tool_update/plan/usage/title/permission: not posted as text.

    async def _stream_delta(self, instance_id: str, delta: str) -> None:
        if not delta:
            return
        inst = self.db.instance(instance_id)
        if inst is None:
            return
        buf = self._stream_buf.get(instance_id, "") + delta
        if instance_id in self._stream_messages:
            if len(buf) <= 2000:
                self._stream_buf[instance_id] = buf
                self._batcher.push(instance_id, buf)
                return
            # The active message is full: finalize it at exactly 2000 chars, then continue.
            await self._edit_stream(instance_id, buf[:2000])
            self._stream_buf.pop(instance_id, None)
            self._stream_messages.pop(instance_id, None)
            buf = buf[2000:]
        while buf:
            if len(buf) > 2000:
                part, buf = buf[:2000], buf[2000:]
                await self._send_stream_message(inst, part, keep=False)
            else:
                await self._send_stream_message(inst, buf, keep=True)
                self._stream_buf[instance_id] = buf
                buf = ""

    async def _send_stream_message(self, instance: Instance, text: str, *, keep: bool) -> None:
        posted = await self._post_instance(instance, text)
        if posted is None or not keep:
            return
        webhook, message, thread = posted
        message_id = getattr(message, "id", None)
        if message_id is not None:
            self._stream_messages[instance.id] = (webhook, int(message_id), thread)

    async def _edit_stream(self, instance_id: str, text: str) -> None:
        state = self._stream_messages.get(instance_id)
        if state is None:
            return
        webhook, message_id, thread = state
        kwargs: dict[str, Any] = {"content": text[:2000]}
        if thread is not None:
            kwargs["thread"] = thread
        try:
            await webhook.edit_message(message_id, **kwargs)
        except Exception as exc:
            logger.warning("failed to edit streamed message for %s: %s", instance_id, exc)

    async def _finish_stream(self, instance_id: str) -> None:
        await self._batcher.flush()
        self._stream_buf.pop(instance_id, None)
        self._stream_messages.pop(instance_id, None)

    async def _post_error(self, instance_id: str, text: str) -> None:
        inst = self.db.instance(instance_id)
        if inst is None:
            return
        summary = _one_line(text, 500) or "agent error"
        await self._post_instance(inst, f"⚠️ error: {summary}")

    async def post_card(self, msg: messages_mod.Message, instance_id: str | None = None) -> None:
        """Post a hub message card according to its visibility (quiet/thread/group/needs-you)."""
        visibility = messages_mod.visibility(msg)
        if visibility == "quiet":
            self.db.log(
                "card.quiet", instance=instance_id, task=msg.task, frm=msg.frm, to=msg.to
            )
            return
        embed_dict = messages_mod.card(msg)
        inst = self.db.instance(instance_id) if instance_id else None
        if inst is None:
            inst = self.db.instance(msg.frm)
        if visibility == "needs-you":
            channel = await self._needs_you_for(inst.group if inst is not None else None)
            if channel is None:
                logger.warning("#%s channel not found", self.config.needs_you_channel)
                return
            view = (
                _QuestionView(msg, self.config.owner_id, self._answer_question)
                if msg.type == "question"
                else None
            )
            content = f"<@{self.config.owner_id}> needs you · `{_truncate(msg.task, 100)}`"
            await channel.send(
                content=content[:2000],
                embed=discord.Embed.from_dict(embed_dict),
                view=view,
            )
            return
        if inst is None:
            logger.warning("card for unknown instance %s dropped", instance_id or msg.frm)
            return
        group_channel = visibility == "group" or not inst.thread_id
        await self._post_instance_embed(inst, embed_dict, group_channel=group_channel)

    async def _answer_question(
        self, msg: messages_mod.Message, option: str, interaction: Any
    ) -> None:
        target = self.db.instance(msg.frm)
        if target is None:
            live = [
                inst
                for inst in self.db.instances()
                if inst.persona.lower() == canonical(msg.frm) and inst.state in LIVE_STATES
            ]
            if live:
                target = max(live, key=lambda i: (i.updated, i.created))
        note = ""
        if target is None:
            note = f"no live instance {msg.frm}"
        else:
            try:
                await self.manager.send(target.id, f"Answer to '{msg.task}': {option}")
                note = f"sent to {target.id}"
            except Exception as exc:
                note = f"could not deliver to {target.id}: {exc}"
        embed = messages_mod.card(msg)
        _append_embed_field(embed, "answer", f"{option} ({note})" if note else option)
        view = _QuestionView(msg, self.config.owner_id, self._answer_question, disabled=True)
        await interaction.response.edit_message(
            embed=discord.Embed.from_dict(embed), view=view
        )

    # -- approval card posting ---------------------------------------------

    async def _post_auto_note(self, approval: Approval, option_id: str, reason: str) -> None:
        """One line per automatic approval in the group's needs-you channel, so the owner can see what ran."""
        inst = next((i for i in self.db.instances() if i.session_id == approval.session_id), None)
        channel = await self._needs_you_for(inst.group if inst else None)
        if channel is None:
            return
        who = f"{display(inst.persona)} `{inst.id}`" if inst else f"session `{approval.session_id[-6:]}`"
        line = f"✅ auto · {who} · {tool_preview(approval.tool, limit=200)} · {reason}"
        await channel.send(_truncate(line, 2000))

    def needs_you_name(self, group: str | None) -> str:
        """Each mapped group has its own approvals channel, `#<group channel>-needs-you`; else the shared one."""
        chan = self.config.groups.get(group) if group else None
        return f"{chan}-{self.config.needs_you_channel}"[:100] if chan else self.config.needs_you_channel

    def _group_for_session(self, session_id: str) -> str | None:
        """The group of the instance running this ACP session (None if unknown)."""
        if not session_id:
            return None
        return next((i.group for i in self.db.instances() if i.session_id == session_id), None)

    async def _needs_you_for(self, group: str | None) -> Any:
        """The group's needs-you channel, falling back to the shared #needs-you if it doesn't exist."""
        channel = await self._find_text_channel(self.needs_you_name(group))
        if channel is None and group is not None:
            channel = await self._find_text_channel(self.config.needs_you_channel)
        return channel

    async def _post_approval_card(self, approval: Approval) -> None:
        channel = await self._needs_you_for(self._group_for_session(approval.session_id))
        if channel is None:
            raise RuntimeError(f"#{self.config.needs_you_channel} channel not found")
        view = _ApprovalView(approval, self.approvals)
        message = await channel.send(
            content=f"<@{self.config.owner_id}> approval needed · `{approval.id}`",
            embed=discord.Embed.from_dict(approval_card(approval)),
            view=view,
        )
        self._approval_messages[approval.id] = message

    async def _update_approval_card(
        self, approval: Approval, option_id: str | None, timed_out: bool
    ) -> None:
        message = self._approval_messages.pop(approval.id, None)
        if message is None:
            return
        if timed_out:
            status = "Timed out — rejected"
        else:
            status = option_status(approval.options, option_id)
        embed = approval_card(approval)
        _append_embed_field(embed, "result", status)
        try:
            await message.edit(
                embed=discord.Embed.from_dict(embed),
                view=_ApprovalView(approval, self.approvals, disabled=True),
            )
        except Exception as exc:
            logger.warning("failed to update approval card %s: %s", approval.id, exc)

    # -- Discord transport --------------------------------------------------

    async def _find_text_channel(self, channel_name: str | None) -> Any | None:
        if not channel_name:
            return None
        guild = self._client.get_guild(self.config.guild_id)
        if guild is None:
            try:
                guild = await self._client.fetch_guild(self.config.guild_id)
            except Exception:
                return None
        channel = discord.utils.get(guild.text_channels, name=channel_name)
        if channel is not None:
            return channel
        try:
            channels = await guild.fetch_channels()
        except Exception:
            return None
        for item in channels:
            if isinstance(item, discord.TextChannel) and item.name == channel_name:
                return item
        return None

    async def _channel_by_id(self, channel_id: int) -> Any | None:
        channel = self._client.get_channel(channel_id)
        if channel is not None:
            return channel
        try:
            return await self._client.fetch_channel(channel_id)
        except Exception:
            return None

    async def _webhook_for(self, channel: Any) -> Any:
        key = getattr(channel, "id", id(channel))
        if key in self._webhooks:
            return self._webhooks[key]
        webhooks = await channel.webhooks()
        webhook = next(
            (
                w
                for w in webhooks
                if getattr(w, "name", None) == WEBHOOK_NAME and getattr(w, "token", None)
            ),
            None,
        )
        if webhook is None:
            webhook = await channel.create_webhook(name=WEBHOOK_NAME)
        self._webhooks[key] = webhook
        return webhook

    async def _target_for_instance(self, instance: Instance) -> tuple[Any | None, Any | None]:
        if instance.thread_id and str(instance.thread_id).isdigit():
            thread = await self._channel_by_id(int(instance.thread_id))
            if thread is not None and getattr(thread, "parent", None) is not None:
                return thread.parent, thread
        channel_name = self.config.channel_for_group(instance.group)
        if channel_name:
            return await self._find_text_channel(channel_name), None
        return None, None

    async def _post_instance(self, instance: Instance, content: str) -> tuple[Any, Any, Any] | None:
        channel, thread = await self._target_for_instance(instance)
        if channel is None:
            logger.warning("no channel for instance %s", instance.id)
            return None
        try:
            webhook = await self._webhook_for(channel)
            kwargs: dict[str, Any] = {
                "username": _truncate(instance.persona or "agent", 80),
                "content": content[:2000],
                "wait": True,
            }
            if thread is not None:
                kwargs["thread"] = thread
            message = await webhook.send(**kwargs)
            return webhook, message, thread
        except Exception as exc:
            logger.warning("failed to post as %s: %s", instance.id, exc)
            return None

    async def _post_instance_embed(
        self, instance: Instance, embed_dict: dict, *, group_channel: bool = False
    ) -> None:
        if group_channel:
            channel_name = self.config.channel_for_group(instance.group)
            channel = await self._find_text_channel(channel_name) if channel_name else None
            thread = None
        else:
            channel, thread = await self._target_for_instance(instance)
        if channel is None:
            logger.warning("no channel for instance %s card", instance.id)
            return
        try:
            webhook = await self._webhook_for(channel)
            kwargs: dict[str, Any] = {
                "username": _truncate(instance.persona or "agent", 80),
                "embed": discord.Embed.from_dict(embed_dict),
            }
            if thread is not None:
                kwargs["thread"] = thread
            await webhook.send(**kwargs)
        except Exception as exc:
            logger.warning("failed to post card for %s: %s", instance.id, exc)


def _group_dir(group: str) -> Path:
    """Return the local groups-repo folder for ``group``, rejecting escapes."""
    if not group or "\\" in group or ":" in group or group.startswith("/") or Path(group).is_absolute():
        raise ValueError(f"invalid group name: {group!r}")
    parts = group.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError(f"invalid group name: {group!r}")
    return hub_home().joinpath("groups", *parts)


# ----------------------------------------------------------------------- CLI


class _StandaloneManager:
    """Stand-in for ``hub discord``: the real manager is injected by the head daemon."""

    @staticmethod
    def _unavailable() -> NoReturn:
        raise RuntimeError(
            "no instance manager is wired in; instance control runs through the head daemon"
        )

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
        self._unavailable()

    async def send(self, instance_id: str, text: str) -> None:
        self._unavailable()

    async def stop(self, instance_id: str) -> None:
        self._unavailable()

    async def resume(self, instance_id: str) -> None:
        self._unavailable()


def cmd_discord(a: argparse.Namespace) -> int:
    """Run ``hub discord``: validate config, then either ``--check`` or run the bot."""
    try:
        config = load_config()
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if a.check:
        groups = ", ".join(
            f"{group} -> #{channel}" for group, channel in sorted(config.groups.items())
        ) or "none"
        print(
            f"config ok: guild {config.guild_id}, owner {config.owner_id}, "
            f"needs-you #{config.needs_you_channel}, groups: {groups}"
        )
        return 0
    try:
        token = load_token()
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    db = Db()
    bot = HubBot(config, db, _StandaloneManager())
    print(f"starting Discord bot for guild {config.guild_id} ...")
    bot.run(token)
    return 0


def register(subparsers: argparse._SubParsersAction) -> None:
    """Add the ``hub discord`` subcommand."""
    parser = subparsers.add_parser(
        "discord", help="run the Discord bot (or validate its config with --check)"
    )
    parser.add_argument(
        "--check", action="store_true", help="validate HUB_HOME/discord.yml and exit"
    )
    parser.set_defaults(fn=cmd_discord)
