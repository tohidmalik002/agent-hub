"""Agent message envelope: parse, render, Discord card and visibility.

A message is a fenced ``hub`` block of YAML (the A2A-shaped envelope plus the
type's PACT-style fields) followed by optional free English (at most 10 lines).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import yaml

TYPES = ("handoff", "question", "done", "failed", "info", "pr")
STATUSES = ("submitted", "working", "input-required", "completed", "failed")

_ENVELOPE_KEYS = ("type", "task", "status", "from", "to", "refs")
_MAX_TEXT_LINES = 10

_CARD_TOTAL_LIMIT = 6000
_CARD_TITLE_LIMIT = 256
_CARD_FIELD_NAME_LIMIT = 256
_CARD_FIELD_VALUE_LIMIT = 1024
_CARD_DESCRIPTION_LIMIT = 4096
_CARD_MAX_FIELDS = 25


class MessageError(ValueError):
    """Raised when an agent message is malformed or invalid."""


@dataclass
class Message:
    """One agent-to-agent message."""

    type: str
    task: str
    status: str
    frm: str
    to: str
    refs: list[str]
    body: dict[str, object]
    text: str = ""


def _nonempty(value: Any) -> bool:
    """Return True if a required field value carries content."""
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, tuple, dict, set)):
        return bool(value)
    return True


def _require(body: dict[str, object], key: str, msg_type: str) -> None:
    if key not in body or not _nonempty(body[key]):
        raise MessageError(f"{msg_type} message requires non-empty '{key}'")


def _validate_body_fields(msg_type: str, body: dict[str, object]) -> None:
    """Validate the fields required for a message type."""
    if msg_type not in TYPES:
        raise MessageError(f"unknown message type: {msg_type!r}")
    if msg_type == "handoff":
        _require(body, "needs", msg_type)
        _require(body, "acceptance", msg_type)
    elif msg_type == "question":
        _require(body, "question", msg_type)
        options = body.get("options")
        if not isinstance(options, list) or len(options) < 2:
            raise MessageError("question message requires 'options' with at least 2 entries")
        if not all(_nonempty(option) for option in options):
            raise MessageError("question message options must be non-empty")
        if "default" not in body or not _nonempty(body["default"]):
            raise MessageError("question message requires non-empty 'default'")
        if body["default"] not in options:
            raise MessageError("question message 'default' must be one of 'options'")
    elif msg_type == "done":
        _require(body, "evidence", msg_type)
    elif msg_type == "failed":
        _require(body, "error", msg_type)
        _require(body, "tried", msg_type)
    elif msg_type == "pr":
        _require(body, "branch", msg_type)
        _require(body, "summary", msg_type)
        _require(body, "tests", msg_type)
    # info has no required fields.


def _clean_text(text: str) -> str:
    """Normalize free English: strip edge blank lines and enforce the line cap."""
    cleaned = text.replace("\r\n", "\n").replace("\r", "\n").strip("\n")
    if not cleaned.strip():
        return ""
    lines = cleaned.split("\n")
    if len(lines) > _MAX_TEXT_LINES:
        raise MessageError(f"free text is limited to {_MAX_TEXT_LINES} lines (got {len(lines)})")
    return cleaned


def _validate_message(m: Message) -> None:
    """Validate an in-memory Message before rendering or building a card."""
    if m.type not in TYPES:
        raise MessageError(f"unknown message type: {m.type!r}")
    if m.status not in STATUSES:
        raise MessageError(f"unknown status: {m.status!r}")
    for name, value in (("task", m.task), ("from", m.frm), ("to", m.to)):
        if not isinstance(value, str) or not value.strip():
            raise MessageError(f"'{name}' must be a non-empty string")
    if not isinstance(m.refs, list) or not all(isinstance(r, str) for r in m.refs):
        raise MessageError("'refs' must be a list of strings")
    if not isinstance(m.body, dict):
        raise MessageError("'body' must be a mapping")
    for key in m.body:
        if not isinstance(key, str):
            raise MessageError(f"body field names must be strings (got {key!r})")
        if key in _ENVELOPE_KEYS:
            raise MessageError(f"body may not use envelope field '{key}'")
    _clean_text(m.text)
    _validate_body_fields(m.type, m.body)


def parse(raw: str) -> Message:
    """Parse a raw message (fenced YAML block + optional free English)."""
    if not isinstance(raw, str):
        raise MessageError("message must be a string")
    lines = raw.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    start = None
    for index, line in enumerate(lines):
        stripped = line.strip()
        if stripped == "```hub":
            if start is not None:
                raise MessageError("multiple ```hub blocks found")
            start = index
    if start is None:
        raise MessageError("missing ```hub block")
    if any(line.strip() for line in lines[:start]):
        raise MessageError("unexpected content before the ```hub block")
    end = None
    for index in range(start + 1, len(lines)):
        if lines[index].strip() == "```":
            end = index
            break
    if end is None:
        raise MessageError("unterminated ```hub block")
    yaml_text = "\n".join(lines[start + 1 : end])
    trailing = "\n".join(lines[end + 1 :])
    if any(line.strip() == "```hub" for line in lines[end + 1 :]):
        raise MessageError("multiple ```hub blocks found")
    text = _clean_text(trailing)

    try:
        data = yaml.safe_load(yaml_text)
    except yaml.YAMLError as exc:
        raise MessageError(f"invalid YAML in message: {exc}") from exc
    if not isinstance(data, dict):
        raise MessageError("message YAML block must be a mapping")
    for key in data:
        if not isinstance(key, str):
            raise MessageError(f"message field names must be strings (got {key!r})")

    msg_type = data.get("type")
    if not isinstance(msg_type, str) or msg_type not in TYPES:
        raise MessageError(f"unknown message type: {msg_type!r}")
    status = data.get("status")
    if not isinstance(status, str) or status not in STATUSES:
        raise MessageError(f"unknown status: {status!r}")

    for key in ("task", "from", "to"):
        value = data.get(key)
        if not isinstance(value, str) or not value.strip():
            raise MessageError(f"missing or empty envelope field '{key}'")
    task = data["task"]
    frm = data["from"]
    to = data["to"]

    refs = data.get("refs", [])
    if refs is None:
        refs = []
    if not isinstance(refs, list) or not all(isinstance(r, str) for r in refs):
        raise MessageError("'refs' must be a list of strings")

    body = {key: value for key, value in data.items() if key not in _ENVELOPE_KEYS}
    _validate_body_fields(msg_type, body)
    return Message(
        type=msg_type,
        task=task,
        status=status,
        frm=frm,
        to=to,
        refs=list(refs),
        body=body,
        text=text,
    )


def render(m: Message) -> str:
    """Render a message back to the fenced YAML block + optional free English."""
    _validate_message(m)
    data: dict[str, object] = {
        "type": m.type,
        "task": m.task,
        "status": m.status,
        "from": m.frm,
        "to": m.to,
        "refs": list(m.refs),
    }
    data.update(m.body)
    try:
        dumped = yaml.safe_dump(data, sort_keys=False, allow_unicode=True, default_flow_style=False)
    except (yaml.YAMLError, TypeError) as exc:
        raise MessageError(f"message is not YAML-serializable: {exc}") from exc
    block = "```hub\n" + dumped.rstrip("\n") + "\n```"
    text = _clean_text(m.text)
    if text:
        return block + "\n\n" + text
    return block


def _format_value(value: object) -> str:
    """Format one body value for display in a Discord embed field."""
    if isinstance(value, str):
        return value
    if isinstance(value, (list, tuple)):
        return "\n".join(f"- {_format_value(item)}" for item in value)
    if isinstance(value, dict):
        return yaml.safe_dump(value, sort_keys=False, allow_unicode=True, default_flow_style=True).strip()
    return str(value)


def _truncate(value: str, limit: int) -> str:
    """Truncate a string to at most ``limit`` characters, ending with an ellipsis."""
    if limit <= 0:
        return ""
    if len(value) <= limit:
        return value
    if limit == 1:
        return "…"
    return value[: limit - 1] + "…"


def card(m: Message) -> dict:
    """Build a Discord embed dict for the message, at most 6000 characters."""
    _validate_message(m)
    title = _truncate(f"{m.type} · {m.task}", _CARD_TITLE_LIMIT)
    description = _truncate(_clean_text(m.text), _CARD_DESCRIPTION_LIMIT) if m.text.strip() else ""

    fields: list[dict[str, object]] = [
        {"name": "from → to", "value": f"{m.frm} → {m.to}", "inline": True},
        {"name": "status", "value": m.status, "inline": True},
    ]
    if m.refs:
        fields.append({"name": "refs", "value": ", ".join(m.refs), "inline": False})
    for key, value in m.body.items():
        formatted = _format_value(value) or "—"
        fields.append(
            {
                "name": _truncate(key, _CARD_FIELD_NAME_LIMIT),
                "value": formatted,
                "inline": False,
            }
        )
    if len(fields) > _CARD_MAX_FIELDS:
        dropped = len(fields) - (_CARD_MAX_FIELDS - 1)
        fields = fields[: _CARD_MAX_FIELDS - 1]
        fields.append({"name": "more", "value": f"… {dropped} more fields", "inline": False})
    for item in fields:
        item["value"] = _truncate(str(item["value"]), _CARD_FIELD_VALUE_LIMIT)

    def total_chars(desc: str, flds: list[dict[str, object]]) -> int:
        return (
            len(title)
            + len(desc)
            + sum(len(str(f["name"])) + len(str(f["value"])) for f in flds)
        )

    while total_chars(description, fields) > _CARD_TOTAL_LIMIT:
        overflow = total_chars(description, fields) - _CARD_TOTAL_LIMIT
        largest_kind = "description"
        largest_len = len(description)
        largest_index = -1
        for index, item in enumerate(fields):
            value_len = len(str(item["value"]))
            if value_len > largest_len:
                largest_kind = "field"
                largest_len = value_len
                largest_index = index
        if largest_len <= 1:
            # Cannot shrink names/title further without losing structure; drop a field.
            if len(fields) > 1:
                fields.pop()
                continue
            break
        if largest_kind == "description":
            new_len = max(1, len(description) - overflow)
            description = _truncate(description, new_len)
        else:
            item = fields[largest_index]
            current = str(item["value"])
            new_len = max(1, len(current) - overflow)
            item["value"] = _truncate(current, new_len) if new_len < len(current) else current

    embed: dict[str, object] = {"title": title, "fields": fields}
    if description:
        embed["description"] = description
    return embed


def visibility(m: Message) -> str:
    """Return where the message is shown: quiet | thread | group | needs-you."""
    if m.type not in TYPES:
        raise MessageError(f"unknown message type: {m.type!r}")
    if m.type == "question":
        if isinstance(m.to, str) and m.to.strip().lower() == "you":
            return "needs-you"
        return "group"
    if m.type == "failed":
        return "group"
    if m.type in ("done", "pr", "handoff"):
        return "thread"
    return "quiet"
