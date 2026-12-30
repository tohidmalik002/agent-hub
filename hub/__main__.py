"""CLI: python -m hub <command>.

Modules are imported lazily: `hub capture` runs inside a SessionEnd hook with a 1.5 s budget, so it must not
pay for yaml/catalog/MarkItDown imports it doesn't use.
"""
from __future__ import annotations

import argparse
import importlib
import sys
from pathlib import Path

# Each module exposes register(subparsers). Order = order in --help.
MODULES = ["hub.hubwrite", "hub.context", "hub.scaffold", "hub.ingest", "hub.capture", "hub.worker", "hub.mcp_server", "hub.discord_bot", "hub.head.daemon", "hub.web.app"]
# Commands that load only their own module (hot paths).
FAST = {"capture": "hub.capture", "mcp": "hub.mcp_server"}


def cmd_export(a: argparse.Namespace) -> int:
    from . import catalog as catalog_mod, export as export_mod, personas as personas_mod

    personas = personas_mod.load_all(Path(a.personas) if a.personas else None)
    cat = catalog_mod.Catalog.load(Path(a.models) if a.models else None)
    changed = export_mod.export(personas, cat, Path(a.out), check=a.check)
    for f in changed:
        print(("stale: " if a.check else "wrote: ") + str(f))
    if a.check and changed:
        return 1
    print(f"{len(personas)} personas, {len(changed)} file(s) {'stale' if a.check else 'written'}")
    return 0


def cmd_route(a: argparse.Namespace) -> int:
    from . import catalog as catalog_mod

    cat = catalog_mod.Catalog.load(Path(a.models) if a.models else None)
    try:
        r = cat.select(a.needs, harness=a.harness, model=a.model, exclude_families=a.exclude_family or [])
    except catalog_mod.NoRoute as e:
        print(e, file=sys.stderr)
        return 1
    print(r.id)
    return 0


def _register_core(sub: argparse._SubParsersAction) -> None:
    e = sub.add_parser("export", help="render personas into .claude/agents and .opencode/agents")
    e.add_argument("--out", default=".", help="project root to write into")
    e.add_argument("--personas", help="personas dir (default: this repo's personas/)")
    e.add_argument("--models", help="models.yml (default: config/models.yml)")
    e.add_argument("--check", action="store_true", help="write nothing; exit 1 if files are stale")
    e.set_defaults(fn=cmd_export)

    r = sub.add_parser("route", help="show which route fits some needs")
    r.add_argument("needs", nargs="*")
    r.add_argument("--harness")
    r.add_argument("--model")
    r.add_argument("--exclude-family", action="append")
    r.add_argument("--models")
    r.set_defaults(fn=cmd_route)


def build_parser(argv: list[str]) -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="hub")
    sub = ap.add_subparsers(dest="cmd", required=True)
    first = argv[0] if argv else None
    if first in FAST:
        importlib.import_module(FAST[first]).register(sub)
        return ap
    _register_core(sub)
    for name in MODULES:
        importlib.import_module(name).register(sub)
    return ap


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    # Windows consoles default to cp1252; our output uses "→", "·", "…". Never crash on printing.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    a = build_parser(argv).parse_args(argv)
    return a.fn(a)


if __name__ == "__main__":
    sys.exit(main())
