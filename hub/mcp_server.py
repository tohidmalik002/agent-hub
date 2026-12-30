"""Agent → hub MCP server (task 6): context brief, recent updates, journal search and notes over stdio."""
from __future__ import annotations

import argparse
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from .context import build_layers, render
from .hubwrite import SecretFound, list_entries, rebuild_index, write_entry
from .worker import find_project_root

DEFAULT_BUDGET = 10_000
UPDATES_SINCE_HOURS = 24
DETAIL_LEVELS = ("index", "summary", "full")
SUMMARY_LINES = 3
TITLE_MAX_CHARS = 80


def _hub_home() -> Path:
    """Per-device hub folder: HUB_HOME env var, else ~/.agent-hub."""
    env = os.environ.get("HUB_HOME")
    return Path(env) if env else Path.home() / ".agent-hub"


def _groups_root() -> Path | None:
    """Default groups repo (HUB_HOME/groups) if it exists."""
    root = _hub_home() / "groups"
    return root if root.is_dir() else None


def project_root() -> Path | None:
    """Project root from HUB_PROJECT, else the nearest ancestor of cwd containing `.hub/`."""
    env = os.environ.get("HUB_PROJECT", "").strip()
    if env:
        return Path(env).expanduser().resolve()
    return find_project_root(Path.cwd())


def _require_project() -> tuple[Path, Path]:
    """Return (project root, its .hub directory), or raise ToolError outside a hub project."""
    project = project_root()
    if project is None:
        raise ToolError("not inside a hub project (no .hub/ folder found); set HUB_PROJECT to the project root")
    return project, project / ".hub"


def _instance_name() -> str:
    """MCP instance id written into entries: HUB_INSTANCE env var, default `mcp`."""
    return os.environ.get("HUB_INSTANCE", "").strip() or "mcp"


def _parse_iso(value: str) -> datetime:
    """Parse an ISO-8601 timestamp into aware UTC; naive values are taken as UTC."""
    text = value.strip()
    if not text:
        raise ValueError("empty timestamp")
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        raise ValueError(f"expected an ISO-8601 time, got {value!r}") from None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _summary(body: str, lines: int = SUMMARY_LINES) -> str:
    """First `lines` non-trailing-whitespace lines of an entry body."""
    return "\n".join(line.rstrip() for line in body.strip().splitlines()[:lines])


def _relative_path(path: Path, project: Path) -> str:
    """Project-relative POSIX path for an entry file (never an absolute local path)."""
    try:
        return path.relative_to(project).as_posix()
    except ValueError:
        return path.name


def _base_dict(entry, project: Path) -> dict:
    """Common dict fields for an entry returned by a tool."""
    return {
        "id": entry.id,
        "kind": entry.kind,
        "title": entry.title,
        "created": entry.created.isoformat().replace("+00:00", "Z"),
        "path": _relative_path(entry.path, project),
    }


def get_brief(group: str | None = None, persona: str | None = None, task: str | None = None,
              budget: int = DEFAULT_BUDGET) -> str:
    """Return the layered context brief for this project (global, group, project, persona, task).

    `group` is a path inside the groups repo (HUB_HOME/groups), `persona` a name from personas/,
    `task` the current task text and `budget` the max characters of the rendered brief.
    """
    try:
        layers = build_layers(project=project_root(), groups_root=_groups_root(), group=group,
                              persona=persona, task=task)
        return render(layers, budget)
    except ValueError as e:  # ContextError, PersonaError, bad budget
        raise ToolError(str(e)) from None


def get_updates(since: str | None = None, limit: int = 20) -> list[dict]:
    """Return recent journal entries and notes, newest first.

    `since` is an ISO-8601 time (default: the last 24 hours); `limit` caps the number of entries.
    Each item has id, kind, title, created, path and summary (the first 3 lines of the body).
    """
    project, root = _require_project()
    if since is None:
        since_dt = datetime.now(timezone.utc) - timedelta(hours=UPDATES_SINCE_HOURS)
    else:
        try:
            since_dt = _parse_iso(since)
        except ValueError as e:
            raise ToolError(f"invalid since timestamp: {e}") from None
    if limit <= 0:
        return []
    entries = []
    for kind in ("journal", "note"):
        entries.extend(list_entries(root, kind, since=since_dt))
    entries.sort(key=lambda e: (e.created, e.id), reverse=True)
    out = []
    for e in entries[:limit]:
        item = _base_dict(e, project)
        item["summary"] = _summary(e.body)
        out.append(item)
    return out


def search_journal(query: str, detail: Literal["index", "summary", "full"] = "index",
                   limit: int = 10) -> list[dict]:
    """Search project journal entries and notes for all terms in `query` (case-insensitive).

    Entries matching in titles/tags rank before body-only matches; `detail` selects how much
    body text each hit carries: "index" (metadata and tags), "summary" (first 3 lines) or
    "full" (whole body). `limit` caps the number of hits.
    """
    if detail not in DETAIL_LEVELS:
        raise ToolError(f"detail must be one of {', '.join(DETAIL_LEVELS)}; got {detail!r}")
    terms = query.lower().split()
    if not terms:
        raise ToolError("query is empty")
    project, root = _require_project()
    if limit <= 0:
        return []
    entries = list_entries(root, "journal") + list_entries(root, "note")
    entries.sort(key=lambda e: (e.created, e.id), reverse=True)
    preferred, rest = [], []
    for e in entries:
        meta = f"{e.title}\n{' '.join(e.tags)}".lower()
        combined = f"{meta}\n{e.body.lower()}"
        if not all(term in combined for term in terms):
            continue
        (preferred if all(term in meta for term in terms) else rest).append(e)
    results = []
    for e in (preferred + rest)[:limit]:
        item = _base_dict(e, project)
        item["tags"] = e.tags
        if detail == "summary":
            item["summary"] = _summary(e.body)
        elif detail == "full":
            item["body"] = e.body.rstrip("\n")
        results.append(item)
    return results


def log_note(text: str, title: str | None = None, tags: list[str] | None = None) -> dict:
    """Write a note to the project's .hub/notes and refresh the notes index.

    `title` defaults to the first line of `text` (at most 80 characters); `tags` are optional.
    Raises a tool error (naming only the finding kinds) if the note looks like it contains a secret.
    """
    project, root = _require_project()
    if not text.strip():
        raise ToolError("note text is empty")
    if title is None:
        first = next((line.strip() for line in text.splitlines() if line.strip()), "")
        title = first[:TITLE_MAX_CHARS]
    try:
        entry = write_entry(root, kind="note", title=title, body=text, instance=_instance_name(),
                            tags=tags or [])
    except SecretFound as e:
        kinds = ", ".join(sorted({f.kind for f in e.findings}))
        raise ToolError(f"note refused: possible secret(s) detected ({kinds}); remove them and retry") from None
    except ValueError as e:
        raise ToolError(str(e)) from None
    rebuild_index(root, "note")
    item = _base_dict(entry, project)
    item["tags"] = entry.tags
    return item


def create_server() -> MCPServer:
    """Build the `hub` MCP server with the four task tools registered."""
    server = MCPServer("hub")
    server.add_tool(get_brief)
    server.add_tool(get_updates)
    server.add_tool(search_journal)
    server.add_tool(log_note)
    return server


def cmd_mcp(a: argparse.Namespace) -> int:
    """Run the hub MCP server over stdio."""
    create_server().run("stdio")
    return 0


def register(subparsers: argparse._SubParsersAction) -> None:
    """Add the `hub mcp` subcommand."""
    p = subparsers.add_parser("mcp", help="run the hub MCP server over stdio")
    p.set_defaults(fn=cmd_mcp)
