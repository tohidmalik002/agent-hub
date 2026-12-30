"""New-project / adopt: give any repo the hub layout (AGENTS.md, CLAUDE.md, .hub/).

Everything here is additive: missing files are created, missing lines are appended to .gitignore and
.gitattributes, and nothing that exists is ever rewritten. Running it twice changes nothing.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Iterator
from urllib.parse import urlsplit, urlunsplit

import yaml

IMPORT_LINE = "@AGENTS.md"
HUB_DIRS = ("journal", "decisions", "personas", "inbox")
GITIGNORE_LINES = (".hub/worktrees/", ".hub/cache/")
GITATTRIBUTES_LINES = (".hub/journal/** merge=union",)
APPEND_MARKER = "# agent-hub"
PROTECTED_PATHS = [".env", "credentials*"]
DEFAULT_PERSONAS = ["PM", "Coder", "Tester", "Reviewer"]
NPM_PLACEHOLDER_TEST = 'echo "Error: no test specified" && exit 1'
LOCK_TIMEOUT_S = 5.0


@dataclass
class Detected:
    name: str
    stack: list[str]
    test_cmd: str | None


class NoRemote(ValueError):
    """The project has no `origin` remote, so it can't be keyed in projects.yml."""


@dataclass
class _Change:
    path: Path
    action: str          # "create" (new file) or "append" (lines added to an existing file)
    data: bytes


# ---------------------------------------------------------------- detect

def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _python_uses_pytest(project: Path) -> bool:
    if (project / "pytest.ini").exists() or (project / "conftest.py").exists():
        return True
    if (project / "tests" / "conftest.py").exists():
        return True
    candidates = ["pyproject.toml", "setup.cfg", "setup.py", "tox.ini"]
    candidates += [p.name for p in project.glob("requirements*.txt")]
    return any("pytest" in _read_text(project / c) for c in candidates)


def _node_test_cmd(project: Path) -> str | None:
    try:
        data = json.loads((project / "package.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    scripts = data.get("scripts") if isinstance(data, dict) else None
    test = scripts.get("test") if isinstance(scripts, dict) else None
    if not isinstance(test, str) or not test.strip() or test.strip() == NPM_PLACEHOLDER_TEST:
        return None
    if (project / "pnpm-lock.yaml").exists():
        return "pnpm test"
    if (project / "yarn.lock").exists():
        return "yarn test"
    return "npm test"


def detect(project: Path) -> Detected:
    """Guess name, stack and test command from the marker files at the top of `project`.

    Only facts found on disk are reported: test_cmd is None unless a test runner is evidenced
    (pytest config/dependency, package.json scripts.test, or an ecosystem whose test command is built in).
    When several ecosystems are present, test_cmd comes from the first in the stack list.
    """
    project = Path(project)
    stack: list[str] = []
    tests: list[str | None] = []

    def add(name: str, cmd: str | None) -> None:
        if name not in stack:
            stack.append(name)
            tests.append(cmd)

    if (project / "pyproject.toml").exists() or (project / "setup.py").exists():
        add("python", "python -m pytest" if _python_uses_pytest(project) else None)
    if (project / "package.json").exists():
        add("node", _node_test_cmd(project))
    if (project / "go.mod").exists():
        add("go", "go test ./...")
    if (project / "Cargo.toml").exists():
        add("rust", "cargo test")
    if (project / "pom.xml").exists():
        add("java", "mvn test")
    elif (project / "build.gradle").exists() or (project / "build.gradle.kts").exists():
        add("java", "./gradlew test" if (project / "gradlew").exists() else "gradle test")
    if any(any(project.glob(g)) for g in ("*.sln", "*.csproj", "*/*.csproj", "*/*/*.csproj")):
        add("dotnet", "dotnet test")
    test_cmd = next((t for t in tests if t), None)
    return Detected(name=project.resolve().name, stack=stack, test_cmd=test_cmd)


# ---------------------------------------------------------------- templates

def _agents_md(project: Path, name: str, stack: list[str], test_cmd: str | None) -> str:
    stack_line = ", ".join(stack) if stack else "not detected yet"
    test_line = f"`{test_cmd}`" if test_cmd else "not set yet (add it to `.hub/project.yml` and here)"
    rows = [
        ("Current status, next steps", "`.hub/state.md`"),
        ("Project settings (stack, commands, protected paths)", "`.hub/project.yml`"),
        ("Why we chose X", "`.hub/decisions/`"),
        ("Session history", "`.hub/journal/`"),
    ]
    if (project / "README.md").exists():
        rows.insert(0, ("What this project is", "`README.md`"))
    if (project / "docs").is_dir():
        rows.append(("Detailed docs", "`docs/`"))
    lines = [
        f"# {name}",
        "",
        "_Purpose: not written yet. Ask the owner what this project is for, then replace this line._",
        "",
        "## Status",
        "Set up for agent-hub. Read `.hub/state.md` at the start of every session.",
        "",
        "## Stack",
        stack_line,
        "",
        "## Commands",
        f"- Test: {test_line}",
        "",
        "## Rules",
        "- Never commit `.env` or credentials; never send secrets to free models.",
        "- Don't edit protected paths (`.hub/project.yml: protected_paths`) without asking.",
        "- Keep this file under 100 lines; details go in `docs/`.",
        "",
        "## Where things are",
        "| Need | Read |",
        "|---|---|",
        *[f"| {need} | {where} |" for need, where in rows],
    ]
    return "\n".join(lines) + "\n"


def _project_yml(name: str, stack: list[str], test_cmd: str | None) -> str:
    data = {
        "name": name,
        "stack": list(stack),
        "commands": {"test": test_cmd},
        "protected_paths": PROTECTED_PATHS,
        "default_personas": DEFAULT_PERSONAS,
        "code_graph": "none",
    }
    return yaml.safe_dump(data, sort_keys=False, default_flow_style=None, allow_unicode=True)


def _state_md(adopt: bool) -> str:
    how = "adopted" if adopt else "created"
    return (
        f"# State (updated {date.today().isoformat()} by hub scaffold)\n\n"
        f"## Now\n- Project {how} for agent-hub; AGENTS.md still needs its purpose and rules.\n\n"
        "## Next\n- Answer the onboarding questions and fill AGENTS.md.\n\n"
        "## Blocked / needs you\n- Nothing yet.\n"
    )


# ---------------------------------------------------------------- planning

def _norm_ignore(line: str) -> str:
    return line.strip().lstrip("/").rstrip("/")


def _norm_attr(line: str) -> str:
    return " ".join(line.split())


def _append_change(path: Path, wanted: tuple[str, ...], norm) -> _Change | None:
    """Lines from `wanted` missing in `path`, as an append that keeps the file's own line endings.

    A dangling symlink is skipped (reported by notes()), never written through.
    """
    if _dangling(path):
        return None
    if not os.path.lexists(path):
        body = "\n".join((APPEND_MARKER, *wanted)) + "\n"
        return _Change(path, "create", body.encode("utf-8"))
    raw = path.read_bytes()
    text = raw.decode("utf-8-sig", errors="replace")
    have = {norm(line) for line in text.splitlines()}
    missing = [w for w in wanted if norm(w) not in have]
    if not missing:
        return None
    eol = "\r\n" if b"\r\n" in raw else "\n"
    lead = eol if raw and not raw.endswith(b"\n") else ""
    block = ([] if APPEND_MARKER in have else [APPEND_MARKER]) + missing
    return _Change(path, "append", (lead + eol.join(block) + eol).encode("utf-8"))


def _dangling(path: Path) -> bool:
    return os.path.lexists(path) and not path.exists()


def _claude_md_is_import(path: Path) -> bool:
    return _read_text(path).strip().lstrip("\ufeff") == IMPORT_LINE


def claude_md_note(project: Path) -> str | None:
    """A message if CLAUDE.md has its own content (left untouched by scaffold), else None."""
    project = Path(project)
    path = project / "CLAUDE.md"
    if not os.path.lexists(path) or _dangling(path):   # dangling links are reported by notes()
        return None
    if path.is_symlink() and path.resolve() == (project / "AGENTS.md").resolve():
        return None
    if _claude_md_is_import(path):
        return None
    imports = any(line.strip() == IMPORT_LINE for line in _read_text(path).splitlines())
    if imports:
        return "CLAUDE.md has its own content and already imports @AGENTS.md; left untouched."
    return ("CLAUDE.md has its own content; left untouched. It does not import AGENTS.md: add a line "
            "'@AGENTS.md' to it (or move its content into AGENTS.md) so Claude Code loads the shared instructions.")


def _plan(project: Path, name: str, stack: list[str], test_cmd: str | None, adopt: bool) -> list[_Change]:
    changes: list[_Change] = []

    def create(rel: str, text: str) -> None:
        path = project / rel
        if not os.path.lexists(path):
            changes.append(_Change(path, "create", text.encode("utf-8")))

    create("AGENTS.md", _agents_md(project, name, stack, test_cmd))
    create("CLAUDE.md", IMPORT_LINE + "\n")
    create(".hub/project.yml", _project_yml(name, stack, test_cmd))
    create(".hub/state.md", _state_md(adopt))
    for d in HUB_DIRS:
        folder = project / ".hub" / d
        if _dangling(folder) or (os.path.lexists(folder) and not folder.is_dir()):
            continue
        if not folder.is_dir() or not any(folder.iterdir()):
            create(f".hub/{d}/.gitkeep", "")
    for rel, wanted, norm in ((".gitignore", GITIGNORE_LINES, _norm_ignore),
                              (".gitattributes", GITATTRIBUTES_LINES, _norm_attr)):
        change = _append_change(project / rel, wanted, norm)
        if change:
            changes.append(change)
    return changes


def _resolve_inputs(project: Path, name: str | None, stack: list[str] | None,
                    test_cmd: str | None) -> tuple[str, list[str], str | None]:
    found = detect(project) if project.is_dir() else Detected(project.resolve().name, [], None)
    return (name or found.name,
            list(stack) if stack is not None else found.stack,
            found.test_cmd if test_cmd is None else (test_cmd.strip() or None))


def scaffold(project: Path, *, name: str | None = None, stack: list[str] | None = None,
             test_cmd: str | None = None, adopt: bool = False, dry_run: bool = False) -> list[Path]:
    """Add the hub layout to `project`, creating only what's missing. Returns created/changed paths.

    name/stack/test_cmd default to what detect() finds. adopt=False (new project) creates the folder if
    needed; adopt=True requires an existing folder. Existing files are never rewritten: .gitignore and
    .gitattributes only get missing lines appended, and a CLAUDE.md with its own content is left alone
    (see notes). dry_run=True writes nothing and returns what would change. test_cmd="" means "none".
    Files are written one by one: a failure mid-run leaves a partial scaffold, and rerunning is safe
    (it only adds what's still missing).
    """
    project = Path(project)
    if os.path.lexists(project) and not project.is_dir():
        raise NotADirectoryError(f"not a folder: {project}")
    if adopt and not project.is_dir():
        raise FileNotFoundError(f"cannot adopt {project}: folder does not exist")
    name, stack, test_cmd = _resolve_inputs(project, name, stack, test_cmd)
    changes = _plan(project, name, stack, test_cmd, adopt)
    if not dry_run:
        for c in changes:
            c.path.parent.mkdir(parents=True, exist_ok=True)
            mode = "ab" if c.action == "append" else "xb"   # "xb" never clobbers a file
            with open(c.path, mode) as fh:
                fh.write(c.data)
    return [c.path for c in changes]


# ---------------------------------------------------------------- projects.yml

def hub_home() -> Path:
    """HUB_HOME env var, else ~/.agent-hub."""
    env = os.environ.get("HUB_HOME")
    return Path(env) if env else Path.home() / ".agent-hub"


def _git(project: Path, *args: str) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(["git", "-C", str(project), *args], capture_output=True, text=True, timeout=30)
    except FileNotFoundError as e:
        raise RuntimeError("git is not installed or not on PATH") from e
    except subprocess.SubprocessError as e:   # includes TimeoutExpired
        raise RuntimeError(f"git {' '.join(args)} failed in {project}: {e}") from e


def _strip_credentials(url: str) -> str:
    """Drop user:password from http(s) URLs and the password from other scheme URLs.

    scp-style remotes (git@host:owner/repo) carry no secret and are returned as is.
    """
    if "://" not in url:
        return url
    parts = urlsplit(url)
    if "@" not in parts.netloc:
        return url
    userinfo, _, host = parts.netloc.rpartition("@")
    if parts.scheme in ("http", "https"):
        netloc = host
    else:
        netloc = f"{userinfo.split(':', 1)[0]}@{host}"
    return urlunsplit(parts._replace(netloc=netloc))


def _registry_key(project: Path) -> str:
    """`origin` URL (credentials stripped), plus "#<subpath>" when `project` is a subfolder of the repo."""
    res = _git(project, "remote", "get-url", "origin")
    url = res.stdout.strip()
    if res.returncode != 0 or not url:
        detail = res.stderr.strip() or "no output"
        raise NoRemote(f"{project}: no git remote 'origin' ({detail}); add one, then run `hub adopt` again")
    url = _strip_credentials(url)
    top = _git(project, "rev-parse", "--show-toplevel")
    if top.returncode == 0 and top.stdout.strip():
        try:
            sub = project.relative_to(Path(top.stdout.strip()).resolve()).as_posix()
        except ValueError:
            sub = "."
        if sub != ".":
            return f"{url}#{sub}"
    return url


@contextmanager
def _locked(path: Path) -> Iterator[None]:
    """Hold `<path>.lock` (created exclusively) for a read-modify-write; waits up to LOCK_TIMEOUT_S."""
    lock = path.with_name(path.name + ".lock")
    deadline = time.monotonic() + LOCK_TIMEOUT_S
    while True:
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            break
        except FileExistsError:
            if time.monotonic() > deadline:
                raise RuntimeError(f"{path} is locked by another process (delete {lock} if it is stale)")
            time.sleep(0.05)
    try:
        os.close(fd)
        yield
    finally:
        os.unlink(lock)


def register_project(project: Path) -> None:
    """Record `origin URL → local path` in HUB_HOME/projects.yml (the key other devices share).

    The key is the origin URL without credentials; a subfolder of a repo (monorepo) is keyed
    "<url>#<relative/subpath>". Raises NoRemote (a ValueError) if the folder isn't a git repo or has no
    `origin` remote; nothing is written then. RuntimeError if git fails or projects.yml stays locked.
    Re-registering is a no-op; a project that moved gets its path updated; other entries are kept.
    A projects.yml that isn't valid YAML or isn't a mapping raises ValueError and is never clobbered.
    """
    project = Path(project).resolve()
    key = _registry_key(project)
    path = hub_home() / "projects.yml"
    path.parent.mkdir(parents=True, exist_ok=True)
    with _locked(path):
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8")) if path.exists() else None
        except yaml.YAMLError as e:
            raise ValueError(f"{path} is not valid YAML; fix it by hand ({e})") from e
        data = {} if data is None else data
        if not isinstance(data, dict):
            raise ValueError(f"{path} is not a mapping of git remote → local path; fix it by hand")
        if data.get(key) == str(project):
            return
        data[key] = str(project)
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".projects-", suffix=".yml.tmp")
        try:
            with open(fd, "w", encoding="utf-8", newline="\n") as fh:
                yaml.safe_dump(data, fh, sort_keys=True, allow_unicode=True)
            os.replace(tmp, path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise


# ---------------------------------------------------------------- notes

def gitignore_note(project: Path) -> str | None:
    """A message if git ignores `.hub/state.md` in `project` (hub memory would not be committed), else None.

    The user's ignore rules are never edited. Not a git repo, or git unavailable → None.
    """
    try:
        res = _git(Path(project), "check-ignore", "-q", ".hub/state.md")
    except RuntimeError:
        return None
    if res.returncode != 0:   # 1 = not ignored, 128 = not a repo / error
        return None
    return (".hub/state.md is ignored by git, so the hub's project memory won't be committed or shared. "
            "Your ignore rules were left unchanged: un-ignore .hub/ (keep .hub/worktrees/ and .hub/cache/ ignored).")


def notes(project: Path) -> list[str]:
    """Things scaffold left alone that the user should know about."""
    project = Path(project)
    out = [n for n in (claude_md_note(project), gitignore_note(project)) if n]
    rels = ["AGENTS.md", "CLAUDE.md", ".gitignore", ".gitattributes", ".hub/project.yml", ".hub/state.md",
            *(f".hub/{d}" for d in HUB_DIRS)]
    out += [f"{r} is a broken symlink; left untouched" for r in rels if _dangling(project / r)]
    return out


# ---------------------------------------------------------------- CLI

def _run(project: Path, *, adopt: bool, dry_run: bool, name: str | None = None,
         stack: list[str] | None = None, test_cmd: str | None = None) -> int:
    """Scaffold, print what changed, then register the project (skipped with a note if it can't be)."""
    kw = dict(name=name, stack=stack, test_cmd=test_cmd, adopt=adopt)
    try:
        planned = scaffold(project, **kw, dry_run=True)
        existed = {p for p in planned if os.path.lexists(p)}
        paths = planned if dry_run else scaffold(project, **kw)
    except (OSError, ValueError) as e:
        print(f"error: {e}")
        return 1
    for p in paths:
        verb = "change" if p in existed else "create"
        print(f"{'would ' + verb if dry_run else verb + 'd'}: {p.relative_to(project).as_posix()}")
    if not paths:
        print("nothing to do: the hub layout is already in place")
    for note in notes(project):
        print(f"note: {note}")
    if dry_run:
        return 0
    try:
        register_project(project)
        print(f"registered in {hub_home() / 'projects.yml'}")
    except (OSError, RuntimeError, ValueError) as e:   # NoRemote is a ValueError
        print(f"not registered: {e}")
    return 0


def _cmd_new_project(a: argparse.Namespace) -> int:
    stack = [s.strip() for s in a.stack.split(",") if s.strip()] if a.stack is not None else None
    return _run(Path(a.path), adopt=False, dry_run=a.dry_run, name=a.name, stack=stack, test_cmd=a.test_cmd)


def _cmd_adopt(a: argparse.Namespace) -> int:
    return _run(Path(a.path), adopt=True, dry_run=a.dry_run)


def register(subparsers) -> None:
    """Add `hub new-project` and `hub adopt`."""
    n = subparsers.add_parser("new-project", help="create the hub layout for a new project")
    n.add_argument("path")
    n.add_argument("--name", help="project name (default: folder name)")
    n.add_argument("--stack", help="comma-separated, e.g. python,node (default: detected)")
    n.add_argument("--test-cmd", help="test command (default: detected)")
    n.add_argument("--dry-run", action="store_true", help="write nothing; show what would change")
    n.set_defaults(fn=_cmd_new_project)

    a = subparsers.add_parser("adopt", help="add the hub layout to an existing repo (never overwrites)")
    a.add_argument("path")
    a.add_argument("--dry-run", action="store_true", help="write nothing; show what would change")
    a.set_defaults(fn=_cmd_adopt)
