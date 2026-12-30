"""CLI: `hub log` and `hub sync`."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .derived import rebuild_index
from .entries import KIND_DIRS, write_entry
from .outbox import Outbox, find_repo
from .secrets import SecretFound


def cmd_log(a: argparse.Namespace) -> int:
    """Write one entry under --root, refresh its index and queue both for the next sync."""
    root = Path(a.root)
    if not root.is_dir():
        print(f"error: {root} does not exist (is this a hub project?)", file=sys.stderr)
        return 1
    title = a.title or (a.text.strip().splitlines() or [""])[0][:80]
    if not title:
        print("error: empty entry", file=sys.stderr)
        return 1
    try:
        entry = write_entry(root, kind=a.kind, title=title, body=a.text, instance="cli")
    except SecretFound as e:
        print(f"refused: {e}", file=sys.stderr)
        return 1
    index = rebuild_index(root, a.kind)
    print(f"wrote: {entry.path}")
    repo = find_repo(root)
    if repo is not None:
        Outbox(repo).enqueue([entry.path, index], f"hub: {a.kind}: {entry.title}")
        print("queued for sync")
    return 0


def cmd_sync(a: argparse.Namespace) -> int:
    """Run one outbox sync for the repo containing --repo."""
    repo = find_repo(Path(a.repo))
    if repo is None:
        print(f"error: {a.repo} is not inside a git repo", file=sys.stderr)
        return 1
    r = Outbox(repo).sync(push=not a.no_push)
    print(f"committed {r.committed} job(s), {'pushed' if r.pushed else 'not pushed'}")
    for b in r.blocked:
        print(f"blocked: {b}", file=sys.stderr)
    if r.error:
        print(f"error: {r.error}", file=sys.stderr)
    return 1 if r.error or r.blocked else 0


def register(subparsers: argparse._SubParsersAction) -> None:
    """Add the `log` and `sync` subcommands."""
    lg = subparsers.add_parser("log", help="write a journal entry or note (queued for sync)")
    lg.add_argument("text")
    lg.add_argument("--root", default=".hub", help="project .hub/ or group folder (default: .hub)")
    lg.add_argument("--kind", default="journal", choices=sorted(KIND_DIRS))
    lg.add_argument("--title", help="default: first line of the text")
    lg.set_defaults(fn=cmd_log)

    sy = subparsers.add_parser("sync", help="commit queued hub writes and push them")
    sy.add_argument("--repo", default=".", help="any path inside the repo (default: .)")
    sy.add_argument("--no-push", action="store_true", help="commit locally only")
    sy.set_defaults(fn=cmd_sync)
