"""Outbox: local first, GitHub in the background; nothing waits on it.

Writers enqueue changed paths as small JSON jobs; `sync` later commits them as one batch and pushes.

Safety rules (the repo may be the user's own project repo, and sync runs unattended):
- Never touch a repo mid-operation (rebase, merge, cherry-pick, revert) or on a detached HEAD.
- Commit through a private index, so the user's staged changes are never swept in, and scan the exact
  bytes being committed (not the working tree, which can change between scan and commit).
- Only move or push the branch when every outgoing commit is the outbox's own (trailer `Hub-Outbox:`),
  the outgoing diff scans clean, and a needed rebase can run on a clean tree. Otherwise commit locally
  and report why nothing was pushed; the next sync retries.
- Abort only a rebase this sync started. One sync per repo at a time (lock file).

A job leaves the queue once its changes are in a local commit; unpushed hub commits are pushed by later syncs.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

from .derived import rebuild_index
from .entries import KIND_DIRS, hub_home
from .secrets import scan_secrets
from .ulid import new_ulid

_DIR_KINDS = {d: k for k, d in KIND_DIRS.items()}
_GIT_TIMEOUT = 120
_LOCK_STALE_S = 15 * 60
_EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
TRAILER = "Hub-Outbox"
_INDEX_HEADER = "index (derived from the entry files"
_STATE_HEADER = "# State (updated "
GITATTRIBUTES_LINES = (
    "journal/** merge=union",
    "chats/** merge=union",
    # Indexes are derived: a conflict must surface so sync can regenerate them. Without these lines the
    # union rule above would silently splice two indexes together.
    "journal/INDEX.md -merge",
    "chats/INDEX.md -merge",
)


class GitError(RuntimeError):
    """A git command failed."""


@dataclass
class SyncResult:
    committed: int  # jobs whose changes are now in a local commit (removed from the queue)
    pushed: bool
    blocked: list[str] = field(default_factory=list)  # "<job>: <reason>"; those jobs stay queued
    error: str | None = None  # why nothing (more) was pushed, if anything went wrong


def _git(repo: Path, *args: str, check: bool = True, env: dict[str, str] | None = None,
         stdin: str | None = None) -> subprocess.CompletedProcess[str]:
    full_env = {**os.environ, "GIT_TERMINAL_PROMPT": "0",  # background: never wait for a password prompt
                "GIT_LITERAL_PATHSPECS": "1",  # a file named "*.md" or ":(top)x" means just that file
                **(env or {})}
    full_env.setdefault("GIT_SSH_COMMAND", "ssh -o BatchMode=yes")
    try:
        p = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", env=full_env, timeout=_GIT_TIMEOUT, input=stdin)
    except subprocess.TimeoutExpired:
        raise GitError(f"git {' '.join(args[:2])}: timed out after {_GIT_TIMEOUT}s") from None
    if check and p.returncode != 0:
        detail = (p.stderr.strip() or p.stdout.strip()).splitlines()
        raise GitError(f"git {' '.join(args[:2])}: {' / '.join(detail[-3:]) or f'exit {p.returncode}'}")
    return p


def find_repo(path: Path) -> Path | None:
    """The top folder of the git work tree containing `path`, or None if it isn't in one."""
    start = Path(path)
    p = _git(start if start.is_dir() else start.parent, "rev-parse", "--show-toplevel", check=False)
    return Path(p.stdout.strip()).resolve() if p.returncode == 0 else None


def ensure_gitattributes(repo: Path) -> None:
    """Add the union-merge lines for journal/ and chats/ (and the INDEX overrides) to .gitattributes once."""
    path = Path(repo) / ".gitattributes"
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    have = {line.strip() for line in text.splitlines()}
    missing = [line for line in GITATTRIBUTES_LINES if line not in have]
    if not missing:
        return
    if text and not text.endswith("\n"):
        text += "\n"
    path.write_text(text + "\n".join(missing) + "\n", encoding="utf-8", newline="\n")


def repo_key(repo: Path) -> str:
    """Queue folder name for a repo: folder name plus a hash of its full path (two repos never share)."""
    resolved = str(Path(repo).resolve())
    norm = resolved.lower() if os.name == "nt" else resolved
    return f"{Path(resolved).name}-{hashlib.sha1(norm.encode('utf-8')).hexdigest()[:10]}"


@dataclass
class _Job:
    file: Path
    paths: list[str]
    message: str


class _Lock:
    """O_EXCL lock file; a lock older than _LOCK_STALE_S is taken over (its holder died)."""

    def __init__(self, path: Path):
        self.path = path
        self.held = False

    def __enter__(self) -> "_Lock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        for _ in range(2):
            try:
                os.close(os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
                self.held = True
                return self
            except FileExistsError:
                try:
                    if time.time() - self.path.stat().st_mtime > _LOCK_STALE_S:
                        self.path.unlink(missing_ok=True)
                        continue
                except FileNotFoundError:
                    continue
                break
        return self

    def __exit__(self, *exc: object) -> None:
        if self.held:
            self.path.unlink(missing_ok=True)


class Outbox:
    """Queue of pending commits for one git repo; see module docstring."""

    def __init__(self, repo: Path, queue_dir: Path | None = None):
        self.repo = Path(repo).resolve()
        self.queue_dir = Path(queue_dir) if queue_dir is not None else hub_home() / "outbox" / repo_key(self.repo)

    def enqueue(self, paths: list[Path], message: str) -> Path:
        """Queue `paths` (files inside the repo; relative ones are taken from the repo root) for the next sync."""
        if not message.strip():
            raise ValueError("commit message is empty")
        rels: list[str] = []
        for p in paths:
            full = (Path(p) if Path(p).is_absolute() else self.repo / p).resolve()
            try:
                rel = full.relative_to(self.repo)
            except ValueError:
                raise ValueError(f"{p} is outside the repo {self.repo}") from None
            if not rel.parts or rel.parts[0] == ".git":
                raise ValueError(f"{p}: not a file in the repo")
            if full.is_dir():
                raise ValueError(f"{p} is a folder; enqueue the files")
            rels.append(rel.as_posix())
        if not rels:
            raise ValueError("no paths to enqueue")
        self.queue_dir.mkdir(parents=True, exist_ok=True)
        job = self.queue_dir / f"{new_ulid()}.json"
        tmp = job.with_suffix(".tmp")
        data = {"repo": str(self.repo), "paths": rels, "message": message,
                "queued_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        tmp.write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8", newline="\n")
        os.replace(tmp, job)  # atomic: sync never sees a half-written job
        return job

    def pending(self) -> list[Path]:
        """Queued job files, oldest first."""
        return sorted(self.queue_dir.glob("*.json")) if self.queue_dir.is_dir() else []

    def sync(self, push: bool = True) -> SyncResult:
        """Commit all clean queued jobs as one batch, then (push=True) rebase onto upstream and push.

        Blocked jobs (possible secret, bad path, other repo) stay queued and are reported. push=False commits
        locally only. Never raises for git problems: they come back in SyncResult.error.
        """
        with _Lock(self.queue_dir / ".sync.lock") as lock:
            if not lock.held:
                return SyncResult(0, False, [], "another sync is running for this repo")
            blocked: list[str] = []
            try:
                self._preflight()
                jobs = self._load_jobs(blocked)
                done = self._commit(jobs, blocked)
            except GitError as e:
                return SyncResult(0, False, blocked, str(e))
            for job in done:
                job.file.unlink(missing_ok=True)
            pushed, error = False, None
            if push:
                try:
                    pushed = self._push()
                except GitError as e:
                    error = str(e)
            return SyncResult(len(done), pushed, blocked, error)

    # --- loading and committing ----------------------------------------------------------------------

    def _preflight(self) -> None:
        for name in ("rebase-merge", "rebase-apply", "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD"):
            if self._git_path(name).exists():
                raise GitError(f"repo is in the middle of a git operation ({name}); sync skipped, nothing touched")
        if _git(self.repo, "symbolic-ref", "-q", "HEAD", check=False).returncode != 0:
            raise GitError("detached HEAD; sync skipped (check out a branch)")

    def _git_path(self, name: str) -> Path:
        p = Path(_git(self.repo, "rev-parse", "--git-path", name).stdout.strip())
        return p if p.is_absolute() else self.repo / p

    def _load_jobs(self, blocked: list[str]) -> list[_Job]:
        jobs: list[_Job] = []
        for jf in self.pending():
            try:
                raw = json.loads(jf.read_text(encoding="utf-8"))
                job = _Job(jf, [str(p) for p in raw["paths"]], str(raw["message"]))
                owner = raw.get("repo")
            except (OSError, ValueError, KeyError, TypeError) as e:
                blocked.append(f"{jf.name}: unreadable job ({e})")
                continue
            if owner is not None and repo_key(Path(owner)) != repo_key(self.repo):
                blocked.append(f"{jf.name}: job belongs to another repo")
                continue
            bad = [p for p in job.paths if not _safe_rel(p)]
            if bad:
                blocked.append(f"{jf.name}: bad path {bad[0]!r}")
                continue
            if any((self.repo / p).is_dir() for p in job.paths):
                blocked.append(f"{jf.name}: a queued path is now a folder")
                continue
            msg_hits = scan_secrets(job.message)
            if msg_hits:
                blocked.append(f"{jf.name}: message:" + "; ".join(f"{f.line} {f.kind} {f.excerpt}" for f in msg_hits))
                continue
            jobs.append(job)
        if jobs:
            ignored = self._ignored(sorted({p for j in jobs for p in j.paths}))
            if ignored:
                keep = []
                for j in jobs:
                    hit = [p for p in j.paths if p in ignored]
                    if hit:
                        blocked.append(f"{j.file.name}: {hit[0]} is gitignored")
                    else:
                        keep.append(j)
                jobs = keep
        return jobs

    def _ignored(self, paths: list[str]) -> set[str]:
        p = _git(self.repo, "check-ignore", "-z", "--stdin", check=False, stdin="\0".join(paths) + "\0",
                 env={"GIT_LITERAL_PATHSPECS": "0"})  # check-ignore takes paths, not pathspecs
        return {x for x in p.stdout.split("\0") if x} if p.returncode == 0 else set()

    def _head(self) -> str | None:
        p = _git(self.repo, "rev-parse", "-q", "--verify", "HEAD^{commit}", check=False)
        return p.stdout.strip() if p.returncode == 0 else None

    def _commit(self, jobs: list[_Job], blocked: list[str]) -> list[_Job]:
        """Commit the jobs' paths through a private index. Returns the jobs now fully in HEAD."""
        if not jobs:
            return []
        head = self._head()
        tracked = set(_git(self.repo, "ls-tree", "-r", "-z", "--name-only", head).stdout.split("\0")) if head else set()
        ready: list[_Job] = []
        for j in jobs:  # a path that's gone is a deletion if tracked; otherwise the job can't be done
            lost = [p for p in j.paths if not (self.repo / p).exists() and p not in tracked]
            if lost:
                blocked.append(f"{j.file.name}: {lost[0]} is missing and was never committed")
            else:
                ready.append(j)
        index = self._git_path("hub-outbox-index")
        env = {"GIT_INDEX_FILE": str(index)}
        try:
            for _ in range(len(ready) + 1):  # each round drops the jobs whose staged bytes hold a secret
                if not ready:
                    return []
                paths = sorted({p for j in ready for p in j.paths})
                index.unlink(missing_ok=True)
                _git(self.repo, "read-tree", *([head] if head else ["--empty"]), env=env)
                _git(self.repo, "add", "-A", "--", *paths, env=env)
                leaks = self._scan_staged(paths, env)
                if not leaks:
                    break
                keep = []
                for j in ready:
                    hits = [leaks[p] for p in j.paths if p in leaks]
                    if hits:
                        blocked.append(f"{j.file.name}: " + "; ".join(hits))
                    else:
                        keep.append(j)
                ready = keep
            if _git(self.repo, "diff", "--cached", "--quiet", head or _EMPTY_TREE, env=env,
                    check=False).returncode == 0:
                return ready  # already committed by an earlier sync
            tree = _git(self.repo, "write-tree", env=env).stdout.strip()
            commit = _git(self.repo, "commit-tree", tree, *(["-p", head] if head else []),
                          stdin=self._message(ready)).stdout.strip()
            # compare-and-swap: if the user committed meanwhile, fail rather than drop their commit
            _git(self.repo, "update-ref", "-m", "hub outbox", "HEAD", commit, head or "0" * 40)
        finally:
            index.unlink(missing_ok=True)
        # bring the user's index in line with the new commit for these paths only
        _git(self.repo, "reset", "-q", "--", *paths, check=False)
        return ready

    def _scan_staged(self, paths: list[str], env: dict[str, str]) -> dict[str, str]:
        listed = _git(self.repo, "ls-files", "-z", "--", *paths, env=env).stdout.split("\0")
        leaks: dict[str, str] = {}
        for rel in (p for p in listed if p):
            text = _git(self.repo, "show", f":{rel}", env=env).stdout  # the exact bytes to be committed
            found = scan_secrets(text)
            if found:
                leaks[rel] = "; ".join(f"{rel}:{f.line} {f.kind} {f.excerpt}" for f in found)
        return leaks

    def _message(self, jobs: list[_Job]) -> str:
        messages = list(dict.fromkeys(j.message.strip() for j in jobs))
        msg = messages[0] if len(messages) == 1 else (
            f"hub: {len(messages)} updates\n\n" + "\n".join(f"- {m.splitlines()[0]}" for m in messages))
        return f"{msg}\n\n{TRAILER}: {repo_key(self.repo)}\n"

    # --- pushing -------------------------------------------------------------------------------------

    def _remote(self) -> str | None:
        names = _git(self.repo, "remote").stdout.split()
        return ("origin" if "origin" in names else names[0]) if names else None

    def _push(self) -> bool:
        """Push unpushed hub commits. Returns True if something was pushed."""
        remote = self._remote()
        if remote is None:
            return False
        branch = _git(self.repo, "symbolic-ref", "--short", "HEAD").stdout.strip()
        upstream = _git(self.repo, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}",
                        check=False).stdout.strip() or None
        _git(self.repo, "fetch", "-q", remote)
        target = upstream or (f"{remote}/{branch}" if _git(
            self.repo, "rev-parse", "-q", "--verify", f"refs/remotes/{remote}/{branch}", check=False
        ).returncode == 0 else None)
        outgoing = _git(self.repo, "rev-list", "HEAD", *([f"^{target}"] if target else [])).stdout.split()
        if not outgoing:
            return False
        foreign = [c for c in outgoing if f"{TRAILER}: " not in _git(self.repo, "log", "-1", "--format=%B", c).stdout]
        if foreign:
            raise GitError(f"not pushed: the branch has {len(foreign)} unpushed commit(s) that aren't the hub's; "
                           "push them yourself and the hub commits go with them")
        self._scan_outgoing(target)
        if target and _git(self.repo, "merge-base", "--is-ancestor", target, "HEAD", check=False).returncode != 0:
            if _git(self.repo, "status", "--porcelain", "--untracked-files=no").stdout.strip():
                raise GitError("not pushed: upstream moved and the working tree has uncommitted changes; "
                               "will retry when it is clean")
            self._rebase(target)
            self._scan_outgoing(target)
        if upstream:
            _git(self.repo, "push", "-q", remote, f"HEAD:{upstream.split('/', 1)[1]}")
        else:
            _git(self.repo, "push", "-q", "-u", remote, f"HEAD:refs/heads/{branch}")
        return True

    def _scan_outgoing(self, target: str | None) -> None:
        diff = _git(self.repo, "diff", "-U0", "--no-color", "--no-ext-diff", target or _EMPTY_TREE, "HEAD").stdout
        added = "\n".join(ln[1:] for ln in diff.splitlines() if ln.startswith("+") and not ln.startswith("+++"))
        found = scan_secrets(added)
        if found:
            raise GitError("not pushed: outgoing changes contain a possible secret ("
                           + ", ".join(sorted({f.kind for f in found})) + ")")

    def _rebase(self, target: str) -> None:
        """Rebase HEAD onto target, settling derived-file conflicts; abort (only this rebase) on anything else."""
        try:
            p = _git(self.repo, "-c", "core.editor=true", "rebase", "-q", target, check=False)
            for _ in range(100):  # each stop is one replayed hub commit; bounded so a bug can't loop forever
                if p.returncode == 0:
                    return
                if not self._rebasing():
                    raise GitError(f"git rebase: {(p.stderr.strip() or p.stdout.strip()) or 'failed'}")
                out = _git(self.repo, "diff", "--name-only", "-z", "--diff-filter=U").stdout
                conflicted = [c for c in out.split("\0") if c]
                if not conflicted:
                    raise GitError(f"rebase stopped without a conflict: {p.stderr.strip() or p.stdout.strip()}")
                for rel in conflicted:
                    if not self._resolve_derived(rel):
                        raise GitError(f"merge conflict in {rel} (not a derived file); rebase aborted")
                _git(self.repo, "add", "--", *conflicted)
                p = _git(self.repo, "-c", "core.editor=true", "rebase", "--continue", check=False)
            raise GitError("rebase did not finish")
        except (GitError, OSError, ValueError) as e:
            if self._rebasing():
                _git(self.repo, "rebase", "--abort", check=False)
            raise GitError(str(e)) from None

    def _rebasing(self) -> bool:
        return self._git_path("rebase-merge").exists() or self._git_path("rebase-apply").exists()

    def _stage_text(self, stage: int, rel: str) -> str:
        p = _git(self.repo, "show", f":{stage}:{rel}", check=False)
        return p.stdout if p.returncode == 0 else ""

    def _resolve_derived(self, rel: str) -> bool:
        """Settle a conflict in a hub-derived file. Returns False if `rel` isn't one we wrote."""
        path = PurePosixPath(rel)
        ours, theirs = self._stage_text(2, rel), self._stage_text(3, rel)  # rebase: 3 = the hub commit replayed
        first = (theirs or ours).split("\n", 1)[0]
        if path.name == "INDEX.md" and path.parent.name in _DIR_KINDS and _INDEX_HEADER in first:
            # The work tree holds both sides' entry files (unique names never conflict): rebuild from them.
            rebuild_index(self.repo / path.parent.parent, _DIR_KINDS[path.parent.name])
            return True
        if path.name == "state.md" and theirs.startswith(_STATE_HEADER) and ours.startswith(_STATE_HEADER):
            # One writer: the replayed hub commit is this writer, so its version wins.
            (self.repo / rel).write_text(theirs, encoding="utf-8", newline="\n")
            return True
        return False


def _safe_rel(rel: str) -> bool:
    p = PurePosixPath(rel)
    return bool(rel) and not p.is_absolute() and ":" not in p.parts[0] and ".." not in p.parts \
        and p.parts[0] != ".git" and "\\" not in rel
