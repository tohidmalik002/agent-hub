"""Persona templates: personas/<name>.md = YAML frontmatter + prompt body, our fields under `hub:`."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

PERSONAS_DIR = Path(__file__).resolve().parent.parent / "personas"

# Hub tool names. Harness-specific names are mapped by the exporter.
KNOWN_TOOLS = {"read", "edit", "bash", "web", "route", "summon"}
_NAME = re.compile(r"^[a-z][a-z0-9-]*$")
_FRONTMATTER = re.compile(r"\A---\r?\n(.*?)\r?\n---\r?\n?(.*)\Z", re.S)


class PersonaError(ValueError):
    pass


# Friendly names shown in Discord and used in @mentions/hand-offs. The slug (file name) stays the id
# everywhere else (config, routes, head.yml), and both spellings are accepted wherever a persona is named.
DISPLAY_NAMES = {
    "operator": "Guide",
    "pm": "Chief",
    "tech-lead": "Architect",
    "coder": "Worker",
    "tester": "Hunter",
    "reviewer": "Judge",
    "researcher": "Scout",
}
_ALIASES = {v.lower(): k for k, v in DISPLAY_NAMES.items()}


def canonical(name: str) -> str:
    """Persona slug for a slug or friendly name (``"Worker"``/``"@worker"`` -> ``"coder"``); lowercased."""
    n = (name or "").strip().lstrip("@").strip().lower()
    return _ALIASES.get(n, n)


def display(slug: str) -> str:
    """Friendly name for a persona slug (``"coder"`` -> ``"Worker"``); unknown names come back as given."""
    return DISPLAY_NAMES.get((slug or "").lower(), slug)


@dataclass
class Persona:
    name: str                      # slug, matches the file name
    title: str
    description: str
    prompt: str
    needs: list[str]
    escalate: list[str]
    tools: list[str]
    paths_write: list[str] = field(default_factory=list)
    paths_deny: list[str] = field(default_factory=list)
    bash_allow: list[str] = field(default_factory=list)
    handoffs: list[str] = field(default_factory=list)
    done_criteria: str = ""
    reviewer_diversity: bool = False
    hop_cap: int | None = None
    budget: dict | None = None     # optional; unset = unlimited
    path: Path | None = None

    @property
    def writes(self) -> bool:
        return "edit" in self.tools and bool(self.paths_write)


def parse(text: str, path: Path | None = None) -> Persona:
    where = str(path) if path else "<persona>"
    m = _FRONTMATTER.match(text)
    if not m:
        raise PersonaError(f"{where}: missing --- frontmatter ---")
    meta = yaml.safe_load(m.group(1)) or {}
    body = m.group(2).strip()
    hub = meta.get("hub") or {}
    for key in ("name", "description"):
        if not meta.get(key):
            raise PersonaError(f"{where}: missing '{key}'")
    name = meta["name"]
    if not _NAME.match(name):
        raise PersonaError(f"{where}: name '{name}' must be lowercase-hyphen")
    if path and path.stem != name:
        raise PersonaError(f"{where}: name '{name}' must match file name '{path.stem}'")
    if not body:
        raise PersonaError(f"{where}: empty prompt body")
    if "model" in hub or "model" in meta:
        raise PersonaError(f"{where}: personas name capabilities (needs), never models")
    tools = list(hub.get("tools", []))
    bad = set(tools) - KNOWN_TOOLS
    if bad:
        raise PersonaError(f"{where}: unknown tools {sorted(bad)}")
    needs = list(hub.get("needs", []))
    if not needs:
        raise PersonaError(f"{where}: hub.needs is required")
    return Persona(
        name=name,
        title=meta.get("title", name),
        description=" ".join(str(meta["description"]).split()),
        prompt=body,
        needs=needs,
        escalate=list(hub.get("escalate", needs)),
        tools=tools,
        paths_write=list(hub.get("paths_write", [])),
        paths_deny=list(hub.get("paths_deny", [])),
        bash_allow=list(hub.get("bash_allow", [])),
        handoffs=list(hub.get("handoffs", [])),
        done_criteria=str(hub.get("done_criteria", "")),
        reviewer_diversity=bool(hub.get("reviewer_diversity", False)),
        hop_cap=hub.get("hop_cap"),
        budget=hub.get("budget"),
        path=path,
    )


def shell_note(p: Persona) -> str:
    """The shell rule for a persona's prompt: one command per call, so the allow-list can match it."""
    if "bash" not in p.tools:
        return ""
    allowed = ", ".join(f"`{pat}`" for pat in p.bash_allow) or "nothing"
    return ("Shell: run ONE command per shell call (no `;`, `&&`, `|` or `$(...)`). Pre-approved: "
            f"{allowed}. Anything else may wait for the owner's approval, so split work into single commands. "
            "Read and search files with your read/grep tools, not the shell; `>` redirects always ask.")


def load(path: Path) -> Persona:
    return parse(path.read_text(encoding="utf-8"), path)


def load_all(directory: Path | None = None) -> dict[str, Persona]:
    directory = directory or PERSONAS_DIR
    personas = {p.stem: load(p) for p in sorted(directory.glob("*.md"))}
    for p in personas.values():
        missing = [h for h in p.handoffs if h not in personas]
        if missing:
            raise PersonaError(f"{p.path}: handoffs to unknown personas {missing}")
        if "bash" not in p.tools and p.bash_allow:
            raise PersonaError(f"{p.path}: bash_allow without the bash tool")
    return personas
