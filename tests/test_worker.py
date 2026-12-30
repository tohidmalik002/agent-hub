"""Tests for hub.worker. No real model or network calls; transcripts are synthetic."""
import argparse
import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from hub import capture, hubwrite, worker


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    h = tmp_path / "hubhome"
    monkeypatch.setenv("HUB_HOME", str(h))
    return h


REPLY = """TITLE: Login page added
TAGS: auth, UI
- Added a login page at web/login.py.
- Styled the form red.
- Next: wire the form to the backend.
"""

REPLY2 = REPLY.replace("Login page added", "Login page styled")


class FakeSummarizer:
    def __init__(self, reply: str = REPLY):
        self.reply = reply
        self.calls: list[tuple[str, str]] = []

    def __call__(self, system: str, text: str) -> str:
        self.calls.append((system, text))
        return self.reply


def claude_rows(proj: Path) -> list[dict]:
    return [
        {"type": "user", "message": {"role": "user", "content": "Please add a login page"}},
        {"type": "assistant", "message": {"role": "assistant", "content": [
            {"type": "text", "text": "Adding the login page with tests and styling. " * 4},
            {"type": "tool_use", "id": "t1", "name": "Write",
             "input": {"file_path": f"{proj.as_posix()}/web/login.py", "content": "BODY"}},
        ]}},
        {"type": "user", "message": {"role": "user", "content": "Now make it red"}},
        {"type": "assistant", "message": {"role": "assistant", "content": [
            {"type": "text", "text": "Done: the login page is red. " * 6},
            {"type": "tool_use", "id": "t2", "name": "Edit",
             "input": {"file_path": f"{proj.as_posix()}/web/login.py", "old": "a", "new": "b"}},
        ]}},
    ]


def transcript(tmp_path: Path, proj: Path, name: str = "t.jsonl") -> Path:
    p = tmp_path / name
    p.write_text("\n".join(json.dumps(r) for r in claude_rows(proj)) + "\n", encoding="utf-8")
    return p


def project(tmp_path: Path, name: str = "proj") -> Path:
    proj = tmp_path / name
    (proj / ".hub").mkdir(parents=True)
    return proj


def passive_claude_item(home: Path, proj: Path, tpath: Path, session_id: str = "abc-12345") -> Path:
    p = capture.enqueue("claude", {"session_id": session_id, "transcript_path": str(tpath), "cwd": str(proj)})
    assert p is not None
    return p


def make_item(home: Path, name: str, **fields) -> Path:
    q = home / "queue"
    q.mkdir(parents=True, exist_ok=True)
    item = {
        "source": "claude",
        "session_id": "abc-12345",
        "transcript_path": None,
        "cwd": None,
        "reason": "exit",
        "captured_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        **fields,
    }
    p = q / f"{name}.json"
    p.write_text(json.dumps(item), encoding="utf-8")
    return p


def opencode_export(proj: Path) -> dict:
    return {
        "info": {"id": "ses_1"},
        "messages": [
            {"info": {"role": "user"}, "parts": [
                {"type": "text", "text": "Please fix the parser bug in src/a.py. " * 5}]},
            {"info": {"role": "assistant"}, "parts": [
                {"type": "tool", "tool": "edit",
                 "state": {"input": {"filePath": f"{proj.as_posix()}/src/a.py"}}},
                {"type": "text", "text": "Fixed the parser and added a regression test. " * 6}]},
            {"info": {"role": "user"}, "parts": [{"type": "text", "text": "Thanks, run the tests again"}]},
            {"info": {"role": "assistant"}, "parts": [
                {"type": "text", "text": "All tests pass and the parser is fixed. " * 6}]},
        ],
    }


# --- find_project_root ----------------------------------------------------------------------------------

def test_find_project_root_walks_up(tmp_path):
    proj = project(tmp_path)
    nested = proj / "a" / "b"
    nested.mkdir(parents=True)
    assert worker.find_project_root(nested) == proj.resolve()
    assert worker.find_project_root(proj) == proj.resolve()
    other = tmp_path / "other"
    other.mkdir()
    assert worker.find_project_root(other) is None


# --- process: claude happy path -------------------------------------------------------------------------

def test_process_claude_writes_entry_moves_item_and_rebuilds_index(home, tmp_path):
    proj = project(tmp_path)
    tpath = transcript(tmp_path, proj)
    item = passive_claude_item(home, proj, tpath)
    fake = FakeSummarizer()

    assert worker.process(item, fake) == "written"
    assert len(fake.calls) == 1
    assert "user: Please add a login page" in fake.calls[0][1]

    entries = hubwrite.list_entries(proj / ".hub", "journal")
    assert len(entries) == 1
    e = entries[0]
    assert e.title == "Login page added"
    assert e.tags == ["auth", "ui"]
    assert e.instance == "claude-abc-1234"
    assert e.links == ["session:claude:abc-12345"]
    assert e.body.startswith("- Added a login page at web/login.py.")
    assert "Files: web/login.py" in e.body
    assert str(proj) not in e.body and proj.as_posix() not in e.body

    index = (proj / ".hub" / "journal" / "INDEX.md").read_text(encoding="utf-8")
    assert "Login page added" in index
    assert e.path.relative_to(proj / ".hub" / "journal").as_posix() in index

    assert not item.exists()
    assert (home / "queue" / "done" / item.name).is_file()
    assert capture.pending() == []

    # re-processing the same item file is a no-op
    assert worker.process(item, fake) == "skipped"
    assert len(fake.calls) == 1
    assert len(hubwrite.list_entries(proj / ".hub", "journal")) == 1


def test_continued_session_writes_new_entry_with_same_link(home, tmp_path):
    proj = project(tmp_path)
    tpath = transcript(tmp_path, proj)

    item1 = passive_claude_item(home, proj, tpath)
    assert worker.process(item1, FakeSummarizer(REPLY)) == "written"
    entry1 = hubwrite.list_entries(proj / ".hub", "journal")[0]
    original = entry1.path.read_text(encoding="utf-8")

    item2 = passive_claude_item(home, proj, tpath)
    assert item2.name != item1.name
    assert worker.process(item2, FakeSummarizer(REPLY2)) == "written"

    entries = hubwrite.list_entries(proj / ".hub", "journal")
    assert len(entries) == 2
    assert {e.title for e in entries} == {"Login page added", "Login page styled"}
    assert all(e.links == ["session:claude:abc-12345"] for e in entries)
    assert entry1.path.read_text(encoding="utf-8") == original  # entries are never rewritten
    assert len({e.path for e in entries}) == 2


def test_trivial_and_missing_transcripts_skip_without_model(home, tmp_path):
    proj = project(tmp_path)
    tiny = tmp_path / "tiny.jsonl"
    tiny.write_text(json.dumps({"type": "user", "message": {"role": "user", "content": "hi"}}) + "\n",
                    encoding="utf-8")
    empty = tmp_path / "empty.jsonl"
    empty.write_text("", encoding="utf-8")
    for tpath in (tiny, empty):
        item = make_item(home, f"item-{tpath.stem}", transcript_path=str(tpath), cwd=str(proj))
        fake = FakeSummarizer()
        assert worker.process(item, fake) == "skipped"
        assert fake.calls == []
        assert (home / "queue" / "done" / item.name).is_file()

    missing = make_item(home, "item-missing", transcript_path=str(tmp_path / "nope.jsonl"), cwd=str(proj))
    assert worker.process(missing, FakeSummarizer()) == "skipped"
    assert (home / "queue" / "done" / missing.name).is_file()
    assert hubwrite.list_entries(proj / ".hub", "journal") == []


def test_no_project_skips(home, tmp_path):
    no_hub = tmp_path / "plain"
    no_hub.mkdir()
    tpath = transcript(tmp_path, no_hub)
    item = make_item(home, "item-noproj", transcript_path=str(tpath), cwd=str(no_hub))
    fake = FakeSummarizer()
    assert worker.process(item, fake) == "skipped"
    assert fake.calls == []
    assert (home / "queue" / "done" / item.name).is_file()

    item2 = make_item(home, "item-nocwd", transcript_path=str(tpath), cwd=None)
    assert worker.process(item2, fake) == "skipped"
    assert fake.calls == []


# --- quiet period, newest pending, opencode export -------------------------------------------------------

def test_quiet_period_for_opencode_exports_then_deletes_temp(home, tmp_path, monkeypatch):
    proj = project(tmp_path)
    item = capture.enqueue("opencode", {"session_id": "ses_1", "cwd": str(proj)})
    assert item is not None and json.loads(item.read_text())["transcript_path"] is None
    exported = opencode_export(proj)
    calls: list[list[str]] = []

    def runner(cmd, **kwargs):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(exported).encode(), stderr=b"")

    fake = FakeSummarizer()
    assert worker.process(item, fake, runner=runner) == "waiting"
    assert calls == [] and fake.calls == [] and item.is_file()
    assert hubwrite.list_entries(proj / ".hub", "journal") == []

    old = (datetime.now(timezone.utc) - timedelta(seconds=1000)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    data = json.loads(item.read_text(encoding="utf-8"))
    data["captured_at"] = old
    item.write_text(json.dumps(data), encoding="utf-8")

    orig_export = worker.export_opencode
    temp_paths: list[Path] = []

    def spy_export(session_id, runner=None):
        p = orig_export(session_id, runner=runner)
        temp_paths.append(p)
        return p

    monkeypatch.setattr(worker, "export_opencode", spy_export)
    assert worker.process(item, fake, runner=runner) == "written"
    assert calls == [["opencode", "export", "ses_1"]]
    assert len(temp_paths) == 1 and not temp_paths[0].exists()

    entries = hubwrite.list_entries(proj / ".hub", "journal")
    assert len(entries) == 1
    e = entries[0]
    assert e.links == ["session:opencode:ses_1"]
    assert e.instance == "opencode-ses-1"
    assert "Files: src/a.py" in e.body
    assert not item.exists() and (home / "queue" / "done" / item.name).is_file()


def test_oldest_pending_item_waits_for_newest_same_session(home, tmp_path):
    proj = project(tmp_path)
    tpath = transcript(tmp_path, proj)
    p1 = make_item(home, "00000000000000000000000001", transcript_path=str(tpath), cwd=str(proj))
    p2 = make_item(home, "00000000000000000000000002", transcript_path=str(tpath), cwd=str(proj))
    fake = FakeSummarizer()

    assert worker.process(p1, fake) == "waiting"
    assert p1.is_file() and fake.calls == []
    assert worker.process(p2, fake) == "written"
    assert not p2.exists()
    assert worker.process(p1, fake) == "written"  # now newest; later item writes a new linked entry
    assert len(hubwrite.list_entries(proj / ".hub", "journal")) == 2


def test_export_opencode_runner_and_errors():
    def ok(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 0, stdout=b'{"messages": []}', stderr=b"")

    p = worker.export_opencode("ses_x", runner=ok)
    assert p.is_file() and json.loads(p.read_text(encoding="utf-8")) == {"messages": []}
    p.unlink()

    cases = [
        (subprocess.CompletedProcess([], 1, stdout=b"", stderr=b"boom"), "exited 1: .*boom"),
        (subprocess.CompletedProcess([], 0, stdout=b"", stderr=b""), "returned nothing"),
        (subprocess.CompletedProcess([], 0, stdout=b"not json", stderr=b""), "invalid JSON"),
    ]
    for proc, match in cases:
        with pytest.raises(RuntimeError, match=match):
            worker.export_opencode("ses_x", runner=lambda cmd, _proc=proc, **kw: _proc)


def test_opencode_export_failure_retries_then_fails(home, tmp_path):
    proj = project(tmp_path)
    old = (datetime.now(timezone.utc) - timedelta(seconds=1000)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    item = make_item(home, "item-export", source="opencode", session_id="ses_fail",
                     cwd=str(proj), captured_at=old)
    calls: list[list[str]] = []

    def runner(cmd, **kwargs):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 1, stdout=b"", stderr=b"no session")

    fake = FakeSummarizer()
    for n in (1, 2, 3):
        assert worker.process(item, fake, runner=runner) == "failed"
        if n < 3:
            assert item.is_file()
            assert json.loads(item.read_text(encoding="utf-8"))["attempts"] == n
        else:
            assert not item.exists()
    failed = home / "queue" / "failed" / item.name
    data = json.loads(failed.read_text(encoding="utf-8"))
    assert data["attempts"] == 3 and "opencode export exited 1" in data["error"]
    assert len(calls) == 3 and fake.calls == []
    assert hubwrite.list_entries(proj / ".hub", "journal") == []


# --- failures and secrets -------------------------------------------------------------------------------

@pytest.mark.parametrize("reply,error", [
    (None, "model down"),
    ("just prose, no bullets", "unparseable summary"),
])
def test_retryable_failures_increment_attempts_and_fail_after_three(home, tmp_path, reply, error):
    proj = project(tmp_path)
    tpath = transcript(tmp_path, proj)
    item = passive_claude_item(home, proj, tpath)
    if reply is None:
        def fake(system, text):
            raise RuntimeError("model down")
    else:
        def fake(system, text):
            return reply

    for n in (1, 2):
        assert worker.process(item, fake) == "failed"
        assert item.is_file()
        data = json.loads(item.read_text(encoding="utf-8"))
        assert data["attempts"] == n and error in data["error"]
    assert worker.process(item, fake) == "failed"
    assert not item.exists()
    failed = home / "queue" / "failed" / item.name
    data = json.loads(failed.read_text(encoding="utf-8"))
    assert data["attempts"] == 3 and error in data["error"]
    assert hubwrite.list_entries(proj / ".hub", "journal") == []


def test_secret_found_fails_immediately_with_kinds_only(home, tmp_path, monkeypatch):
    proj = project(tmp_path)
    tpath = transcript(tmp_path, proj)
    item = passive_claude_item(home, proj, tpath)

    def deny(*args, **kwargs):
        raise hubwrite.SecretFound([
            hubwrite.Finding("aws_access_key", 2, "AKIAabcdefgh…[20 chars]"),
            hubwrite.Finding("openai_key", 4, "sk-abcd…[20 chars]"),
        ])

    monkeypatch.setattr(worker, "write_entry", deny)
    assert worker.process(item, FakeSummarizer()) == "failed"
    assert not item.exists()
    failed = home / "queue" / "failed" / item.name
    data = json.loads(failed.read_text(encoding="utf-8"))
    assert data["attempts"] == 1
    assert "aws_access_key" in data["error"] and "openai_key" in data["error"]
    assert "AKIA" not in data["error"] and "sk-" not in data["error"]
    # terminal: processing the failed file again is a no-op
    assert worker.process(failed, FakeSummarizer()) == "skipped"


def test_body_keeps_only_relative_files_and_never_copies_cwd(home, tmp_path, monkeypatch):
    proj = project(tmp_path)
    tpath = transcript(tmp_path, proj)
    item = passive_claude_item(home, proj, tpath)

    def fake_digest(item_dict, summarize):
        return capture.SessionDigest(
            session_id=item_dict["session_id"], cwd=str(proj), title="Scoped title",
            summary="- Did a useful thing.", tags=["scope"],
            files=[str(proj / "a.py"), "C:\\x\\b.py", "../up.py", "/abs/c.py", "src/ok.py",
                   "src/ok.py", "win\\path.py"],
        )

    monkeypatch.setattr(worker, "digest", fake_digest)
    assert worker.process(item, FakeSummarizer()) == "written"
    e = hubwrite.list_entries(proj / ".hub", "journal")[0]
    assert "Files: src/ok.py, win/path.py" in e.body
    assert str(proj) not in e.body and "C:" not in e.body and "up.py" not in e.body
    assert "/abs/c.py" not in e.body
    assert e.tags == ["scope"] and e.title == "Scoped title"


# --- run / CLI -------------------------------------------------------------------------------------------

def test_run_once_drains_queue_and_retry_failure_does_not_loop(home, tmp_path):
    proj = project(tmp_path)
    tpath = transcript(tmp_path, proj)
    item1 = make_item(home, "00000000000000000000000011", session_id="sess-1", transcript_path=str(tpath),
                      cwd=str(proj))
    item2 = make_item(home, "00000000000000000000000012", session_id="sess-2", transcript_path=str(tpath),
                      cwd=str(proj))
    fake = FakeSummarizer()
    assert worker.run(once=True, summarize=fake) == 0
    assert not item1.exists() and not item2.exists()
    assert len(hubwrite.list_entries(proj / ".hub", "journal")) == 2
    assert len(fake.calls) == 2

    bad = make_item(home, "00000000000000000000000013", session_id="sess-3", transcript_path=str(tpath),
                    cwd=str(proj))

    def boom(system, text):
        raise RuntimeError("model down")

    assert worker.run(once=True, summarize=boom) == 0
    assert bad.is_file()
    assert json.loads(bad.read_text(encoding="utf-8"))["attempts"] == 1


def test_register_parses_worker_cli(home, monkeypatch):
    ap = argparse.ArgumentParser()
    worker.register(ap.add_subparsers(dest="cmd"))
    a = ap.parse_args(["worker", "--once", "--interval", "5"])
    assert a.once is True and a.interval == 5
    seen = {}

    def fake_run(**kwargs):
        seen.update(kwargs)
        return 0

    monkeypatch.setattr(worker, "run", fake_run)
    assert a.fn(a) == 0
    assert seen == {"once": True, "interval": 5}

    b = ap.parse_args(["worker"])
    assert b.once is False and b.interval == 30
