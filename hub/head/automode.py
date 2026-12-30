"""Auto mode: approve an agent's permission request by fixed rules, or leave it to the owner.

No model is involved: a model judging security can be talked into anything by text the agent read. A
request is auto-approved only when every rule below passes; anything unknown or unclear goes to the owner
(``Verdict.ok`` False). The rules trust code *inside* the agent's project (running its tests runs its
code), and keep the agent away from everything else.

- read / search: every path inside the agent's workdir or an extra readable root (the hub's home).
- edit: every path inside the workdir, never a secret, never inside `.git`.
- execute: run from inside the workdir; each command of a `;`/`&&`/`||`/`|` chain is a known command
  whose arguments stay inside the workdir; no redirects, substitutions, script blocks, env vars or URLs;
  git limited to local work plus pushing the agent's own `hub/...` branch.
- anything else (web fetch, subagents, JS `execute`, unknown kinds): owner.
"""
from __future__ import annotations

import ntpath
import re
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import Any, Iterable

__all__ = ["Verdict", "judge", "is_secret"]


@dataclass(frozen=True)
class Verdict:
    ok: bool
    reason: str


_SECRET = re.compile(
    r"(^|[\\/])(\.env(\..*)?|credentials[^\\/]*|token\.json|secrets?[^\\/]*|id_rsa[^\\/]*|id_ed25519[^\\/]*"
    r"|[^\\/]*\.(pem|key|pfx|p12))$",
    re.IGNORECASE,
)


def is_secret(path: str) -> bool:
    """True for files that may hold credentials (by name)."""
    return bool(_SECRET.search(path.strip().strip("\"'").rstrip("\\/")))


def _norm(p: Path | str) -> str:
    return ntpath.normcase(ntpath.normpath(str(p).replace("/", "\\")))


def _resolve(raw: str, base: Path) -> str:
    raw = raw.strip().strip("\"'")
    if raw == "~" or raw.startswith(("~/", "~\\")):  # the user's home, not a folder named "~"
        return _norm(Path.home() / raw[2:])
    if re.match(r"^/[a-zA-Z]/", raw):  # git-bash style /c/Users/...
        raw = f"{raw[1]}:{raw[2:]}"
    pw = PureWindowsPath(raw)
    return _norm(raw if pw.is_absolute() or pw.drive else Path(base) / raw)


def _inside(path: str, roots: Iterable[Path]) -> bool:
    for root in roots:
        r = _norm(root)
        if path == r or path.startswith(r.rstrip("\\") + "\\"):
            return True
    return False


def _tool_paths(tool: dict, workdir: Path) -> list[str]:
    paths = [str(loc.get("path")) for loc in tool.get("locations") or [] if isinstance(loc, dict) and loc.get("path")]
    raw = tool.get("rawInput") if isinstance(tool.get("rawInput"), dict) else {}
    for key in ("path", "filePath", "file_path"):
        if isinstance(raw.get(key), str) and raw[key].strip():
            paths.append(raw[key])
    return [_resolve(p, workdir) for p in paths]


# ---------------------------------------------------------------- shell commands

_FORBIDDEN = [
    ("`", "backtick"), ("$", "variable or substitution"), (">", "redirect"),
    ("<", "input redirect"), ("{", "script block"), ("%", "env var / ForEach alias"),
    ("://", "URL / network"), ("@(", "array expression"),
]

#: Commands that only read (their path arguments may also point into extra readable roots).
_READERS = {
    "get-content", "gc", "cat", "type", "get-childitem", "gci", "ls", "dir", "select-string", "sls",
    "select-object", "select", "measure-object", "measure", "sort-object", "sort", "get-location", "pwd",
    "test-path", "write-output", "echo", "write-host", "get-item", "resolve-path", "format-table", "ft",
    "format-list", "fl", "head", "tail", "wc", "grep", "findstr", "out-string", "get-unique", "split-path",
    "join-path",
}
#: Commands that change files: allowed only on paths inside the workdir.
_WRITERS = {
    "new-item", "ni", "mkdir", "md", "set-content", "add-content", "ac", "out-file", "copy-item", "cp",
    "copy", "move-item", "mv", "move", "remove-item", "rm", "del", "rmdir", "rd", "touch", "rename-item",
}
_GIT_OK = {
    "status", "diff", "log", "show", "add", "commit", "rev-parse", "branch", "switch", "checkout", "restore",
    "stash", "merge", "ls-files", "blame", "describe", "grep", "worktree", "fetch", "mv", "rm", "cherry-pick",
    "shortlog", "reflog", "remote", "push", "reset",
}
_EXE = re.compile(r"(\.exe|\.cmd|\.bat)$", re.IGNORECASE)


def _tokens(segment: str) -> list[str]:
    return [t.strip("\"'") for t in re.findall(r'"[^"]*"|\'[^\']*\'|\S+', segment)]


def _split(command: str) -> list[str]:
    return [s.strip() for s in re.split(r"\r?\n|&&|\|\||;|\|", command) if s.strip()]


def _head(token: str) -> str:
    name = re.split(r"[\\/]", token)[-1]
    return _EXE.sub("", name).lower()


def _looks_like_path(tok: str) -> bool:
    return bool(re.match(r"^([a-zA-Z]:|[\\/]|~|\.\.)", tok) or "..\\" in tok or "../" in tok
                or re.search(r"[\\/]\.\.([\\/]|$)", tok))


def _git_ok(args: list[str]) -> str | None:
    """None when the git call is allowed, else the reason to ask."""
    if not args:
        return None
    sub, rest = args[0].lower(), [a.lower() for a in args[1:]]
    if sub.startswith("-"):
        return f"git option {args[0]} before the subcommand"
    if sub not in _GIT_OK:
        return f"git {sub}"
    if any(a.startswith("--upload-pack") or a.startswith("--receive-pack") or a.startswith("--exec") for a in rest):
        return "git with a pack/exec program"
    if sub == "remote" and rest not in ([], ["-v"]) and not (rest[:1] == ["get-url"]):
        return "git remote change"
    if sub == "branch" and any(a in ("-d", "-D", "--delete", "-m", "-M", "--move") or a.lower() == "-d" for a in args[1:]):
        return "git branch delete/rename"
    if sub == "reset" and "--hard" in rest:
        return "git reset --hard"
    if sub == "worktree" and rest[:1] not in (["list"],):
        return "git worktree change"
    if sub == "push":
        plain = [a for a in args[1:] if not a.startswith("-")]
        flags = [a for a in rest if a.startswith("-")]
        if any(f not in ("-u", "--set-upstream") for f in flags):
            return "git push with flags"
        if len(plain) != 2 or plain[0] != "origin" or not plain[1].startswith("hub/") or ":" in plain[1] or "+" in plain[1]:
            return "git push other than origin hub/<branch>"
    return None


def _command_ok(command: str, cwd: str, workdir: Path, readable: list[Path]) -> str | None:
    """None when the whole command line is allowed, else the reason to ask."""
    low = command.lower()
    for needle, why in _FORBIDDEN:
        if needle in low:
            return why
    if re.search(r"(^|[^&])&([^&]|$)", command):
        return "background / call operator"
    segments = _split(command)
    if not segments:
        return "empty command"
    for seg in segments:
        toks = _tokens(seg)
        if not toks:
            continue
        head, args = _head(toks[0]), toks[1:]
        if any(is_secret(t) for t in toks):
            return "touches a secret file"
        if head == "git":
            why = _git_ok(args)
            if why:
                return why
        elif head in ("python", "python3", "py"):
            if not args or args[0] in ("-c", "-") or args[0].startswith("-c"):
                return "inline python"
            if args[0] == "-m" and len(args) > 1 and args[1] in ("pip", "venv", "http.server", "ensurepip"):
                return f"python -m {args[1]}"
        elif head in ("pytest", "py.test"):
            pass
        elif head in ("sh", "bash"):
            if not args or args[0].startswith("-"):
                return f"{head} with inline code"
        elif head == "npm":
            if not args or args[0] not in ("test", "t", "run", "run-script"):
                return f"npm {args[0] if args else ''}".strip()
        elif head == "node":
            if not args or args[0] in ("-e", "--eval", "-p", "--print"):
                return "inline node"
        elif head in _READERS:
            pass
        elif head in _WRITERS:
            pass
        else:
            return f"unknown command {head!r}"
        roots = [workdir, *readable] if head in _READERS else [workdir]
        for tok in args:
            value = tok.split("=", 1)[1] if tok.startswith("-") and "=" in tok else tok
            if value.startswith("-") or not value:
                continue
            if _looks_like_path(value) and not _inside(_resolve(value, Path(cwd)), roots):
                return f"path outside the project: {value}"
            if head in _WRITERS and _resolve(value, Path(cwd)) == _norm(workdir):
                return "changes the whole project folder"
    return None


# ---------------------------------------------------------------- the judge


def judge(tool: dict[str, Any], *, workdir: Path, readable: Iterable[Path] = ()) -> Verdict:
    """Decide one permission request (the ACP tool call dict). ok=False means: ask the owner."""
    if not isinstance(tool, dict):
        return Verdict(False, "no tool details")
    tool = tool.get("toolCall") if isinstance(tool.get("toolCall"), dict) else tool
    kind = str(tool.get("kind") or "").lower()
    readable = [Path(r) for r in readable]
    if kind in ("read", "search"):
        paths = _tool_paths(tool, workdir) or [_norm(workdir)]
        for p in paths:
            if is_secret(p):
                return Verdict(False, "reads a secret file")
            if not _inside(p, [workdir, *readable]):
                return Verdict(False, f"reads outside the project: {p}")
        return Verdict(True, f"{kind} inside the project")
    if kind == "edit":
        paths = _tool_paths(tool, workdir)
        if not paths:
            return Verdict(False, "edit without a path")
        for p in paths:
            if is_secret(p):
                return Verdict(False, "edits a secret file")
            if not _inside(p, [workdir]):
                return Verdict(False, f"edits outside the project: {p}")
            if re.search(r"(^|\\)\.git(\\|$)", p[len(_norm(workdir)):]):
                return Verdict(False, "edits git internals")
        return Verdict(True, "edit inside the project")
    if kind == "execute":
        raw = tool.get("rawInput") if isinstance(tool.get("rawInput"), dict) else {}
        command = raw.get("command") if isinstance(raw.get("command"), str) else None
        if not command:
            return Verdict(False, "command not shown")
        cwd = _resolve(raw.get("cwd") or str(workdir), workdir)
        if not _inside(cwd, [workdir]):
            return Verdict(False, f"runs outside the project: {cwd}")
        why = _command_ok(command, cwd, workdir, readable)
        return Verdict(why is None, why or "command inside the project")
    return Verdict(False, f"{kind or 'unknown'} tool")
