"""Derived files: regenerated from source files, never merged, one writer each."""
from __future__ import annotations

import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from .entries import kind_dir, list_entries

STATE_MAX_LINES = 30


def _write(path: Path, lines: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "\n".join(lines) + "\n"
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        os.replace(tmp, path)  # atomic: readers see the old file or the new one, never a partial write
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def rebuild_index(root: Path, kind: str = "journal", max_lines: int = 200) -> Path:
    """Regenerate root/<dir>/INDEX.md from the entry files: one line per entry, newest first.

    The file holds at most `max_lines` lines; past that the oldest entries collapse into "… N older".
    """
    if max_lines < 3:
        raise ValueError("max_lines must be at least 3 (header, one entry, '… N older')")
    base = Path(root) / kind_dir(kind)
    entries = list_entries(root, kind)
    lines = [f"# {kind.capitalize()} index (derived from the entry files; regenerated, never edit by hand)"]
    room = max_lines - 1
    shown = entries if len(entries) <= room else entries[: room - 1]
    for e in shown:
        rel = e.path.relative_to(base).as_posix()
        tags = "".join(f" · #{t}" for t in e.tags)
        lines.append(f"- {e.created:%Y-%m-%d} · {e.title} · {rel}{tags}")
    if len(shown) < len(entries):
        lines.append(f"… {len(entries) - len(shown)} older")
    path = base / "INDEX.md"
    _write(path, lines)
    return path


def _bullets(items: list[str]) -> list[str]:
    clean = [" ".join(str(i).split()) for i in items]
    clean = [c for c in clean if c]
    return [f"- {c}" for c in clean] or ["- (none)"]


def write_state(root: Path, *, now: list[str], next: list[str], blocked: list[str], by: str,
                when: datetime | None = None) -> Path:
    """Rewrite root/state.md (now / next / blocked). Raises ValueError, writing nothing, past 30 lines."""
    when = when or datetime.now(timezone.utc)
    lines = [
        f"# State (updated {when:%Y-%m-%d} by {' '.join(by.split())})",
        "",
        "## Now", *_bullets(now),
        "",
        "## Next", *_bullets(next),
        "",
        "## Blocked / needs you", *_bullets(blocked),
    ]
    if len(lines) > STATE_MAX_LINES:
        raise ValueError(f"state.md would be {len(lines)} lines (max {STATE_MAX_LINES}); summarize harder")
    path = Path(root) / "state.md"
    _write(path, lines)
    return path
