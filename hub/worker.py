"""Queue worker: turns captured sessions (HUB_HOME/queue/*.json) into project journal entries (task 3, part 2)."""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Callable

from .capture import SOURCES, SessionDigest, Summarizer, digest, hub_home, pending, read_transcript
from .hubwrite import SecretFound, rebuild_index, write_entry

Runner = Callable[..., subprocess.CompletedProcess]
# Quiet period in seconds before a session item is processed: OpenCode's session.idle fires every turn,
# while Claude's SessionEnd is final.
QUIET_S: dict[str, int] = {"claude": 0, "opencode": 900, "codex": 0}
_EXPORT_TIMEOUT = 60
_MAX_ATTEMPTS = 3


def find_project_root(cwd: Path) -> Path | None:
    """Walk up from `cwd` to the first folder that contains a `.hub/` folder; None if there is none."""
    here = Path(cwd).resolve()
    for d in (here, *here.parents):
        if (d / ".hub").is_dir():
            return d
    return None


def export_opencode(session_id: str, runner: Runner | None = None) -> Path:
    """Export an OpenCode session to a temporary JSON file with `opencode export <session_id>`.

    `runner` defaults to `subprocess.run` (tests inject a fake). The caller deletes the returned file.
    Raises RuntimeError when the command fails, times out, or does not return valid JSON.
    """
    run = runner or subprocess.run
    cmd = ["opencode", "export", session_id]
    try:
        proc = run(cmd, capture_output=True, timeout=_EXPORT_TIMEOUT)
    except subprocess.TimeoutExpired as e:
        raise RuntimeError(f"opencode export timed out after {_EXPORT_TIMEOUT}s") from e
    except OSError as e:
        raise RuntimeError(f"cannot run opencode export: {e}") from e
    out, err = proc.stdout, proc.stderr
    if isinstance(out, bytes):
        out = out.decode("utf-8", errors="replace")
    if isinstance(err, bytes):
        err = err.decode("utf-8", errors="replace")
    if proc.returncode != 0:
        raise RuntimeError(f"opencode export exited {proc.returncode}: {(err or '').strip()[-1000:]}")
    if not isinstance(out, str) or not out.strip():
        raise RuntimeError(f"opencode export returned nothing: {(err or '').strip()[-1000:]}")
    try:
        json.loads(out)
    except ValueError as e:
        raise RuntimeError(f"opencode export returned invalid JSON: {e}") from e
    fd, name = tempfile.mkstemp(prefix="hub-opencode-", suffix=".json")
    path = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(out)
    except Exception:
        path.unlink(missing_ok=True)
        raise
    return path


def _attempts(item: dict) -> int:
    try:
        return int(item.get("attempts") or 0)
    except (TypeError, ValueError):
        return 0


def _write_item(path: Path, item: dict) -> None:
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(json.dumps(item, ensure_ascii=False), encoding="utf-8", newline="\n")
    os.replace(tmp, path)


def _move(item_path: Path, target_dir: Path) -> Path:
    target_dir.mkdir(parents=True, exist_ok=True)
    dest = target_dir / item_path.name
    os.replace(item_path, dest)
    return dest


def _captured_at(item: dict, path: Path) -> datetime:
    raw = item.get("captured_at")
    if isinstance(raw, str) and raw:
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
        except ValueError:
            pass
    try:
        return datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
    except OSError:
        return datetime.now(timezone.utc)


def _is_newest(queue: Path, item_path: Path, source: str, session_id: str) -> bool:
    newest: Path | None = None
    for p in pending(queue):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and data.get("source") == source and data.get("session_id") == session_id:
            newest = p
    return newest is not None and newest.resolve() == item_path.resolve()


def _short_error(exc: BaseException) -> str:
    text = " ".join(f"{type(exc).__name__}: {exc}".split())
    return text if len(text) <= 500 else text[:499] + "…"


def _safe_relative(raw: object) -> str | None:
    if not isinstance(raw, str):
        return None
    p = PurePosixPath(raw.strip().replace("\\", "/"))
    parts = p.parts
    if not parts or p.is_absolute() or p.anchor or ".." in parts:
        return None
    if len(parts[0]) == 2 and parts[0][1] == ":" and parts[0][0].isalpha():
        return None
    if parts[0].startswith("~"):
        return None
    rel = p.as_posix()
    return None if rel in ("", ".") else rel


def _body(d: SessionDigest) -> str:
    body = d.summary.rstrip("\n")
    files: list[str] = []
    seen: set[str] = set()
    for raw in d.files:
        rel = _safe_relative(raw)
        if rel and rel not in seen:
            seen.add(rel)
            files.append(rel)
    if files:
        body += "\n\nFiles: " + ", ".join(files)
    return body


def _transcript_mtime(raw: object) -> float | None:
    try:
        return Path(raw).stat().st_mtime if isinstance(raw, str) and raw else None
    except OSError:
        return None


def _mark_handled(source: str, session_id: str, mtime: float | None) -> None:
    """Record a finished session in HUB_HOME/handled.json (read by capture.missed_sessions). Best effort."""
    path = hub_home() / "handled.json"
    try:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                data = {}
        except (OSError, ValueError):
            data = {}
        data[f"{source}:{session_id}"] = {
            "mtime": mtime, "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".handled.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8", newline="\n")
        os.replace(tmp, path)
    except OSError:
        pass


def _fail_retry(item_path: Path, item: dict, message: str) -> str:
    attempts = _attempts(item) + 1
    item["attempts"] = attempts
    item["error"] = message
    try:
        _write_item(item_path, item)
    except OSError:
        pass
    if attempts >= _MAX_ATTEMPTS:
        _move(item_path, item_path.parent / "failed")
    return "failed"


def _fail_terminal(item_path: Path, item: dict, message: str) -> str:
    item["attempts"] = _attempts(item) + 1
    item["error"] = message
    try:
        _write_item(item_path, item)
    except OSError:
        pass
    _move(item_path, item_path.parent / "failed")
    return "failed"


def process(item_path: Path, summarize: Summarizer, runner: Runner | None = None) -> str:
    """Turn one queue item into a journal entry.

    Returns "written", "skipped" (trivial session or no project), "waiting" (not the newest pending item
    for its session, or still inside the quiet period) or "failed". `runner` is the injectable subprocess
    runner for the OpenCode export step (defaults to subprocess.run).
    """
    item_path = Path(item_path)
    queue = item_path.parent
    if queue.name in ("done", "failed") or not item_path.is_file():
        return "skipped"  # already processed / gone
    if (queue / "done" / item_path.name).exists() or (queue / "failed" / item_path.name).exists():
        item_path.unlink(missing_ok=True)
        return "skipped"  # this item file was already handled
    try:
        item = json.loads(item_path.read_text(encoding="utf-8"))
        if not isinstance(item, dict):
            raise ValueError("item is not a JSON object")
    except (OSError, ValueError):
        _move(item_path, queue / "failed")
        return "failed"

    source = item.get("source")
    session_id = item.get("session_id")
    if source not in SOURCES or not isinstance(session_id, str) or not session_id:
        item["error"] = "item is missing a valid source or session_id"
        try:
            _write_item(item_path, item)
        except OSError:
            pass
        _move(item_path, queue / "failed")
        return "failed"

    if not _is_newest(queue, item_path, source, session_id):
        return "waiting"
    quiet = QUIET_S.get(source, 0)
    if quiet > 0:
        age = (datetime.now(timezone.utc) - _captured_at(item, item_path)).total_seconds()
        if age < quiet:
            return "waiting"

    # Stat before reading, so a transcript that grows while we work counts as changed later.
    mtime = _transcript_mtime(item.get("transcript_path"))

    def finished(result: str) -> str:
        _move(item_path, queue / "done")
        _mark_handled(source, session_id, mtime)
        return result

    cwd = item.get("cwd")
    root = find_project_root(Path(cwd)) if isinstance(cwd, str) and cwd else None
    if root is None:
        return finished("skipped")

    exported: Path | None = None
    work = dict(item)
    try:
        if source == "opencode" and not work.get("transcript_path"):
            exported = export_opencode(session_id, runner)
            work["transcript_path"] = str(exported)
        raw_path = work.get("transcript_path")
        if not isinstance(raw_path, str) or not raw_path or not Path(raw_path).is_file():
            return finished("skipped")
        text = read_transcript(source, Path(raw_path))
        if not text.strip():
            return finished("skipped")
        d = digest(work, summarize)
        if d is None:
            return finished("skipped")
        write_entry(root / ".hub", kind="journal", title=d.title, body=_body(d),
                    instance=f"{source}-{session_id[:8]}", tags=d.tags,
                    links=[f"session:{source}:{session_id}"])
        rebuild_index(root / ".hub")
    except SecretFound as e:
        kinds = ", ".join(sorted({f.kind for f in e.findings})) or "secret"
        return _fail_terminal(item_path, item, f"secret found: {kinds}")
    except Exception as e:  # noqa: BLE001 - one bad item must not stop the worker
        return _fail_retry(item_path, item, _short_error(e))
    finally:
        if exported is not None:
            exported.unlink(missing_ok=True)

    return finished("written")


def _sweep(summarize: Summarizer, runner: Runner | None) -> bool:
    progressed = False
    for p in pending(hub_home() / "queue"):
        if not p.is_file():
            continue
        process(p, summarize, runner)
        if not p.exists():
            progressed = True
    return progressed


def run(once: bool = False, interval: int = 30, summarize: Summarizer | None = None,
        runner: Runner | None = None) -> int:
    """Process pending queue items; `once` drains what is ready and returns, otherwise poll every interval."""
    if summarize is None:
        from . import llm

        summarize = llm.default_summarizer
    try:
        while True:
            if _sweep(summarize, runner):
                continue
            if once:
                return 0
            time.sleep(interval)
    except KeyboardInterrupt:
        return 0


def cmd_worker(a: argparse.Namespace) -> int:
    """`hub worker [--once] [--interval N]`."""
    return run(once=a.once, interval=a.interval)


def register(subparsers: argparse._SubParsersAction) -> None:
    """Add the `worker` subcommand to the hub CLI."""
    p = subparsers.add_parser("worker", help="turn queued captured sessions into project journal entries")
    p.add_argument("--once", action="store_true", help="process the queue once and exit")
    p.add_argument("--interval", type=int, default=30, help="seconds between queue scans (default: 30)")
    p.set_defaults(fn=cmd_worker)
