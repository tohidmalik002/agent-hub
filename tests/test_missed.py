"""Tests for queuing missed Claude sessions at SessionStart (task T-start). Never touches the real home."""
import io
import json
import os
import time
from pathlib import Path

import pytest

from hub import capture, worker

CWD = r"C:\Users\me\Projects\agent-hub"


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    h = tmp_path / "hubhome"
    monkeypatch.setenv("HUB_HOME", str(h))
    monkeypatch.setenv("HOME", str(tmp_path / "fakehome"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "fakehome"))
    return h


@pytest.fixture
def projects(tmp_path):
    return tmp_path / "projects"


def folder_for(projects: Path, cwd: str) -> Path:
    f = projects / capture.re.sub(r"[^A-Za-z0-9]", "-", os.path.abspath(cwd))
    f.mkdir(parents=True, exist_ok=True)
    return f


def session(folder: Path, sid: str, age_days: float = 0, text: str = "{}\n") -> Path:
    p = folder / f"{sid}.jsonl"
    p.write_text(text, encoding="utf-8")
    t = time.time() - age_days * 86_400
    os.utime(p, (t, t))
    return p


def handle(home: Path, sid: str, mtime: float) -> None:
    home.mkdir(parents=True, exist_ok=True)
    (home / "handled.json").write_text(json.dumps({f"claude:{sid}": {"mtime": mtime, "at": "x"}}),
                                       encoding="utf-8")


def queued(home: Path) -> list[dict]:
    return [json.loads(p.read_text(encoding="utf-8")) for p in capture.pending(home / "queue")]


def test_folder_name_matches_claude_layout():
    if os.name == "nt":
        assert capture.re.sub(r"[^A-Za-z0-9]", "-", os.path.abspath(CWD)) == "C--Users-me-Projects-agent-hub"


def test_missed_session_is_returned(home, projects, tmp_path):
    cwd = str(tmp_path / "proj")
    f = folder_for(projects, cwd)
    p = session(f, "s1")
    assert capture.missed_sessions(cwd, projects_dir=projects) == [("s1", p)]


def test_handled_session_is_skipped(home, projects, tmp_path):
    cwd = str(tmp_path / "proj")
    p = session(folder_for(projects, cwd), "s1")
    handle(home, "s1", p.stat().st_mtime)
    assert capture.missed_sessions(cwd, projects_dir=projects) == []


def test_grown_session_is_returned_again(home, projects, tmp_path):
    cwd = str(tmp_path / "proj")
    p = session(folder_for(projects, cwd), "s1")
    handle(home, "s1", p.stat().st_mtime - 60)
    assert capture.missed_sessions(cwd, projects_dir=projects) == [("s1", p)]


def test_current_and_old_sessions_are_skipped(home, projects, tmp_path):
    cwd = str(tmp_path / "proj")
    f = folder_for(projects, cwd)
    session(f, "current")
    session(f, "old", age_days=8)
    keep = session(f, "recent", age_days=6)
    assert capture.missed_sessions(cwd, current="current", projects_dir=projects) == [("recent", keep)]


def test_errors_return_empty(home, projects, tmp_path):
    assert capture.missed_sessions(str(tmp_path / "nowhere"), projects_dir=projects) == []
    cwd = str(tmp_path / "proj")
    p = session(folder_for(projects, cwd), "s1")
    home.mkdir(parents=True)
    (home / "handled.json").write_text("not json", encoding="utf-8")
    assert capture.missed_sessions(cwd, projects_dir=projects) == [("s1", p)]
    assert capture.missed_sessions(None, projects_dir=projects) == []  # type: ignore[arg-type]


def test_start_hook_queues_missed_sessions(home, projects, tmp_path, monkeypatch):
    cwd = str(tmp_path / "proj")
    f = folder_for(projects, cwd)
    missed = session(f, "missed-1")
    session(f, "now-1")
    real = capture.missed_sessions
    monkeypatch.setattr(capture, "missed_sessions",
                        lambda c, current=None: real(c, current=current, projects_dir=projects))
    stdin = json.dumps({"session_id": "now-1", "cwd": cwd, "hook_event_name": "SessionStart"})
    monkeypatch.setattr(capture.sys, "stdin", io.TextIOWrapper(io.BytesIO(stdin.encode("utf-8"))))

    assert capture.hook_main(["--from", "claude", "--start"]) == 0
    items = queued(home)
    assert len(items) == 1
    assert items[0]["session_id"] == "missed-1"
    assert items[0]["transcript_path"] == str(missed)
    assert items[0]["cwd"] == cwd
    assert items[0]["reason"] == "missed"


@pytest.mark.parametrize("stdin", ["", "garbage", "[]", '{"session_id": "x"}'])
def test_start_hook_bad_input_exits_zero(home, stdin):
    assert capture.start_main("claude", stdin) == 0
    assert queued(home) == []


def test_worker_records_trivial_session_as_handled(home, projects, tmp_path):
    proj = tmp_path / "proj"
    (proj / ".hub").mkdir(parents=True)
    f = folder_for(projects, str(proj))
    tpath = session(f, "triv-1", text=json.dumps(
        {"type": "user", "message": {"role": "user", "content": "hi"}}) + "\n")
    item = capture.enqueue("claude", {"session_id": "triv-1", "transcript_path": str(tpath), "cwd": str(proj)})

    calls = []
    assert worker.process(item, lambda s, t: calls.append(t) or "") == "skipped"
    assert calls == []
    data = json.loads((home / "handled.json").read_text(encoding="utf-8"))
    assert data["claude:triv-1"]["mtime"] == tpath.stat().st_mtime
    assert data["claude:triv-1"]["at"].endswith("Z")
    assert not list(home.glob(".handled*.tmp"))
    assert capture.missed_sessions(str(proj), projects_dir=projects) == []
