"""Layered context builder.

Layers run far → close: global → group chain → project → persona → task. Closer wins, so closer
layers are rendered last and trimmed last. The global AGENTS.md and group brief.md files can lock
rules with lines starting "LOCK:" (or "- LOCK:" / "* LOCK:"); locked rules are rendered first and
never trimmed. state.md files are written by agents and cannot lock rules.

Sibling groups are closed: only the ancestors of the requested group are read.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

from . import personas as personas_mod

GLOBAL_CHARS = 2_000
GROUP_CHARS = 4_000          # each of brief.md and state.md
STATE_LINES = 30             # every state.md, group or project
PROJECT_AGENTS_LINES = 100
DEFAULT_BUDGET = 10_000

RULES_TITLE = "Rules (locked)"
_PERSONA_NAME = re.compile(r"^[a-z][a-z0-9-]*$")
_LOCK_LINE = re.compile(r"^\s*(?:[-*]\s+)?LOCK:(.*)$")


class ContextError(ValueError):
    """The context cannot be built or rendered as asked (bad group path, locked rules over budget)."""


@dataclass
class Layer:
    """One context layer.

    `source` is a root-relative label for where the text came from ("groups/a/b/brief.md", "AGENTS.md",
    ".hub/state.md", "personas/coder.md", "task"), never an absolute path, so output is safe to share.
    `budget` is the per-layer char cap applied when built (0 = none).
    """

    name: str
    source: str
    text: str
    budget: int
    locked: list[str] = field(default_factory=list)


NAMES_NOTE = ("\n\nTeam names (either spelling works in `to:` and @mentions): "
              + ", ".join(f"{v} = {k}" for k, v in personas_mod.DISPLAY_NAMES.items()) + ".")


def _note(source: str) -> str:
    return f"… trimmed, see {source}"


def _strip_note(text: str, source: str) -> str:
    note = _note(source)
    if text == note:
        return ""
    return text[: -len(note) - 1] if text.endswith("\n" + note) else text


def _cut(text: str, max_chars: int, source: str) -> str:
    """Keep whole lines of `text` plus a trim note, total length <= max_chars ("" if even the note won't fit).

    A trim note already at the end of `text` is kept: text cut twice still says where the rest is.
    """
    body = _strip_note(text, source)
    if len(text) <= max_chars:
        return text
    note = _note(source)
    if len(note) > max_chars:
        return ""
    kept: list[str] = []
    size = len(note)
    for line in body.split("\n") if body else []:
        if size + len(line) + 1 > max_chars:
            break
        kept.append(line)
        size += len(line) + 1
    return "\n".join(kept + [note])


def _cap(text: str, source: str, *, max_chars: int = 0, max_lines: int = 0) -> str:
    """Apply a layer's line cap then char cap (0 = no cap); the trim note counts against both."""
    lines = text.split("\n")
    if max_lines and len(lines) > max_lines:
        text = "\n".join(lines[: max_lines - 1] + [_note(source)])
    if max_chars:
        text = _cut(text, max_chars, source)
    return text


def _warn(msg: str) -> None:
    print(f"hub context: warning: {msg}", file=sys.stderr)


def _read(path: Path, root: Path, label: str) -> str | None:
    """Text of `path` (BOM dropped, newlines normalised), or None if missing, unreadable or outside `root`.

    Unreadable files and files whose real location (after symlinks) leaves `root` are skipped with a
    one-line stderr warning, so one bad file never aborts the whole context.
    """
    if not path.is_file():
        return None
    real, base = path.resolve(), root.resolve()
    if base not in real.parents:
        _warn(f"skipped {label}: resolves outside its root")
        return None
    try:
        data = path.read_bytes()
    except OSError as e:
        _warn(f"skipped {label}: {e.__class__.__name__}")
        return None
    text = data.decode("utf-8-sig", errors="replace")
    return text.replace("\r\n", "\n").replace("\r", "\n").strip()


def _split_locks(text: str) -> tuple[str, list[str]]:
    """Move "LOCK: rule" lines (also "- LOCK:" / "* LOCK:" bullets) out of `text` into a rule list."""
    locked, rest = [], []
    for line in text.split("\n"):
        m = _LOCK_LINE.match(line)
        if m:
            if m.group(1).strip():
                locked.append(m.group(1).strip())
        else:
            rest.append(line)
    return "\n".join(rest).strip(), locked


def _file_layer(name: str, path: Path, root: Path, source: str, *, max_chars: int = 0, max_lines: int = 0,
                lockable: bool = False) -> Layer | None:
    text = _read(path, root, source)
    if text is None:
        return None
    locked: list[str] = []
    if lockable:
        # Locks are collected before any trimming, so a long file can never lose one.
        text, locked = _split_locks(text)
    text = _cap(text, source, max_chars=max_chars, max_lines=max_lines)
    if not text and not locked:
        return None
    return Layer(name=name, source=source, text=text, budget=max_chars, locked=locked)


def _group_chain(groups_root: Path, group: str) -> list[str]:
    """Validate `group` ("a/b/c") and return its ancestors top-down: ["a", "a/b", "a/b/c"]."""
    if not group or "\\" in group or ":" in group or group.startswith("/") or Path(group).is_absolute():
        raise ContextError(f"group must be a relative path like 'a/b' inside the groups root: {group!r}")
    parts = group.strip("/").split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise ContextError(f"group path may not contain empty, '.' or '..' parts: {group!r}")
    root = groups_root.resolve()
    target = (groups_root / Path(*parts)).resolve()
    if target != root and root not in target.parents:
        raise ContextError(f"group escapes the groups root: {group!r}")
    return ["/".join(parts[: i + 1]) for i in range(len(parts))]


def build_layers(*, project: Path | None, groups_root: Path | None = None, group: str | None = None,
                 persona: str | None = None, task: str | None = None) -> list[Layer]:
    """Collect context layers far → close. Missing files are skipped silently.

    Raises ContextError (a ValueError) for a group outside `groups_root` or given without one, and
    hub.personas.PersonaError (a ValueError) for an unknown or invalid persona.
    """
    layers: list[Layer] = []
    if group is not None and groups_root is None:
        raise ContextError("a group needs a groups root")
    if groups_root is not None:
        chain = _group_chain(groups_root, group) if group is not None else []
        g = _file_layer("Global", groups_root / "AGENTS.md", groups_root, "groups/AGENTS.md",
                        max_chars=GLOBAL_CHARS, lockable=True)
        layers += [g] if g else []
        for path in chain:
            folder = groups_root / Path(*path.split("/"))
            # state.md is written by agents, so it can never lock rules; only brief.md can.
            for fname, label, lines, lockable in (("brief.md", "brief", 0, True),
                                                  ("state.md", "state", STATE_LINES, False)):
                lay = _file_layer(f"Group {path}: {label}", folder / fname, groups_root, f"groups/{path}/{fname}",
                                  max_chars=GROUP_CHARS, max_lines=lines, lockable=lockable)
                layers += [lay] if lay else []
    if project is not None:
        for lay in (
            _file_layer("Project: AGENTS.md", project / "AGENTS.md", project, "AGENTS.md",
                        max_lines=PROJECT_AGENTS_LINES),
            _file_layer("Project: state", project / ".hub" / "state.md", project, ".hub/state.md",
                        max_lines=STATE_LINES),
        ):
            layers += [lay] if lay else []
    if persona is not None:
        layers.append(_persona_layer(persona))
    if task and task.strip():
        layers.append(Layer(name="Task", source="task", text=task.strip(), budget=0))
    return layers


def _persona_layer(name: str) -> Layer:
    if not _PERSONA_NAME.match(name):
        raise personas_mod.PersonaError(f"invalid persona name {name!r} (lowercase-hyphen slug expected)")
    directory = personas_mod.PERSONAS_DIR
    path = directory / f"{name}.md"
    if not path.is_file():
        known = sorted(p.stem for p in directory.glob("*.md"))
        raise personas_mod.PersonaError(f"unknown persona {name!r}; known: {', '.join(known) or 'none'}")
    text = _read(path, directory, f"personas/{name}.md")
    if text is None:
        raise personas_mod.PersonaError(f"persona {name!r} could not be read (see warning above)")
    p = personas_mod.parse(text, path)
    shell = f"\n\n{personas_mod.shell_note(p)}" if personas_mod.shell_note(p) else ""
    nick = personas_mod.display(p.name)
    intro = (f"In this hub you are called **{nick}** (the {p.title}). People and agents may name you either way.\n\n"
             if nick.lower() != p.name.lower() else "")
    return Layer(name=f"Persona: {nick} ({p.title})", source=f"personas/{name}.md",
                 text=intro + p.prompt + shell + HANDOFF_PROTOCOL + NAMES_NOTE,
                 budget=0)


# How agents talk to each other through the head (hub/messages.py validates; hub/head/daemon.py delivers).
HANDOFF_PROTOCOL = """

### Talking to other personas
To hand work to another persona, ask a question, or report, END your reply with one fenced block:
```hub
type: handoff          # handoff | question | done | failed | info | pr
task: <short-task-id>  # keep the same id for the whole chain
status: submitted      # submitted | working | input-required | completed | failed
from: <your persona>
to: <persona, e.g. coder, tester, reviewer, pm; or "you" for the owner>
refs: [branch:<name>]  # branches/files the receiver needs
needs: <what to do>            # handoff: needs + acceptance
acceptance: <how we know it's done>
```
Required fields: question → question, options (2+), default; done → evidence; failed → error, tried;
pr → branch, summary, tests. Quote any value containing ": ". At most 10 lines of plain text may follow
the block. One block per reply.
No block = your reply just goes to the owner. Work on your own branch and push it; hand off by branch name.
Never start subagents with your own tools: other personas get work only through a hub block."""


def _section(title: str, body: str) -> str:
    return f"## {title}\n{body}"


def render(layers: list[Layer], budget: int = DEFAULT_BUDGET) -> str:
    """Render layers as Markdown, locked rules first, closest layer last; len(result) <= budget.

    Over budget, the farthest layers are trimmed first at line boundaries (with a "… trimmed, see
    <source>" note); a layer with no room left is dropped. Locked rules are never trimmed: if they
    alone exceed the budget, ContextError is raised rather than silently losing a rule.
    """
    if budget < 0:
        raise ContextError(f"budget must be >= 0, got {budget}")
    rules: list[str] = []
    for layer in layers:
        rules += [r for r in layer.locked if r not in rules]
    head = [_section(RULES_TITLE, "\n".join(f"- {r}" for r in rules))] if rules else []
    fixed = "\n\n".join(head)
    if len(fixed) > budget:
        raise ContextError(f"locked rules need {len(fixed)} chars, over the budget of {budget}; "
                           "raise the budget or shorten the LOCK: lines")
    bodies = [[layer, layer.text] for layer in layers if layer.text]

    def assemble() -> str:
        return "\n\n".join(head + [_section(lay.name, body) for lay, body in bodies])

    out = assemble()
    i = 0
    while len(out) > budget and i < len(bodies):
        layer, body = bodies[i]
        target = len(body) - (len(out) - budget)
        trimmed = _cut(body, target, layer.source) if target > 0 else ""
        if trimmed:
            bodies[i][1] = trimmed
            i += 1
        else:
            del bodies[i]
        out = assemble()
    return out


def claude_hook_output(text: str, event: str = "SessionStart") -> str:
    """JSON for a Claude Code hook that injects `text` as additional context."""
    return json.dumps({"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}})


def _default_groups_root() -> Path | None:
    home = Path(os.environ["HUB_HOME"]) if os.environ.get("HUB_HOME") else Path.home() / ".agent-hub"
    root = home / "groups"
    return root if root.is_dir() else None


def cmd_context(a: argparse.Namespace) -> int:
    """`hub context`: print the rendered context as text or as Claude hook JSON."""
    groups_root = Path(a.groups_root) if a.groups_root else _default_groups_root()
    try:
        layers = build_layers(project=Path(a.project), groups_root=groups_root, group=a.group,
                              persona=a.persona, task=a.task)
        text = render(layers, a.budget)
    except ValueError as e:
        print(f"hub context: {e}", file=sys.stderr)
        return 1
    out = claude_hook_output(text) if a.format == "claude-hook" else text
    sys.stdout.buffer.write((out + "\n").encode("utf-8"))
    sys.stdout.flush()
    return 0


def register(subparsers: argparse._SubParsersAction) -> None:
    """Add the `hub context` subcommand."""
    c = subparsers.add_parser("context", help="build layered context for an agent session")
    c.add_argument("--project", default=".", help="project root (default: .)")
    c.add_argument("--groups-root", help="groups repo (default: HUB_HOME/groups if it exists)")
    c.add_argument("--group", help="group path inside the groups root, e.g. a/b")
    c.add_argument("--persona", help="persona name from personas/, e.g. coder")
    c.add_argument("--task", help="current task text")
    c.add_argument("--budget", type=int, default=DEFAULT_BUDGET, help="max characters (default: 10000)")
    c.add_argument("--format", choices=("text", "claude-hook"), default="text")
    c.set_defaults(fn=cmd_context)
