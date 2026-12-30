#!/usr/bin/env python3
"""Regenerate the Claude Code and OpenCode plugin folders from their sources in this repo.

Usage:
    python scripts/build-plugin.py [--out DIR]

Writes ``<out>/claude`` and ``<out>/opencode`` (default ``<repo>/plugin``). The source of truth stays
``hooks/``, ``skills/`` and ``.claude/agents/``; this script only copies and wraps them, so the packaged
plugins cannot drift from what the harnesses run.
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent

CLAUDE_SKILLS = ("new-project", "adopt")
CLAUDE_AGENTS = ROOT / ".claude" / "agents"
# Claude Code runs hook commands through bash (Git Bash on Windows), so the .sh wrapper covers every OS.
# Running the .cmd as well would capture each session twice.
CLAUDE_HOOKS = (ROOT / "hooks" / "claude-session-end.sh",)
# The interpreter that has `hub` installed: set HUB_PYTHON (e.g. the hub's .venv python); else `python`.
PY = "${HUB_PYTHON:-python}"
OPENCODE_HOOK = ROOT / "hooks" / "opencode" / "hub-capture.ts"

PLUGIN_JSON: dict[str, Any] = {
    "name": "hub",
    "version": "0.0.1",
    "description": "Agent Hub: shared context, session journal and coordination for AI coding agents.",
}

HOOKS_JSON: dict[str, Any] = {
    "description": (
        "Agent Hub: inject project context at session start and queue the session for the journal at session end."
    ),
    "hooks": {
        "SessionStart": [
            {
                "hooks": [
                    {
                        "type": "command",
                        "command": f'"{PY}" -m hub context --format claude-hook',
                    }
                ]
            }
        ],
        "SessionEnd": [
            {
                "hooks": [
                    {
                        "type": "command",
                        "command": '"${CLAUDE_PLUGIN_ROOT}/hooks/claude-session-end.sh"',
                    },
                ]
            }
        ],
    },
}

MCP_JSON: dict[str, Any] = {
    "mcpServers": {
        "hub": {
            "command": PY,  # Claude Code expands ${VAR:-default} in .mcp.json
            "args": ["-m", "hub", "mcp"],
        }
    }
}

OPENCODE_JSON: dict[str, Any] = {
    "$schema": "https://opencode.ai/config.json",
    "mcp": {
        "hub": {
            "type": "local",
            "command": ["{env:HUB_PYTHON}", "-m", "hub", "mcp"],  # OpenCode substitutes {env:VAR}
            "enabled": True,
        }
    },
}


def _write_json(path: Path, data: Any) -> None:
    """Write deterministic, UTF-8, LF JSON."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")


def _copy(source: Path, target: Path) -> None:
    """Copy one source file verbatim, preserving bytes and mode."""
    if not source.is_file():
        raise FileNotFoundError(f"missing plugin source: {source}")
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, target)
    shutil.copymode(source, target)


def _copy_tree(source: Path, target: Path) -> None:
    """Copy a directory tree file by file (no symlinks or metadata surprises)."""
    if not source.is_dir():
        raise FileNotFoundError(f"missing plugin source directory: {source}")
    for path in sorted(source.rglob("*")):
        if path.is_file():
            _copy(path, target / path.relative_to(source))


def _check_sources() -> None:
    """Fail before touching existing output if any source is missing."""
    missing = [str(p) for p in CLAUDE_HOOKS if not p.is_file()]
    missing += [str(ROOT / "skills" / name) for name in CLAUDE_SKILLS if not (ROOT / "skills" / name).is_dir()]
    if not CLAUDE_AGENTS.is_dir() or not any(CLAUDE_AGENTS.glob("*.md")):
        missing.append(str(CLAUDE_AGENTS))
    if not OPENCODE_HOOK.is_file():
        missing.append(str(OPENCODE_HOOK))
    if missing:
        raise FileNotFoundError("missing plugin source(s): " + ", ".join(missing))


def build_claude(out: Path) -> None:
    """Build the Claude Code plugin under ``out/claude``."""
    target = out / "claude"
    if target.exists():
        shutil.rmtree(target)
    _write_json(target / ".claude-plugin" / "plugin.json", PLUGIN_JSON)
    _write_json(target / "hooks" / "hooks.json", HOOKS_JSON)
    _write_json(target / ".mcp.json", MCP_JSON)
    for hook in CLAUDE_HOOKS:
        _copy(hook, target / "hooks" / hook.name)
    for skill in CLAUDE_SKILLS:
        _copy_tree(ROOT / "skills" / skill, target / "skills" / skill)
    for agent in sorted(CLAUDE_AGENTS.glob("*.md")):
        _copy(agent, target / "agents" / agent.name)


def build_opencode(out: Path) -> None:
    """Build the OpenCode plugin under ``out/opencode``."""
    target = out / "opencode"
    if target.exists():
        shutil.rmtree(target)
    _write_json(target / "opencode.json", OPENCODE_JSON)
    _copy(OPENCODE_HOOK, target / "hub-capture.ts")


def build(out: Path) -> None:
    """Regenerate both plugin folders under ``out``."""
    _check_sources()
    out.mkdir(parents=True, exist_ok=True)
    build_claude(out)
    build_opencode(out)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Regenerate plugin/claude and plugin/opencode from their sources.")
    parser.add_argument("--out", type=Path, default=ROOT / "plugin", help="output directory (default: plugin/)")
    args = parser.parse_args(argv)
    try:
        build(args.out.resolve())
    except (OSError, ValueError) as exc:
        print(f"build-plugin: {exc}", file=sys.stderr)
        return 1
    print(f"built plugins in {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
