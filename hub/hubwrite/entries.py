"""Entry files: one Markdown file per journal entry, note or chat outcome, never edited in place.

Layout: <root>/<dir>/<YYYY-MM-DD>/<device>-<instance>-<ulid>.md, where root is a project `.hub/` or a
group folder. Unique names mean two devices never write the same file, so entries never conflict.
"""
from __future__ import annotations

import logging
import os
import re
import socket
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable

import yaml

from .secrets import SecretFound, scan_secrets
from .ulid import new_ulid

KIND_DIRS = {"journal": "journal", "note": "notes", "chat": "chats"}
logger = logging.getLogger(__name__)
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_FRONTMATTER = re.compile(r"\A---\n(.*?\n)---\n?", re.S)


@dataclass
class Entry:
    id: str
    path: Path
    kind: str
    title: str
    device: str
    instance: str
    created: datetime
    tags: list[str] = field(default_factory=list)
    links: list[str] = field(default_factory=list)
    body: str = ""


def hub_home() -> Path:
    """The per-device hub folder: HUB_HOME env var, else ~/.agent-hub."""
    env = os.environ.get("HUB_HOME")
    return Path(env) if env else Path.home() / ".agent-hub"


def sanitize_name(value: str) -> str:
    """Lowercase and reduce to [a-z0-9-] (runs of other characters become one '-'). Raises if empty."""
    clean = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    if not clean:
        raise ValueError(f"name has no usable characters: {value!r}")
    return clean


def device_name() -> str:
    """This device's name: HUB_HOME/config.yml `node:`, else the hostname; sanitized to [a-z0-9-]."""
    cfg = hub_home() / "config.yml"
    if cfg.is_file():
        data = yaml.safe_load(cfg.read_text(encoding="utf-8")) or {}
        if not isinstance(data, dict):
            raise ValueError(f"{cfg}: expected a mapping")
        if data.get("node"):
            return sanitize_name(str(data["node"]))
    return sanitize_name(socket.gethostname() or "device")


def _utc(when: datetime) -> datetime:
    """Aware UTC datetime; naive values are taken to be UTC already."""
    return when.replace(tzinfo=timezone.utc) if when.tzinfo is None else when.astimezone(timezone.utc)


def kind_dir(kind: str) -> str:
    """Folder name for an entry kind (journal → journal, note → notes, chat → chats)."""
    try:
        return KIND_DIRS[kind]
    except KeyError:
        raise ValueError(f"unknown entry kind {kind!r}; expected one of {sorted(KIND_DIRS)}") from None


def _one_line(text: str) -> str:
    return " ".join(text.split())


def write_entry(root: Path, *, kind: str, title: str, body: str, instance: str,
                device: str | None = None, tags: Iterable[str] = (), links: Iterable[str] = (),
                when: datetime | None = None) -> Entry:
    """Write a new entry file under `root` and return it. Never overwrites an existing file.

    Scans title, tags, links and body for secrets first and raises SecretFound (nothing written).
    The title is collapsed to one line; the body is stored with LF line endings and one trailing newline,
    so the returned Entry equals read_entry(entry.path).
    """
    sub = kind_dir(kind)
    title = _one_line(title)
    if not title:
        raise ValueError("entry title is empty")
    body = body.replace("\r\n", "\n").rstrip("\n") + "\n"
    tags = [_one_line(str(t)) for t in tags if str(t).strip()]
    links = [_one_line(str(link)) for link in links if str(link).strip()]
    findings = scan_secrets("\n".join([title, *tags, *links, body]))
    if findings:
        raise SecretFound(findings)

    device = sanitize_name(device) if device is not None else device_name()
    instance = sanitize_name(instance)
    created = _utc(when) if when is not None else datetime.now(timezone.utc)
    created = created.replace(microsecond=created.microsecond // 1000 * 1000)  # ULIDs hold milliseconds
    ts_ms = (created - _EPOCH) // timedelta(milliseconds=1)
    folder = Path(root) / sub / created.strftime("%Y-%m-%d")
    folder.mkdir(parents=True, exist_ok=True)

    while True:
        ulid = new_ulid(ts_ms)
        path = folder / f"{device}-{instance}-{ulid}.md"
        entry = Entry(id=ulid, path=path, kind=kind, title=title, device=device, instance=instance,
                      created=created, tags=tags, links=links, body=body)
        content = _render(entry)
        fd, tmp_name = tempfile.mkstemp(dir=folder, prefix=".tmp-", suffix=".md")
        tmp = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
                f.write(content)
            try:
                os.link(tmp, path)  # atomic create: fails if the name exists
            except FileExistsError:
                continue  # the next ULID for the same millisecond is strictly greater
            except OSError:
                try:
                    with path.open("x", encoding="utf-8", newline="\n") as f:  # no hard links here
                        f.write(content)
                except FileExistsError:
                    continue
        finally:
            tmp.unlink(missing_ok=True)
        return entry


def _render(e: Entry) -> str:
    meta = {
        "id": e.id,
        "kind": e.kind,
        "title": e.title,
        "device": e.device,
        "instance": e.instance,
        "created": e.created.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        "tags": e.tags,
        "links": e.links,
    }
    front = yaml.safe_dump(meta, sort_keys=False, allow_unicode=True, default_flow_style=None, width=10_000)
    return f"---\n{front}---\n{e.body}"


def read_entry(path: Path) -> Entry:
    """Parse an entry file written by write_entry. Raises ValueError if its frontmatter is missing or bad."""
    path = Path(path)
    text = path.read_text(encoding="utf-8").replace("\r\n", "\n")
    m = _FRONTMATTER.match(text)
    if not m:
        raise ValueError(f"{path}: no YAML frontmatter")
    try:
        meta = yaml.safe_load(m.group(1))
    except yaml.YAMLError as e:
        raise ValueError(f"{path}: bad frontmatter: {e}") from None
    if not isinstance(meta, dict):
        raise ValueError(f"{path}: frontmatter is not a mapping")
    missing = [k for k in ("id", "kind", "title", "created") if k not in meta]
    if missing:
        raise ValueError(f"{path}: frontmatter missing {missing}")
    created = meta["created"]
    if isinstance(created, str):
        try:
            created = datetime.fromisoformat(created.replace("Z", "+00:00"))
        except ValueError:
            raise ValueError(f"{path}: bad created timestamp {created!r}") from None
    if not isinstance(created, datetime):
        raise ValueError(f"{path}: bad created timestamp {created!r}")
    return Entry(
        id=str(meta["id"]), path=path, kind=str(meta["kind"]), title=str(meta["title"]),
        device=str(meta.get("device", "")), instance=str(meta.get("instance", "")), created=_utc(created),
        tags=[str(t) for t in meta.get("tags") or []], links=[str(x) for x in meta.get("links") or []],
        body=text[m.end():],
    )


def list_entries(root: Path, kind: str | None = None, since: datetime | None = None) -> list[Entry]:
    """Entries under `root` (one kind, or all), optionally created at/after `since`; newest first."""
    kinds = [kind] if kind is not None else list(KIND_DIRS)
    since_utc = _utc(since) if since is not None else None
    out: list[Entry] = []
    for k in kinds:
        base = Path(root) / kind_dir(k)
        if not base.is_dir():
            continue
        for p in base.glob("*/*.md"):
            try:
                e = read_entry(p)
            except (OSError, ValueError) as exc:
                logger.warning("skipping unreadable or malformed entry %s: %s", p, exc)
                continue
            if since_utc is None or e.created >= since_utc:
                out.append(e)
    out.sort(key=lambda e: (e.created, e.id), reverse=True)
    return out
