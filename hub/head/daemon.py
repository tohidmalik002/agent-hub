"""`hub head`: the head daemon. One asyncio process wiring Discord ↔ router ↔ instances ↔ db.

What it adds on top of the parts:
- Owner messages that no thread or live instance claims are routed in code (`router.route`): `@persona` → that
  persona (summoned on demand), anything else → the group's Operator (summoned on demand).
- Agent → agent messages (a hub message block whose `to` is a persona) are delivered by the head, guarded by the hop
  cap and loop detection; a tripped guard pauses the chain and tells the group's PM (or the owner).
- Groups map to project folders (`HUB_HOME/head.yml` `projects:`), so agents work in the project, not the groups repo.
- Missing Discord channels (`#needs-you`, group channels) are created on startup.

Config `HUB_HOME/head.yml` (all optional): `projects: {<group>: <path>}`, `serve: [<group>, ...]`, `hop_cap: 5`,
`idle_timeout: 900`, `harness: opencode`.

Many PCs, like a human team: every PC has its own git clone and runs `hub head` with the same bot, in the same
Discord server. `serve:` lists the groups (teams) this PC handles; it ignores the other groups' channels, which
another PC serves. Work moves between PCs through git branches; talk happens in Discord. No extra transport. The bot token comes from env `DISCORD_TOKEN`, or a `DISCORD_TOKEN=` line in `.env` next to the
hub checkout or in the current folder; it is never printed or logged.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable

import yaml

from .. import messages as messages_mod
from .. import personas as personas_mod
from ..db import Db, Instance
from .guards import Guards
from .router import Inbound, route

logger = logging.getLogger(__name__)

_MENTION = re.compile(r"(?<![\w@])@([a-z][a-z0-9-]{1,30})\b", re.I)
_ENV_KEY = "DISCORD_TOKEN"


def hub_home() -> Path:
    env = os.environ.get("HUB_HOME")
    return Path(env) if env else Path.home() / ".agent-hub"


@dataclass
class HeadConfig:
    projects: dict[str, Path] = field(default_factory=dict)
    serve: list[str] | None = None  # None = every group in discord.yml
    hop_cap: int = 5
    idle_timeout: float = 900.0
    harness: str = "opencode"
    auto: list[str] = field(default_factory=list)  # groups in auto mode (hub/head/automode.py)
    stall_after: float = 300.0  # task watchdog: idle seconds before a nudge, then again before "stuck"
    personas: dict[str, dict[str, str]] = field(default_factory=dict)  # persona -> {model, effort}
    # OpenCode agents always get a named model: left to itself OpenCode may pick any signed-in provider.
    default_model: str = "opencode-go/deepseek-v4.1-flash"


ALLOWED_HARNESSES = ("claude", "opencode")
OPENCODE_PROVIDERS = ("opencode-go/", "opencode/")  # OpenCode's own providers only: no OpenRouter or other paid APIs


def check_route(harness: str, model: str | None) -> None:
    """Refuse anything but Claude and OpenCode's own providers."""
    if harness not in ALLOWED_HARNESSES:
        raise ValueError(f"harness {harness!r} is not allowed; use one of {', '.join(ALLOWED_HARNESSES)}")
    if model and harness == "opencode" and not model.startswith(OPENCODE_PROVIDERS):
        raise ValueError(f"model {model!r} is not allowed on opencode; use an opencode-go/... model")


def load_head_config(path: Path | None = None) -> HeadConfig:
    """Read HUB_HOME/head.yml; a missing file gives the defaults."""
    p = path or hub_home() / "head.yml"
    if not p.is_file():
        return HeadConfig()
    raw = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        raise ValueError(f"{p.name}: expected a mapping")
    projects = {str(g): Path(str(v)).expanduser() for g, v in (raw.get("projects") or {}).items()}
    hop_cap = int(raw.get("hop_cap", 5))
    if hop_cap < 1:
        raise ValueError(f"{p.name}: hop_cap must be at least 1")
    personas_raw = raw.get("personas") or {}
    if not isinstance(personas_raw, dict) or not all(
            isinstance(v, dict) and all(isinstance(x, str) for x in v.values()) for v in personas_raw.values()):
        raise ValueError(f"{p.name}: personas must map a persona to {{model: ..., effort: ...}}")
    persona_opts = {personas_mod.canonical(str(k)): {str(a): str(b) for a, b in v.items() if a in ("model", "effort", "fallback", "harness")}
                    for k, v in personas_raw.items()}
    for persona, opts in persona_opts.items():
        harness = opts.get("harness", "opencode")
        try:
            check_route(harness, opts.get("model"))
            check_route("opencode", opts.get("fallback"))
        except ValueError as exc:
            raise ValueError(f"{p.name}: personas.{persona}: {exc}") from None
    auto = raw.get("auto") or []
    if not (isinstance(auto, list) and all(isinstance(g, str) for g in auto)):
        raise ValueError(f"{p.name}: auto must be a list of group names")
    serve = raw.get("serve")
    if serve is not None and not (isinstance(serve, list) and all(isinstance(g, str) for g in serve)):
        raise ValueError(f"{p.name}: serve must be a list of group names")
    default_model = str(raw.get("default_model") or HeadConfig.default_model)
    check_route("opencode", default_model)
    return HeadConfig(projects=projects, serve=serve, hop_cap=hop_cap, auto=list(auto),
                      stall_after=float(raw.get("stall_after", 300)), personas=persona_opts,
                      idle_timeout=float(raw.get("idle_timeout", 900)),
                      harness=str(raw.get("harness", "opencode")), default_model=default_model)


def auto_decider(db: Any, auto_groups: list[str], home: Path) -> Any:
    """The approval hook for auto mode: rules decide for agents whose group is in `auto_groups`."""
    from .automode import judge

    groups = set(auto_groups)

    async def decide(approval: Any) -> tuple[str | None, str] | None:
        inst = next((i for i in db.instances() if i.session_id and i.session_id == approval.session_id), None)
        if inst is None or inst.group not in groups:
            return None  # auto mode off for this agent: ask as usual
        verdict = judge(approval.tool, workdir=Path(inst.workdir), readable=[home])
        if not verdict.ok:
            return None, verdict.reason
        once = next((o.get("optionId") for o in approval.options
                     if isinstance(o, dict) and o.get("kind") == "allow_once"), None)
        return (once, verdict.reason) if once else (None, "no allow-once option offered")

    return decide


def project_test_allow(workdir: Path) -> tuple[str, ...]:
    """Allow-list patterns for running this project's own tests: `commands.test` from .hub/project.yml and,
    when the main checkout has a .venv, its python running pytest (a worktree has no .venv of its own)."""
    import yaml

    root = main_checkout(workdir)
    pats: list[str] = []
    try:
        meta = yaml.safe_load((root / ".hub" / "project.yml").read_text(encoding="utf-8")) or {}
        test = str(((meta.get("commands") or {}).get("test")) or "").strip()
    except (OSError, ValueError, AttributeError):
        test = ""
    if test and not any(ch in test for ch in ";&|>$`"):  # one plain command only
        pats += [f"{test}*", f"sh {test}*"]
    for exe in (root / ".venv" / "Scripts" / "python.exe", root / ".venv" / "bin" / "python"):
        if exe.is_file():
            base = exe.with_suffix("") if exe.suffix else exe
            pats += [f"{base.as_posix()} -m pytest*", f"{base} -m pytest*", f"{exe.as_posix()} -m pytest*"]
            break
    return tuple(dict.fromkeys(pats))


# ------------------------------------------------ new-project (config + service)


def _load_yaml_mapping(path: Path) -> dict[str, Any]:
    """Read a YAML mapping (missing/empty file -> {}); refuse non-mappings and bad YAML."""
    if not path.exists():
        return {}
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ValueError(f"{path} is not valid YAML: {exc}") from exc
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(f"{path} must be a YAML mapping")
    return dict(raw)


def _write_yaml_atomic(path: Path, data: dict[str, Any]) -> None:
    """Write ``data`` as YAML via a temp file + replace so a crash never truncates config.

    Hand-written comments and layout survive: when ``data`` differs from the file only by
    entries added to / removed from top-level block mappings or lists, just those lines change.
    """
    text = _edit_yaml_in_place(path, data)
    if text is None:
        text = yaml.safe_dump(data, sort_keys=False, allow_unicode=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _one_line(value: Any) -> str | None:
    """``value`` as one flow-free YAML line (e.g. ``key: val`` or ``- item``), or None."""
    line = yaml.safe_dump(value, sort_keys=False, allow_unicode=True, width=10**6).strip()
    if "\n" in line or line.endswith("..."):
        return None
    return line


def _edit_yaml_in_place(path: Path, data: dict[str, Any]) -> str | None:
    """New text for ``path`` that parses to ``data``, changing only the differing lines.

    Returns None (caller rewrites the whole file) for anything but adding/removing entries
    of top-level block mappings or lists, or when the result would not parse to ``data``.
    """
    try:
        old_text = path.read_text(encoding="utf-8")
        old = yaml.safe_load(old_text)
    except (OSError, yaml.YAMLError):
        return None
    if not isinstance(old, dict) or list(old) != [k for k in data if k in old]:
        return None
    lines = old_text.splitlines()

    def section(key: str) -> tuple[int, int] | None:
        """(header index, end index) of top-level ``key:`` in block style, else None."""
        for i, line in enumerate(lines):
            if re.match(rf"{re.escape(str(key))}\s*:", line):
                rest = line.split(":", 1)[1].split("#", 1)[0].strip()
                if rest:
                    return None  # inline / flow style value
                end = i + 1
                while end < len(lines):
                    nxt = lines[end]
                    if nxt.strip() and not nxt[0].isspace() and not nxt.startswith(("- ", "#")):
                        break
                    end += 1
                while end > i + 1 and not lines[end - 1].strip():
                    end -= 1  # trailing blank lines stay between sections
                return i, end
        return None

    def parsed(line: str) -> Any:
        try:
            return yaml.safe_load(line.strip())
        except yaml.YAMLError:
            return None

    for key, new_val in data.items():
        if key not in old:
            if not isinstance(new_val, (dict, list)) and _one_line({key: new_val}) is None:
                return None
            block = yaml.safe_dump({key: new_val}, sort_keys=False, allow_unicode=True)
            lines.extend(block.rstrip("\n").splitlines())
            continue
        old_val = old[key]
        if old_val == new_val:
            continue
        bounds = section(key)
        if bounds is None:
            return None
        head, end = bounds
        if isinstance(old_val, dict) and isinstance(new_val, dict):
            if any(k in old_val and old_val[k] != v for k, v in new_val.items()):
                return None
            removed = [k for k in old_val if k not in new_val]
            added = [k for k in new_val if k not in old_val]
            keep = []
            for idx in range(head + 1, end):
                item = parsed(lines[idx]) if lines[idx][:1].isspace() else None
                if isinstance(item, dict) and len(item) == 1 and next(iter(item)) in removed:
                    continue
                keep.append(lines[idx])
            indent = next(
                (ln[: len(ln) - len(ln.lstrip())] for ln in keep if ln.strip() and not ln.lstrip().startswith("#")),
                "  ",
            )
            new_lines = []
            for k in added:
                one = _one_line({k: new_val[k]})
                if one is None:
                    return None
                new_lines.append(indent + one)
        elif isinstance(old_val, list) and isinstance(new_val, list):
            removed_items = [v for v in old_val if v not in new_val]
            added_items = [v for v in new_val if v not in old_val]
            keep, indent = [], None
            for idx in range(head + 1, end):
                item = parsed(lines[idx]) if lines[idx].lstrip().startswith("- ") else None
                if isinstance(item, list) and len(item) == 1:
                    indent = lines[idx][: len(lines[idx]) - len(lines[idx].lstrip())]
                    if item[0] in removed_items:
                        continue
                keep.append(lines[idx])
            new_lines = []
            for v in added_items:
                one = _one_line([v])
                if one is None:
                    return None
                new_lines.append((indent if indent is not None else "  ") + one)
        else:
            return None
        # New entries go after the last entry line, before trailing comments in the block.
        last = max((n for n, ln in enumerate(keep) if ln.strip() and not ln.lstrip().startswith("#")), default=-1)
        keep[last + 1:last + 1] = new_lines
        lines[head + 1:end] = keep

    text = "\n".join(lines) + "\n"
    try:
        if yaml.safe_load(text) != data:
            return None
    except yaml.YAMLError:
        return None
    return text


def _normalize_channel_name(value: Any) -> str:
    return str(value).strip().lstrip("#").strip().lower()


def _refuse_existing(discord_yml: Path, head_yml: Path, slug: str, project: Path) -> None:
    """Refuse a project name the hub already has, in words the owner can act on."""
    try:
        _merged_discord_group(discord_yml, slug, slug)
        _merged_head_project(head_yml, slug, project)
    except ValueError as exc:
        if "already exists" not in str(exc):
            raise
        raise ValueError(f"`{slug}` is already in the hub: talk to it in #{slug}. To add another copy, "
                         "give it a different name with the `name:` option.") from exc


def _merged_discord_group(path: Path, group: str, channel: str | None = None) -> dict[str, Any]:
    """Validate and return discord.yml data with ``groups[group]`` added (no write)."""
    data = _load_yaml_mapping(path)
    groups = data.get("groups")
    if groups is None:
        groups = {}
    if not isinstance(groups, dict):
        raise ValueError(f"{path}: groups must be a mapping")
    if group in groups:
        raise ValueError(f"{path}: group {group!r} already exists")
    wanted_channel = _normalize_channel_name(channel or group)
    for other_group, other_channel in groups.items():
        if _normalize_channel_name(other_channel) == wanted_channel:
            raise ValueError(
                f"{path}: channel #{wanted_channel} is already mapped to {other_group!r}"
            )
    merged = dict(groups)
    merged[group] = channel or group
    data["groups"] = merged
    return data


def _merged_head_project(
    path: Path, group: str, project_dir: Path | str
) -> dict[str, Any]:
    """Validate and return head.yml data with ``projects[group]`` added (no write)."""
    data = _load_yaml_mapping(path)
    projects = data.get("projects")
    if projects is None:
        projects = {}
    if not isinstance(projects, dict):
        raise ValueError(f"{path}: projects must be a mapping")
    if group in projects:
        raise ValueError(f"{path}: project {group!r} already exists")
    wanted_path = str(project_dir)
    for other_group, other_path in projects.items():
        if str(other_path) == wanted_path:
            raise ValueError(f"{path}: project path is already mapped to {other_group!r}")
    merged = dict(projects)
    merged[group] = wanted_path
    data["projects"] = merged
    serve = data.get("serve")
    if isinstance(serve, list):
        if group not in serve:
            serve = [*serve, group]
        data["serve"] = serve
    elif serve is not None:
        raise ValueError(f"{path}: serve must be a list of group names")
    return data


_LOCK_TIMEOUT_S = 60.0


@contextlib.contextmanager
def _file_lock(path: Path):
    """Serialize read-modify-write of one file across threads/processes with ``<path>.lock``."""
    lock = path.with_name(path.name + ".lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + _LOCK_TIMEOUT_S
    while True:
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            break
        except FileExistsError:
            if time.monotonic() > deadline:
                raise RuntimeError(
                    f"{path} is locked by another process (delete {lock} if it is stale)"
                )
            time.sleep(0.02)
    try:
        os.close(fd)
        yield
    finally:
        with contextlib.suppress(OSError):
            lock.unlink()


@contextlib.asynccontextmanager
async def _async_lock(path: Path):
    """Async-friendly lock file that serializes ``/new-project`` runs across tasks/processes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + _LOCK_TIMEOUT_S
    while True:
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.close(fd)
            break
        except FileExistsError:
            if time.monotonic() > deadline:
                raise RuntimeError(f"{path} is locked (delete it if it is stale)")
            await asyncio.sleep(0.02)
    try:
        yield
    finally:
        with contextlib.suppress(OSError):
            path.unlink()


def add_discord_group(path: Path, group: str, channel: str | None = None) -> None:
    """Add ``groups[group] = channel`` to ``HUB_HOME/discord.yml``, keeping every other key.

    Refuses an existing group or a channel already mapped to another group, without writing.
    """
    with _file_lock(path):
        _write_yaml_atomic(path, _merged_discord_group(path, group, channel))


def add_head_project(path: Path, group: str, project_dir: Path | str) -> None:
    """Add ``projects[group] = project_dir`` to ``HUB_HOME/head.yml``; append to ``serve`` if a list.

    Refuses an existing group or path mapped elsewhere, without writing.
    """
    with _file_lock(path):
        _write_yaml_atomic(path, _merged_head_project(path, group, project_dir))


def _remove_discord_group(
    path: Path, group: str, channel: str, *, existed_before: bool
) -> None:
    """Roll back only our ``groups[group]`` entry, preserving any concurrent entries."""
    if not path.exists():
        return
    with _file_lock(path):
        try:
            data = _load_yaml_mapping(path)
        except Exception:  # noqa: BLE001 - best-effort rollback
            logger.exception("could not roll back group %s in %s", group, path)
            return
        groups = data.get("groups")
        if not isinstance(groups, dict) or group not in groups:
            return
        if _normalize_channel_name(groups[group]) != _normalize_channel_name(channel):
            return  # someone changed our mapping; leave it alone
        merged = dict(groups)
        merged.pop(group)
        data["groups"] = merged
        if not existed_before and set(data) == {"groups"} and not merged:
            path.unlink(missing_ok=True)
            return
        try:
            _write_yaml_atomic(path, data)
        except OSError:
            logger.exception("could not roll back group %s in %s", group, path)


def _remove_head_project(
    path: Path,
    group: str,
    project_dir: Path | str,
    *,
    existed_before: bool,
    remove_from_serve: bool,
) -> None:
    """Roll back only our ``projects[group]`` (and serve entry) while keeping other entries."""
    if not path.exists():
        return
    with _file_lock(path):
        try:
            data = _load_yaml_mapping(path)
        except Exception:  # noqa: BLE001 - best-effort rollback
            logger.exception("could not roll back project %s in %s", group, path)
            return
        projects = data.get("projects")
        if not isinstance(projects, dict) or group not in projects:
            return
        if str(projects[group]) != str(project_dir):
            return
        merged = dict(projects)
        merged.pop(group)
        data["projects"] = merged
        serve = data.get("serve")
        if remove_from_serve and isinstance(serve, list) and group in serve:
            data["serve"] = [g for g in serve if g != group]
        if not existed_before and set(data) == {"projects"} and not merged:
            path.unlink(missing_ok=True)
            return
        try:
            _write_yaml_atomic(path, data)
        except OSError:
            logger.exception("could not roll back project %s in %s", group, path)


def _remove_registry_project(
    path: Path, project: Path, *, existed_before: bool
) -> None:
    """Drop only projects.yml entries pointing at ``project`` (our register_project write)."""
    if not path.exists():
        return
    with _file_lock(path):
        try:
            data = _load_yaml_mapping(path)
        except Exception:  # noqa: BLE001 - best-effort rollback
            logger.exception("could not roll back registry entry for %s", project)
            return
        targets = {str(project), str(project.resolve())}
        merged = {k: v for k, v in data.items() if not (isinstance(v, str) and v in targets)}
        if len(merged) == len(data):
            return
        if not existed_before and not merged:
            path.unlink(missing_ok=True)
            return
        try:
            _write_yaml_atomic(path, merged)
        except OSError:
            logger.exception("could not roll back registry entry for %s", project)


def _remove_path(path: Path) -> None:
    if not os.path.lexists(path):
        return
    if path.is_dir() and not path.is_symlink():
        def clear_readonly(func: Any, target: str, _exc: Any) -> None:
            try:
                os.chmod(target, stat.S_IWRITE)
                func(target)
            except OSError:
                pass

        shutil.rmtree(path, onerror=clear_readonly)
    else:
        path.unlink(missing_ok=True)


CommandRunner = Callable[[list[str], Path], subprocess.CompletedProcess]


def _default_runner(argv: list[str], cwd: Path) -> subprocess.CompletedProcess:
    """Run one command (git/gh) with no prompts and a timeout; raise RuntimeError if missing.

    The bot token is stripped from the child environment: git/gh never need it.
    """
    env = {key: value for key, value in os.environ.items() if key != "DISCORD_TOKEN"}
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        return subprocess.run(
            argv, cwd=cwd, capture_output=True, text=True, encoding="utf-8", env=env, timeout=120
        )
    except FileNotFoundError as exc:
        raise RuntimeError(f"{argv[0]} is not installed or not on PATH") from exc
    except subprocess.SubprocessError as exc:
        raise RuntimeError(f"{argv[0]} failed: {exc}") from exc


class NewProjectService:  # add_project(service, ...) below covers /add-project
    """Implements ``/new-project``: folder + git repo + scaffold + configs + Discord live wiring.

    Injected into the bot through :class:`hub.discord_bot.NewProjectServiceProtocol`; the bot never
    imports this module. ``runner``, ``ensure_channel`` and ``activate`` are injectable so tests use
    tmp_path/fakes and never touch the real projects folder, gh or the network.
    """

    def __init__(
        self,
        *,
        projects_root: Path | str | None = None,
        hub_home_dir: Path | str | None = None,
        runner: CommandRunner | None = None,
        ensure_channel: Callable[[str], Awaitable[tuple[Any, bool]]] | None = None,
        activate: Callable[[str, Path, str], None] | None = None,
        after_create: Callable[[str], Awaitable[None]] | None = None,
    ) -> None:
        if projects_root is None:
            from ..discord_bot import default_projects_root

            projects_root = default_projects_root()
        self.projects_root = Path(projects_root)
        self.hub_home = Path(hub_home_dir) if hub_home_dir is not None else hub_home()
        self.runner = runner or _default_runner
        self.ensure_channel = ensure_channel
        self.activate = activate
        self.after_create = after_create

    async def add_project(self, source: str, name: str | None = None) -> Any:
        """`/add-project`: see :func:`add_project`."""
        return await add_project(self, source, name)

    async def _after(self, slug: str) -> None:
        """Best-effort extras once a project is live (its #<name>-needs-you channel); never undoes it."""
        if self.after_create is None:
            return
        try:
            await self.after_create(slug)
        except Exception:  # noqa: BLE001 - the project works without it; the next restart retries
            logger.warning("post-create step failed for %s", slug, exc_info=True)

    async def _run(self, argv: list[str], cwd: Path) -> subprocess.CompletedProcess:
        result = await asyncio.to_thread(self.runner, argv, cwd)
        if getattr(result, "returncode", 1) != 0:
            detail = str(getattr(result, "stderr", "") or getattr(result, "stdout", "") or "").strip()
            label = " ".join(argv[:2])
            raise RuntimeError(f"{label} failed" + (f": {detail[:300]}" if detail else ""))
        return result

    async def _ensure_git_identity(self, project: Path) -> None:
        """Set local user.name/user.email only when no identity is configured (works without global)."""
        for key, fallback in (("user.name", "Agent Hub"), ("user.email", "agent-hub@localhost")):
            result = await asyncio.to_thread(self.runner, ["git", "config", "--get", key], project)
            value = str(getattr(result, "stdout", "") or "").strip()
            if getattr(result, "returncode", 1) != 0 or not value:
                await self._run(["git", "config", key, fallback], project)

    async def create_project(self, name: str, *, github: bool = False) -> Any:
        from .. import scaffold as scaffold_mod
        from ..discord_bot import NewProjectResult, validate_project_name

        slug = validate_project_name(name)
        github = bool(github)
        root = self.projects_root
        project = root / slug
        remote_path = root / f"{slug}-remote.git"
        discord_yml = self.hub_home / "discord.yml"
        head_yml = self.hub_home / "head.yml"
        registry_yml = scaffold_mod.hub_home() / "projects.yml"
        lock_path = self.hub_home / ".new-project.lock"

        # Serialize whole runs: configs and same-name creation can't race each other.
        async with _async_lock(lock_path):
            if os.path.lexists(project):
                raise ValueError(f"project folder already exists: {project}")
            if not github and os.path.lexists(remote_path):
                raise ValueError(f"local remote already exists: {remote_path}")

            # Validate config collisions before creating anything on disk.
            _refuse_existing(discord_yml, head_yml, slug, project)
            try:
                head_existing = _load_yaml_mapping(head_yml)
            except ValueError:
                head_existing = {}
            serve_had_group = (
                isinstance(head_existing.get("serve"), list)
                and slug in head_existing["serve"]
            )
            discord_existed = discord_yml.exists()
            head_existed = head_yml.exists()
            registry_existed = registry_yml.exists()

            project_created = False
            configs_attempted = False
            registered = False
            github_repo_created = False
            channel_obj: Any = None
            channel_created = False
            try:
                root.mkdir(parents=True, exist_ok=True)
                project.mkdir()
                project_created = True

                await self._run(["git", "init", "-b", "main"], project)
                await self._ensure_git_identity(project)
                await self._run(
                    ["git", "commit", "--allow-empty", "-m", "Initial commit"], project
                )

                # Do all fallible local work before touching the remote.
                paths = await asyncio.to_thread(scaffold_mod.scaffold, project, adopt=False)
                scaffold_rels = [p.relative_to(project).as_posix() for p in paths]
                # Commit the scaffold so clones and agent worktrees (cut from main) get it.
                await self._run(["git", "add", "-A"], project)
                await self._run(["git", "commit", "-m", "hub: scaffold"], project)

                configs_attempted = True
                with _file_lock(discord_yml), _file_lock(head_yml):
                    discord_data = _merged_discord_group(discord_yml, slug, slug)
                    head_data = _merged_head_project(head_yml, slug, project)
                    _write_yaml_atomic(discord_yml, discord_data)
                    _write_yaml_atomic(head_yml, head_data)

                if self.ensure_channel is not None:
                    channel_obj, channel_created = await self.ensure_channel(slug)
                    channel_created = bool(channel_created)
                    if channel_obj is None:
                        raise RuntimeError(f"could not create or find Discord channel #{slug}")

                if github:
                    await self._run(
                        ["gh", "repo", "create", slug, "--private", "--source", str(project), "--push"],
                        project,
                    )
                    github_repo_created = True
                    mode = "github"
                else:
                    await self._run(
                        ["git", "init", "--bare", "-b", "main", str(remote_path)], root
                    )
                    await self._run(["git", "remote", "add", "origin", str(remote_path)], project)
                    await self._run(["git", "push", "-u", "origin", "main"], project)
                    mode = "local"

                registration_error: str | None = None
                try:
                    await asyncio.to_thread(scaffold_mod.register_project, project)
                    registered = True
                except (OSError, RuntimeError, ValueError) as exc:
                    registration_error = str(exc)

                if self.activate is not None:
                    self.activate(slug, project, slug)
                await self._after(slug)
                return NewProjectResult(
                    name=slug,
                    path=str(project),
                    mode=mode,
                    scaffold=scaffold_rels,
                    config_files=[str(discord_yml), str(head_yml)],
                    channel=slug,
                    channel_created=channel_created,
                    registration_error=registration_error,
                )
            except BaseException:
                # Undo only what this invocation changed; concurrent entries stay.
                if channel_created and channel_obj is not None and callable(
                    getattr(channel_obj, "delete", None)
                ):
                    try:
                        maybe = channel_obj.delete()
                        if hasattr(maybe, "__await__"):
                            await maybe
                    except Exception:
                        logger.warning("could not delete channel #%s after failure", slug)
                if github_repo_created:
                    try:
                        cwd = project if project.exists() else root
                        result = await asyncio.to_thread(
                            self.runner, ["gh", "repo", "delete", slug, "--yes"], cwd
                        )
                        if getattr(result, "returncode", 1) != 0:
                            detail = str(
                                getattr(result, "stderr", "")
                                or getattr(result, "stdout", "")
                                or ""
                            ).strip()
                            logger.warning(
                                "could not delete GitHub repo %s after failure: %s",
                                slug,
                                detail[:200],
                            )
                    except Exception as exc:
                        logger.warning("could not delete GitHub repo %s after failure: %s", slug, exc)
                if configs_attempted:
                    _remove_discord_group(
                        discord_yml, slug, slug, existed_before=discord_existed
                    )
                    _remove_head_project(
                        head_yml,
                        slug,
                        project,
                        existed_before=head_existed,
                        remove_from_serve=not serve_had_group,
                    )
                if registered:
                    _remove_registry_project(
                        registry_yml, project, existed_before=registry_existed
                    )
                if not github:
                    try:
                        _remove_path(remote_path)
                    except OSError:
                        logger.exception("could not remove local remote %s", remote_path)
                if project_created:
                    try:
                        _remove_path(project)
                    except OSError:
                        logger.exception("could not remove project folder %s", project)
                raise


_GITHUB_SHORT = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_REPO_URL = re.compile(r"^(https://|git@|ssh://|file://)\S+$")


def classify_source(source: str) -> tuple[str, str]:
    """`/add-project` source -> ("clone", url-or-owner/repo) or ("folder", absolute path). ValueError if neither."""
    src = (source or "").strip().strip("\"'")
    if not src:
        raise ValueError("give a folder path or a git/GitHub URL")
    if _REPO_URL.match(src):
        if "--" in src or src.startswith("-"):
            raise ValueError(f"not a usable repo URL: {src}")
        return "clone", src
    if _GITHUB_SHORT.match(src) and not Path(src).exists():
        return "clone", src
    path = Path(src).expanduser()
    if not path.is_absolute():
        raise ValueError(f"use an absolute folder path or a repo URL, not {src!r}")
    return "folder", str(path)


def repo_slug(source: str) -> str:
    """Default project name from a URL, owner/repo or folder: its last part, lowercased, `.git` dropped."""
    last = re.split(r"[\\/:]", source.rstrip("/\\"))[-1]
    last = re.sub(r"\.git$", "", last).lower()
    return re.sub(r"-{2,}", "-", re.sub(r"[^a-z0-9-]", "-", last)).strip("-")


async def add_project(service: "NewProjectService", source: str, name: str | None = None) -> Any:
    """`/add-project`: link an existing folder or clone a repo, then the same configs/channel/registry as
    `/new-project`. An existing folder must already be a git repo; only the hub files it lacks are added and
    committed (nothing else of the owner's is staged). A failure undoes what this run did."""
    from .. import scaffold as scaffold_mod
    from ..discord_bot import NewProjectResult, validate_project_name

    kind, src = classify_source(source)
    slug = validate_project_name(name if name else repo_slug(src))
    root = service.projects_root
    project = Path(src) if kind == "folder" else root / slug
    discord_yml = service.hub_home / "discord.yml"
    head_yml = service.hub_home / "head.yml"
    registry_yml = scaffold_mod.hub_home() / "projects.yml"

    async with _async_lock(service.hub_home / ".new-project.lock"):
        if kind == "folder":
            if not project.is_dir():
                raise ValueError(f"no such folder: {project}")
            if not (project / ".git").exists():
                raise ValueError(f"{project} is not a git repo; run `git init` there first, or use /new-project")
        elif os.path.lexists(project):
            raise ValueError(f"project folder already exists: {project} (use /add-project with that path)")
        _refuse_existing(discord_yml, head_yml, slug, project)  # collisions refused before anything changes
        try:
            head_existing = _load_yaml_mapping(head_yml)
        except ValueError:
            head_existing = {}
        serve_had = isinstance(head_existing.get("serve"), list) and slug in head_existing["serve"]
        existed = (discord_yml.exists(), head_yml.exists(), registry_yml.exists())

        cloned = configs = registered = False
        channel_obj: Any = None
        channel_created = False
        new_files: list[Path] = []
        try:
            if kind == "clone":
                root.mkdir(parents=True, exist_ok=True)
                argv = (["gh", "repo", "clone", src, str(project)] if _GITHUB_SHORT.match(src)
                        else ["git", "clone", "--", src, str(project)])
                cloned = True  # a failed clone may leave a partial folder: remove it either way
                await service._run(argv, root)
            configs = True
            with _file_lock(discord_yml), _file_lock(head_yml):
                discord_data = _merged_discord_group(discord_yml, slug, slug)
                head_data = _merged_head_project(head_yml, slug, project)
                _write_yaml_atomic(discord_yml, discord_data)
                _write_yaml_atomic(head_yml, head_data)
            if service.ensure_channel is not None:
                channel_obj, channel_created = await service.ensure_channel(slug)
                channel_created = bool(channel_created)
                if channel_obj is None:
                    raise RuntimeError(f"could not create or find Discord channel #{slug}")
            planned = await asyncio.to_thread(scaffold_mod.scaffold, project, name=slug, adopt=True, dry_run=True)
            new_files = [p for p in planned if not os.path.lexists(p)]  # removed again if this run fails
            paths = await asyncio.to_thread(scaffold_mod.scaffold, project, name=slug, adopt=True)
            rels = [p.relative_to(project).as_posix() for p in paths]
            if rels:
                await service._ensure_git_identity(project)
                await service._run(["git", "add", "--", *rels], project)
                await service._run(["git", "commit", "-m", "hub: add hub layout", "--", *rels], project)
            registration_error: str | None = None
            try:
                await asyncio.to_thread(scaffold_mod.register_project, project)
                registered = True
            except (OSError, RuntimeError, ValueError) as exc:
                registration_error = str(exc)
            if service.activate is not None:
                service.activate(slug, project, slug)
            await service._after(slug)
            return NewProjectResult(
                name=slug, path=str(project), mode="cloned" if kind == "clone" else "folder", scaffold=rels,
                config_files=[str(discord_yml), str(head_yml)], channel=slug, channel_created=channel_created,
                registration_error=registration_error, note=f"Source: {src}",
            )
        except BaseException:
            if channel_created and channel_obj is not None and callable(getattr(channel_obj, "delete", None)):
                try:
                    maybe = channel_obj.delete()
                    if hasattr(maybe, "__await__"):
                        await maybe
                except Exception:
                    logger.warning("could not delete channel #%s after failure", slug)
            if configs:
                _remove_discord_group(discord_yml, slug, slug, existed_before=existed[0])
                _remove_head_project(head_yml, slug, project, existed_before=existed[1], remove_from_serve=not serve_had)
            if registered:
                _remove_registry_project(registry_yml, project, existed_before=existed[2])
            if cloned:
                with contextlib.suppress(OSError):
                    _remove_path(project)
            else:
                for f in new_files:
                    with contextlib.suppress(OSError):
                        f.unlink()
                    for parent in f.parents:  # folders the scaffold made, if now empty
                        if parent == project or project not in parent.parents:
                            break
                        with contextlib.suppress(OSError):
                            parent.rmdir()
            raise


def wire_new_project(
    bot: Any,
    manager: ProjectManager,
    head_cfg: HeadConfig,
    *,
    projects_root: Path | str | None = None,
    hub_home_dir: Path | str | None = None,
    runner: CommandRunner | None = None,
) -> NewProjectService:
    """Build the production :class:`NewProjectService` wired to ``bot``/``manager``/``head_cfg``."""

    async def ensure_channel(name: str) -> tuple[Any, bool]:
        return await bot.ensure_text_channel(name)

    def activate(name: str, project: Path, channel: str) -> None:
        bot.add_group(name, channel)
        manager.projects[name] = project
        if head_cfg.serve is not None and name not in head_cfg.serve:
            head_cfg.serve.append(name)

    async def after_create(name: str) -> None:
        await bot.ensure_text_channel(bot.needs_you_name(name))  # cards for this group go here

    return NewProjectService(
        projects_root=projects_root,
        hub_home_dir=hub_home_dir if hub_home_dir is not None else hub_home(),
        runner=runner,
        ensure_channel=ensure_channel,
        activate=activate,
        after_create=after_create,
    )


def persona_spec(inst: Instance, spec: Any) -> Any:
    """OpenCode runs each agent with its persona's permissions; other harnesses unchanged.
    Edits are allowed without asking only in the agent's own worktree; OpenCode subagents are denied; agents
    whose edits ask may read HUB_HOME without asking."""
    if spec.name != "opencode":
        return spec
    import json
    from dataclasses import replace

    from .. import personas as personas_mod
    from ..export import opencode_permission

    try:
        persona = personas_mod.load(personas_mod.PERSONAS_DIR / f"{inst.persona.lower()}.md")
    except Exception:  # noqa: BLE001 - unknown persona: keep the harness's strict default
        return spec
    in_worktree = Path(inst.workdir).parent.name == "worktrees" and Path(inst.workdir).parent.parent.name == ".hub"
    # OpenCode's own subagent tool ("task") would bypass the hub: no worktree, no thread, the subagent's own
    # (looser) agent-file permissions in this checkout. Hub agents hand off with a hub block instead.
    extra = project_test_allow(Path(inst.workdir)) if "bash" in persona.tools else ()
    perm = {**opencode_permission(persona, edit_allowed=in_worktree, extra_allow=extra), "task": "deny"}
    if perm["edit"] != "allow":
        # Reading the hub's own home (state, logs, registry) needs no approval. Only where edits still ask:
        # an "allow" for a folder covers writes too, so agents that edit freely keep asking there.
        from ..capture import hub_home
        home = Path(hub_home()).resolve()
        perm["external_directory"] = {"*": "ask", f"{home.as_posix()}/**": "allow", f"{home}\\**": "allow"}
    return replace(spec, env={**spec.env, "OPENCODE_CONFIG_CONTENT": json.dumps({"permission": perm})})


def load_dotenv_token(candidates: list[Path] | None = None) -> None:
    """Put DISCORD_TOKEN from a .env file into os.environ if it isn't set. Reads only that one key."""
    if os.environ.get(_ENV_KEY, "").strip():
        return
    paths = candidates if candidates is not None else [Path(__file__).resolve().parents[2] / ".env",
                                                        Path.cwd() / ".env"]
    for p in paths:
        try:
            lines = p.read_text(encoding="utf-8-sig").splitlines()
        except OSError:
            continue
        for line in lines:
            key, sep, value = line.partition("=")
            if sep and key.strip() == _ENV_KEY and value.strip():
                os.environ[_ENV_KEY] = value.strip().strip('"').strip("'")
                return


_PLAIN_KV = re.compile(r"^([A-Za-z_][\w-]*):[ \t]+(.*\S)\s*$")


def _repair_yaml(block: list[str]) -> list[str]:
    """Quote top-level `key: value` lines whose plain value would break YAML (e.g. contains ': ')."""
    out = []
    for line in block:
        m = _PLAIN_KV.match(line)
        if m and ": " in m.group(2) and m.group(2)[0] not in "'\"[{|>&*!":
            value = m.group(2).replace("'", "''")
            line = f"{m.group(1)}: '{value}'"
        out.append(line)
    return out


def extract_message(turn_text: str) -> messages_mod.Message | None:
    """The hub message in one agent turn, if any (None also when the block is invalid)."""
    try:
        return parse_turn(turn_text)
    except messages_mod.MessageError:
        return None


def parse_turn(turn_text: str) -> messages_mod.Message | None:
    """None when the turn has no hub block; MessageError when it has one that can't be read.
    Lenient where models drift: prose before the block is dropped, only 10 lines after it are kept, and
    unquoted values containing ': ' are quoted."""
    text = (turn_text or "").replace("\r\n", "\n")
    # A turn's text arrives in chunks around tool calls, joined without newlines: "...full suite.```hub".
    text = re.sub(r"(?<!\n)```hub[ \t]*\n", "\n```hub\n", text)
    lines = text.split("\n")
    starts = [i for i, line in enumerate(lines) if line.strip() == "```hub"]
    if not starts:
        return None
    start = starts[-1]  # the last block is the turn's final word
    end = next((i for i in range(start + 1, len(lines)) if lines[i].strip() == "```"), None)
    if end is None:
        raise messages_mod.MessageError("unterminated ```hub block (close it with ```)")
    trailing = [line for line in lines[end + 1:] if line.strip() != "```hub"][:10]
    try:
        return messages_mod.parse("\n".join(lines[start:end + 1] + trailing))
    except messages_mod.MessageError:
        repaired = ["```hub", *_repair_yaml(lines[start + 1:end]), "```"]
        return messages_mod.parse("\n".join(repaired + trailing))


def frame_delivery(sender: str, chain: str, msg: messages_mod.Message) -> str:
    """What a receiving agent sees: a plain instruction, then the message itself (not mistaken for an example)."""
    lead = {"handoff": "New work for you. Do it now, then reply with a hub block (done/failed/pr/handoff).",
            "question": "A question for you. Answer it with a hub block.",
            }.get(msg.type, "An update for you. Act on it if it needs action.")
    return (f"Message from {sender} (chain `{chain}`). {lead}\n"
            f"Keep `task: {chain}` in your reply block.\n\n{messages_mod.render(msg)}")


def mentions(text: str) -> list[str]:
    """Persona names @mentioned in plain text (Discord user mentions like <@123> are not personas)."""
    return list(dict.fromkeys(personas_mod.canonical(m) for m in _MENTION.findall(text or "")))


WORKTREE_PERSONAS = ("coder", "tester", "tech-lead")  # write code, so each gets its own worktree + branch
_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,120}$")


def _git(cwd: Path, *args: str) -> str:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, encoding="utf-8", env=env)
    if r.returncode != 0:
        raise RuntimeError(f"git {args[0]} failed: {(r.stderr or r.stdout).strip()[:300]}")
    return r.stdout.strip()


def branch_artifact(ref: str | None, workdir: Path) -> str | None:
    """A hop's artifact for the loop guard: a `branch:` ref gets its current commit, so a new commit on the same
    branch counts as progress (review -> fix -> review is not a loop)."""
    if not ref or not str(ref).startswith("branch:"):
        return ref
    try:
        sha = _git(workdir, "rev-parse", "--short", f"refs/heads/{ref.split(':', 1)[1]}")
    except (RuntimeError, OSError):
        return ref
    return f"{ref}@{sha}"


def main_checkout(path: Path) -> Path:
    """The main working tree of the repo containing `path` (a worktree maps back to its main checkout)."""
    try:
        common = Path(_git(path, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    except (RuntimeError, OSError):
        return path
    return common.parent if common.name == ".git" else path


def make_worktree(project: Path, persona: str, base: str | None = None) -> Path:
    """New worktree under <project>/.hub/worktrees/<name> on a fresh branch hub/<persona>/<name>.

    Starts from `base` (e.g. the coder's branch a tester should check) or the main checkout's HEAD.
    `.hub/worktrees/` is added to the clone's local .git/info/exclude, never committed."""
    if base is not None and (not _REF.match(base) or ".." in base or base.endswith(".lock")):
        raise ValueError(f"invalid base ref {base!r}")
    name = f"{persona}-{uuid.uuid4().hex[:6]}"
    root = project / ".hub" / "worktrees"
    root.mkdir(parents=True, exist_ok=True)
    exclude = Path(_git(project, "rev-parse", "--path-format=absolute", "--git-path", "info/exclude"))
    exclude.parent.mkdir(parents=True, exist_ok=True)
    lines = exclude.read_text(encoding="utf-8").splitlines() if exclude.exists() else []
    if "/.hub/worktrees/" not in lines:
        exclude.write_text("\n".join([*lines, "/.hub/worktrees/"]) + "\n", encoding="utf-8")
    start = base or "HEAD"
    if base is not None:
        _git(project, "rev-parse", "--verify", "--quiet", f"{base}^{{commit}}")
    path = root / name
    _git(project, "worktree", "add", "-b", f"hub/{persona}/{name}", str(path), start)
    return path


#: Personas that answer status questions: every message to them starts with the live task board, so they never
#: report from a stale memory (hand-offs between other agents don't pass through them).
BOARD_PERSONAS = frozenset({"pm", "operator"})


def with_task_board(db: Any, group: str, text: str) -> str:
    """Prefix `text` with the group's live task board (the hub tracker is the source of truth)."""
    if db is None or not hasattr(db, "tasks"):
        return text
    try:
        from ..discord_bot import task_board

        open_tasks = db.tasks(group=group, open_only=True)
        closed = [t for t in db.tasks(group=group) if t.status not in ("working", "you", "stuck")][:3]
    except Exception:  # noqa: BLE001 - the board is a help, never a blocker
        logger.exception("task board failed for %s", group)
        return text
    if not open_tasks and not closed:
        return text  # the group has never tracked a task: nothing to anchor
    now = datetime.now(timezone.utc).strftime("%H:%M UTC")
    board = task_board(open_tasks, markdown=False)
    recent = f"\nRecently finished:\n{task_board(closed, markdown=False)}" if closed else ""
    return (f"[Hub task board for {group} at {now}. This is live and outranks your memory: other agents hand work "
            f"to each other without you, so when asked for status, answer from this board.]\n{board}{recent}\n"
            f"[end of board]\n\n{text}")


class ProjectManager:
    """Wraps the InstanceManager: agents run in the group's project, code-writing personas in their own worktree."""

    def __init__(self, inner: Any, projects: dict[str, Path]):
        self.inner = inner
        self.projects = projects
        self.next_base: dict[tuple[str, str], str] = {}  # (group, persona) -> branch the next summon starts from
        self.personas: dict[str, dict[str, str]] = {}  # head.yml persona -> {harness, model, effort, fallback}

    async def summon(self, persona: str, group: str, workdir: Path, task: str, *, harness: str = "opencode",
                     model: str | None = None) -> Instance:
        check_route(harness, model)  # /summon ... model: too
        project = self.projects.get(group)
        workdir = project if project is not None else main_checkout(Path(workdir))
        workdir.mkdir(parents=True, exist_ok=True)
        base = self.next_base.pop((group, persona.lower()), None)
        if persona.lower() in WORKTREE_PERSONAS and (workdir / ".git").exists():
            workdir = await asyncio.to_thread(make_worktree, workdir, persona.lower(), base)
            task = (f"You work in your own git worktree on branch `{_git(workdir, 'branch', '--show-current')}`"
                    f"{f' (started from `{base}`)' if base else ''}. Commit there; push it if the repo has a remote; "
                    f"hand off by that branch name. Don't switch branches.\n\n{task}")
        if persona.lower() in BOARD_PERSONAS:
            task = with_task_board(getattr(self.inner, "db", None), group, task)
        cfg = self.personas.get(persona.lower(), {})
        if model is None and cfg.get("harness"):
            try:  # the persona's own harness/model (e.g. Claude Opus); its fallback runs on OpenCode
                return await self.inner.summon(persona, group, workdir, task, harness=cfg["harness"],
                                               model=cfg.get("model"))
            except Exception as exc:
                if not cfg.get("fallback"):
                    raise
                logger.warning("%s on %s failed (%s); falling back to opencode %s",
                               persona, cfg["harness"], exc, cfg["fallback"])
                return await self.inner.summon(persona, group, workdir, task, harness="opencode",
                                               model=cfg["fallback"])
        return await self.inner.summon(persona, group, workdir, task, harness=harness, model=model)

    async def send(self, instance_id: str, text: str) -> None:
        db = getattr(self.inner, "db", None)
        inst = db.instance(instance_id) if db is not None else None
        if inst is not None and inst.persona.lower() in BOARD_PERSONAS:
            text = with_task_board(db, inst.group, text)
        await self.inner.send(instance_id, text)

    async def stop(self, instance_id: str) -> None:
        await self.inner.stop(instance_id)

    async def resume(self, instance_id: str) -> None:
        await self.inner.resume(instance_id)

    async def shutdown(self) -> None:
        if hasattr(self.inner, "shutdown"):
            await self.inner.shutdown()


LIVE = ("idle", "working", "needs_you")


def task_summary(msg: messages_mod.Message) -> str:
    """A one-line description of a task, from the first message that names it."""
    for key in ("summary", "goal", "question", "error"):
        value = msg.body.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip().splitlines()[0][:200]
    return (msg.text or "").strip().splitlines()[0][:200] if (msg.text or "").strip() else ""
OWNER_ALIASES = ("you", "owner", "user")


class Head:
    """The routing brain, kept free of discord.py so it can be tested with fakes.

    `bot` needs: `config.owner_id`, `_group_for_channel(channel)`, `_do_summon(channel, persona, task, harness,
    model) -> str`, `_channel_for_group(channel, group)`, `on_agent_event(instance_id, event)`.
    """

    def __init__(self, db: Db, manager: ProjectManager, guards: Guards, *, harness: str = "opencode",
                 stall_after: float = 300.0):
        self.stall_after = stall_after  # seconds an idle agent may hold a task before the watchdog acts
        self._watching = False
        self.db = db
        self.manager = manager
        self.guards = guards
        self.harness = harness
        self.bot: Any = None
        self._turn: dict[str, list[str]] = {}  # instance id -> this turn's streamed text
        self._bad_blocks: dict[str, int] = {}  # instance id -> invalid hub blocks in a row

    def _live(self, group: str, persona: str) -> Instance | None:
        live = [i for i in self.db.instances(group=group)
                if i.persona.lower() == persona and i.state in LIVE]
        return max(live, key=lambda i: (i.updated, i.created)) if live else None

    async def on_owner_message(self, channel: Any, text: str) -> str | None:
        """Route one owner message that no thread/live instance claimed. Returns a reply to post, if any."""
        group = self.bot._group_for_channel(channel)
        if group is None:
            return None
        thread_id = str(getattr(channel, "id", "")) or None
        msg = Inbound(text=text, author_id=str(self.bot.config.owner_id), channel=group, thread_id=thread_id,
                      mentions=mentions(text))
        r = route(msg, self.db, owner_id=str(self.bot.config.owner_id))
        self.db.log("route", None, target=r.target, reason=r.reason, group=group)
        if r.target in ("reject", "head"):
            return None
        if r.target.startswith("summon:"):
            persona = r.target.split(":", 1)[1]
            return await self.bot._do_summon(channel, persona, text, self.harness, None)
        if r.target == "operator":
            op = self._live(group, "operator")
            if op is not None:
                await self.manager.send(op.id, text)
                return None
            return await self.bot._do_summon(channel, "operator", text, self.harness, None)
        await self.manager.send(r.target, text)
        return None

    async def on_agent_event(self, instance_id: str, event: Any) -> None:
        """Forward to Discord; deliver agent→agent hub messages under the guards."""
        if getattr(event, "replay", False):
            return  # history replayed on resume was posted and handled when it happened
        if self.bot is not None:
            await self.bot.on_agent_event(instance_id, event)
        kind = str(getattr(event, "kind", ""))
        if kind == "message":
            self._turn.setdefault(instance_id, []).append(str(getattr(event, "text", "") or ""))
            return
        if kind not in ("done", "error"):
            return
        text = "".join(self._turn.pop(instance_id, []))  # streamed chunks join without separators
        if kind != "done":
            return
        try:
            msg = parse_turn(text)
        except messages_mod.MessageError as exc:
            await self._bad_block(instance_id, str(exc))
            return
        self._bad_blocks.pop(instance_id, None)
        if msg is None:
            return
        if (msg.to or "").strip().lower() in OWNER_ALIASES:
            self._track_owner_bound(instance_id, msg)
            if self.bot is not None:
                await self.bot.post_card(msg, instance_id)  # question/done/failed for the owner
                if msg.type in ("done", "pr", "failed"):
                    await self._ping_owner(instance_id, msg)
            return
        await self.deliver(instance_id, msg)

    # -- task tracker ------------------------------------------------------

    def _track(self, chain: str, group: str, **fields: Any) -> None:
        try:
            self.db.set_task(chain, group, **fields)
        except Exception:  # noqa: BLE001 - tracking never breaks delivery
            logger.exception("task tracking failed for %s", chain)

    def _track_owner_bound(self, instance_id: str, msg: messages_mod.Message) -> None:
        inst = self.db.instance(instance_id)
        if inst is None or not msg.task:
            return
        status = {"done": "done", "failed": "failed"}.get(msg.type, "you")
        fields: dict[str, Any] = {"status": status, "owner": "you", "persona": "you", "nudged": 0}
        branch = msg.body.get("branch") if msg.type == "pr" else None
        if isinstance(branch, str) and branch:
            fields["branch"] = branch
        if self.db.task(msg.task) is None:
            fields["summary"] = task_summary(msg)
        self._track(msg.task, inst.group, **fields)

    async def check_tasks(self, now: datetime | None = None) -> list[str]:
        """Watchdog: nudge an idle agent that holds a task without reporting; if a nudge didn't help, tell the
        owner. Returns what it did (for logs/tests)."""
        now = now or datetime.now(timezone.utc)
        did: list[str] = []
        for task in self.db.tasks(open_only=True):
            if task.status != "working" or not task.owner or task.owner == "you":
                continue
            inst = self.db.instance(task.owner)
            if inst is not None and inst.state == "working":
                continue  # busy is fine, however long it takes
            gone = inst is None or inst.state in ("failed", "paused")
            quiet = (now - max(task.updated, inst.updated if inst else task.updated)).total_seconds()
            if not gone and quiet < self.stall_after:
                continue
            if not gone and task.nudged == 0:
                to = "pm" if inst.persona.lower() != "pm" else "you"
                await self.manager.send(inst.id, (
                    f"Hub check: you hold task `{task.id}` but have sent no hub block for {int(quiet // 60)} min. "
                    f"If you are finished, send your result now as a ```hub block (usually to {to}). If you are "
                    "blocked, send a question block. Reply with only the block."))
                self._track(task.id, task.group, nudged=1)
                self.db.log("task_nudge", inst.id, task=task.id)
                did.append(f"nudged {inst.id}")
                continue
            why = f"{task.owner} is {inst.state if inst else 'gone'}" if gone else \
                f"{task.persona} `{task.owner}` sent nothing after a nudge"
            self._track(task.id, task.group, status="stuck")
            self.db.log("task_stuck", task.owner, task=task.id, reason=why)
            did.append(f"stuck {task.id}")
            if self.bot is not None:
                channel = await self.bot._needs_you_for(task.group)
                if channel is not None:
                    await channel.send(f"<@{self.bot.config.owner_id}> ⚠️ task `{task.id}` is stuck: {why}. "
                                       "Use /tasks to see it; reply in the agent's thread or ask the PM."[:2000])
        return did

    async def watch_tasks(self, every: float = 60.0) -> None:
        """Run the watchdog forever (started once, when the bot is ready)."""
        if self._watching:
            return
        self._watching = True
        while True:
            await asyncio.sleep(every)
            try:
                for line in await self.check_tasks():
                    logger.info("task watchdog: %s", line)
            except Exception:  # noqa: BLE001 - keep watching
                logger.exception("task watchdog failed")

    async def _ping_owner(self, instance_id: str, msg: messages_mod.Message) -> None:
        """One line in the group channel so an owner-bound result is noticed (the card itself is in the thread)."""
        inst = self.db.instance(instance_id)
        name = self.bot.config.channel_for_group(inst.group) if inst else None
        channel = await self.bot._find_text_channel(name) if name else None
        if channel is None:
            return
        thread = f" in <#{inst.thread_id}>" if inst and inst.thread_id else ""
        what = {"done": "is done", "pr": "has a PR ready", "failed": "failed"}[msg.type]
        await channel.send(f"<@{self.bot.config.owner_id}> `{msg.task}` {what} ({msg.frm}){thread}"[:2000])

    async def _bad_block(self, instance_id: str, error: str) -> None:
        """Tell an agent its hub block was unreadable (twice at most in a row, so it can't loop)."""
        count = self._bad_blocks.get(instance_id, 0) + 1
        self._bad_blocks[instance_id] = count
        self.db.log("bad_block", instance_id, error=error, attempt=count)
        if count <= 2:
            await self.manager.send(instance_id, f"Your ```hub block was not delivered: {error}. Resend only the "
                                                 "corrected block (quote values that contain ': ').")

    async def deliver(self, from_id: str, msg: messages_mod.Message) -> str:
        """Hand an agent's message to the persona it names. Returns what happened (for logs/tests)."""
        to = personas_mod.canonical(msg.to or "")
        sender = self.db.instance(from_id)
        if sender is None or not to or to in OWNER_ALIASES:
            return "not-agent"
        chain = msg.task or from_id
        if sender.persona.lower() != "pm" and not self.guards.check_hop(chain, reset_by="pm"):
            return await self._halt(sender, chain, "hop cap reached")
        artifact = branch_artifact(next(iter(msg.refs), None) if msg.refs else None, Path(sender.workdir))
        self.guards.record_hop(chain, sender.persona.lower(), to, artifact)
        if self.guards.loop_detected(chain):
            return await self._halt(sender, chain, "loop detected (same pair, no new artifact)")
        target = self._live(sender.group, to)
        body = frame_delivery(sender.persona, chain, msg)
        branch = next((r.split(":", 1)[1] for r in (msg.refs or []) if str(r).startswith("branch:")), None)
        if target is None and branch:
            self.manager.next_base[(sender.group, to)] = branch
        fields: dict[str, Any] = {"persona": to, "status": "working", "nudged": 0}
        if branch or (msg.type == "pr" and isinstance(msg.body.get("branch"), str)):
            fields["branch"] = branch or msg.body["branch"]
        if self.db.task(chain) is None:
            fields["summary"] = task_summary(msg)
        if target is None:
            inst = await self._summon_for(sender, to, body)
            self.db.log("handoff", from_id, to=inst.id, chain=chain, summoned=True)
            self._track(chain, sender.group, owner=inst.id, **fields)
            return f"summoned {inst.id}"
        await self.manager.send(target.id, body)
        self.db.log("handoff", from_id, to=target.id, chain=chain, summoned=False)
        self._track(chain, sender.group, owner=target.id, **fields)
        return f"sent {target.id}"

    async def _summon_for(self, sender: Instance, persona: str, task: str) -> Instance:
        """Summon a teammate in the sender's group; through the bot when possible, so it gets a thread."""
        channel = None
        if self.bot is not None:
            name = self.bot.config.channel_for_group(sender.group)
            channel = await self.bot._find_text_channel(name) if name else None
        if channel is None:
            return await self.manager.summon(persona, sender.group, Path(sender.workdir), task, harness=self.harness)
        reply = await self.bot._do_summon(channel, persona, task, self.harness, None)
        await channel.send(reply[:2000])
        newest = self._live(sender.group, persona)
        if newest is None:
            raise RuntimeError(f"summoned {persona} but found no live instance")
        return newest

    async def _halt(self, sender: Instance, chain: str, why: str) -> str:
        self.db.log("guard", sender.id, chain=chain, reason=why)
        self._track(chain, sender.group, status="stuck")
        note = (f"Chain `{chain}` paused: {why}. Last sender `{sender.id}`. "
                "Decide the next step, or tell the owner via a question message.")
        pm = self._live(sender.group, "pm")
        if pm is not None and pm.id != sender.id:
            await self.manager.send(pm.id, note)
            return f"halted: {why}; told {pm.id}"
        if self.bot is not None:
            info = messages_mod.Message(type="question", task=chain, status="input-required", frm="head", to="you",
                                        refs=[], body={"question": f"{why}. Continue the chain?",
                                                       "options": ["continue", "stop"], "default": "stop"})
            await self.bot.post_card(info, sender.id)
        return f"halted: {why}; asked owner"


async def ensure_channels(bot: Any) -> list[str]:
    """Create #needs-you, each mapped group channel and its #<group>-needs-you if missing. Returns those created."""
    import discord

    guild = bot.client.get_guild(bot.config.guild_id) or await bot.client.fetch_guild(bot.config.guild_id)
    have = {c.name for c in await guild.fetch_channels() if isinstance(c, discord.TextChannel)}
    want = [bot.config.needs_you_channel, bot.config.launch_channel]
    for group, chan in bot.config.groups.items():
        want += [chan, bot.needs_you_name(group)]
    made = []
    for name in dict.fromkeys(want):
        if name not in have:
            await guild.create_text_channel(name, reason="Agent Hub head setup")
            made.append(name)
    return made


def persona_options(head_cfg: HeadConfig, inst: Instance) -> dict[str, str]:
    """Session options for an agent: its head.yml model/effort, and a named model on OpenCode."""
    opts = dict(head_cfg.personas.get(inst.persona.lower(), {}))  # model + effort from head.yml
    opts.pop("harness", None)
    if inst.model:
        opts.pop("model", None)  # the model the instance was started with wins
        opts.pop("fallback", None)
    if inst.harness == "opencode" and not inst.model and not opts.get("model"):
        opts["model"] = head_cfg.default_model
    if inst.harness == "claude":
        opts["mode"] = "default"  # Claude asks for every edit/command, so hub rules and cards decide
    return opts


def build(config_path: Path | None = None) -> tuple[Any, Head]:
    """Wire db, guards, instance manager and bot. No network until the bot runs."""
    from .. import discord_bot as bot_mod
    from ..acp.adapter import load_harnesses
    from .instances import InstanceManager

    cfg = bot_mod.load_config()
    head_cfg = load_head_config(config_path)
    db = Db()
    approvals = bot_mod.ApprovalPolicy(owner_id=cfg.owner_id)
    if head_cfg.auto:
        approvals.set_auto(auto_decider(db, head_cfg.auto, Path(hub_home())))
    head_box: dict[str, Head] = {}

    async def on_event(instance_id: str, event: Any) -> None:
        await head_box["head"].on_agent_event(instance_id, event)

    def options_for(inst: Instance) -> dict[str, str]:
        return persona_options(head_cfg, inst)

    inner = InstanceManager(db, harnesses=load_harnesses(), policy=approvals, on_event=on_event,
                            idle_timeout=head_cfg.idle_timeout, spec_for=persona_spec, options_for=options_for)
    manager = ProjectManager(inner, head_cfg.projects)
    manager.personas = head_cfg.personas
    head = Head(db, manager, Guards(db, hop_cap=head_cfg.hop_cap), harness=head_cfg.harness,
                stall_after=head_cfg.stall_after)
    head_box["head"] = head

    class HeadBot(bot_mod.HubBot):
        async def on_message(self, message: Any) -> None:
            text = (getattr(message, "content", "") or "").strip()
            in_thread = self.db.by_thread(str(getattr(getattr(message, "channel", None), "id", ""))) is not None
            if in_thread or not mentions(text):
                await super().on_message(message)  # thread owner / the group's live PM or only agent
            author = getattr(message, "author", None)
            if author is None or getattr(author, "bot", False):
                return
            if bot_mod._id_of(getattr(author, "id", None)) != self.config.owner_id:
                return
            guild = getattr(message, "guild", None)
            if guild is None or bot_mod._id_of(getattr(guild, "id", None)) != self.config.guild_id:
                return
            content = (getattr(message, "content", "") or "").strip()
            channel = getattr(message, "channel", None)
            if not content or content.startswith("/") or channel is None:
                return
            if not mentions(content) and self._claimed(channel):
                return
            if self.db.by_thread(str(getattr(channel, "id", ""))) is not None:
                return  # a thread message always belongs to its instance
            try:
                reply = await head.on_owner_message(channel, content)
            except Exception as exc:  # noqa: BLE001 - report, never crash the gateway
                logger.warning("routing failed: %s", exc.__class__.__name__)
                reply = f"Couldn't route that: {exc}"
            if reply:
                for part in bot_mod.split_message(reply):
                    await channel.send(part)

        def _claimed(self, channel: Any) -> bool:
            channel_id = str(getattr(channel, "id", ""))
            if channel_id and self.db.by_thread(channel_id) is not None:
                return True
            group = self._group_for_channel(channel)
            if group is None:
                return True  # not a hub channel: nothing to route
            live = [i for i in self.db.instances(group=group) if i.state in LIVE]
            return any(i.persona.lower() == "pm" for i in live) or len(live) == 1

    bot = HeadBot(cfg, db, manager, approvals=approvals, serve=head_cfg.serve)
    bot.project_service = wire_new_project(bot, manager, head_cfg)
    head.bot = bot

    original_ready = bot.client.on_ready

    async def on_ready() -> None:
        await original_ready()
        try:
            made = await ensure_channels(bot)
            if made:
                logger.info("created channels: %s", ", ".join(made))
        except Exception as exc:  # noqa: BLE001
            logger.warning("could not create channels: %s", exc.__class__.__name__)
        if not head._watching:
            asyncio.get_running_loop().create_task(head.watch_tasks())

    bot.client.on_ready = on_ready
    return bot, head


class HeadAlreadyRunning(RuntimeError):
    """Another head holds HUB_HOME/head.lock (two heads would answer every message twice)."""


def acquire_head_lock(home: Path) -> Any:
    """Hold an OS lock on HUB_HOME/head.lock for this process's life; raise HeadAlreadyRunning if taken.

    The OS drops the lock when the process dies, so a crash never leaves a stale lock. Byte 0 is locked;
    the holder's pid is written after it so the refusal can name it.
    """
    home.mkdir(parents=True, exist_ok=True)
    path = home / "head.lock"
    handle = open(path, "a+b")  # noqa: SIM115 - kept open on purpose: closing releases the lock
    try:
        handle.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        pid = ""
        try:
            with open(path, "rb") as f:
                f.seek(1)
                pid = f.read(32).decode("ascii", "ignore").strip()
        except OSError:
            pass
        raise HeadAlreadyRunning(f"another head is already running{f' (pid {pid})' if pid else ''}; "
                                 "stop it first, two heads would answer everything twice") from None
    handle.seek(1)
    handle.truncate()
    handle.write(f"{os.getpid()}".encode())
    handle.flush()
    return handle


def cmd_head(a: argparse.Namespace) -> int:
    """Run the head: Discord bot + router + instance manager in one process."""
    from .. import discord_bot as bot_mod

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    load_dotenv_token()
    try:
        bot, _ = build()
        token = bot_mod.load_token()
    except (bot_mod.ConfigError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    if a.check:
        print("head ok: config, harnesses and token present")
        return 0
    try:
        lock = acquire_head_lock(Path(hub_home()))  # noqa: F841 - held until the process exits
    except HeadAlreadyRunning as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    print("starting head (Discord + agents); Ctrl+C to stop")
    bot.client.run(token, log_handler=None)  # our basicConfig already logs; avoid doubled lines
    return 0


def register(subparsers: argparse._SubParsersAction) -> None:
    """Add `hub head`."""
    p = subparsers.add_parser("head", help="run the head daemon (Discord bot + router + agents)")
    p.add_argument("--check", action="store_true", help="validate config and token presence, then exit")
    p.set_defaults(fn=cmd_head)
    t = subparsers.add_parser("tasks", help="show the task tracker (who holds what)")
    t.add_argument("--group", help="only this group")
    t.add_argument("--all", action="store_true", help="include finished tasks")
    t.add_argument("--close", metavar="TASK", help="mark a task done by hand")
    t.set_defaults(fn=cmd_tasks)


def cmd_tasks(a: argparse.Namespace) -> int:
    """Print the task board, or close one task."""
    from ..discord_bot import task_board

    db = Db()
    if a.close:
        task = db.task(a.close)
        if task is None:
            print(f"error: no task {a.close!r}", file=sys.stderr)
            return 1
        db.set_task(task.id, task.group, status="done", owner="you")
        print(f"closed {task.id}")
        return 0
    print(task_board(db.tasks(group=a.group, open_only=not a.all), markdown=False))
    return 0
