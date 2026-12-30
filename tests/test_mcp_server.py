import argparse
import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest
from mcp import Client
from mcp.server.mcpserver.exceptions import ToolError

from hub import mcp_server as srv
from hub.hubwrite import read_entry, write_entry

UTC = timezone.utc
# Fake secrets, assembled at runtime so this file itself never contains a literal key.
ANT = "sk-ant-" + "api03-" + "Ab3dEf6hIj9kLmN0pQrStUvWxYz12345"
GHP = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    """Every test gets its own HUB_HOME, cwd and no inherited hub env vars."""
    home = tmp_path / "hubhome"
    home.mkdir()
    monkeypatch.setenv("HUB_HOME", str(home))
    monkeypatch.delenv("HUB_PROJECT", raising=False)
    monkeypatch.delenv("HUB_INSTANCE", raising=False)
    monkeypatch.chdir(tmp_path)
    return home


def make_project(tmp_path, name="proj"):
    project = tmp_path / name
    (project / ".hub").mkdir(parents=True)
    return project


def add_entry(project, *, kind="journal", title, body, when=None, tags=()):
    return write_entry(project / ".hub", kind=kind, title=title, body=body, instance="tester",
                       device="testdev", tags=tags, when=when)


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


# --- get_brief ---------------------------------------------------------------------------------------

def test_get_brief_builds_layers_from_cwd_and_env(isolated, tmp_path, monkeypatch):
    project = make_project(tmp_path)
    write(project / "AGENTS.md", "project rules\n")
    write(project / ".hub" / "state.md", "# State\nnow line\n")
    groups = isolated / "groups"
    write(groups / "AGENTS.md", "global rules\nLOCK: never leak secrets\n")
    write(groups / "team" / "brief.md", "team brief\n")

    subdir = project / "src" / "pkg"
    subdir.mkdir(parents=True)
    monkeypatch.chdir(subdir)
    out = srv.get_brief(group="team", persona="coder", task="fix bug 7")
    assert "- never leak secrets" in out
    assert "global rules" in out
    assert "team brief" in out
    assert "project rules" in out
    assert "Persona: Worker (Coder)" in out
    assert "## Task\nfix bug 7" in out

    monkeypatch.chdir(tmp_path)  # outside the project: HUB_PROJECT wins
    monkeypatch.setenv("HUB_PROJECT", str(project))
    assert srv.get_brief(task="via env").endswith("## Task\nvia env")

    trimmed = srv.get_brief(task="x" * 500, budget=200)
    assert len(trimmed) <= 200


def test_get_brief_errors_are_tool_errors(tmp_path, monkeypatch):
    project = make_project(tmp_path)
    monkeypatch.setenv("HUB_PROJECT", str(project))
    with pytest.raises(ToolError, match="groups root"):
        srv.get_brief(group="team")
    with pytest.raises(ToolError, match="unknown persona"):
        srv.get_brief(persona="nope")
    with pytest.raises(ToolError, match="budget"):
        srv.get_brief(budget=-1)


# --- get_updates -------------------------------------------------------------------------------------

def test_get_updates_newest_first_journal_and_notes(tmp_path, monkeypatch):
    project = make_project(tmp_path)
    monkeypatch.setenv("HUB_PROJECT", str(project))
    now = datetime.now(UTC).replace(microsecond=0)
    old = add_entry(project, title="Old journal", body="too old", when=now - timedelta(hours=25))
    journal = add_entry(project, title="Recent journal",
                        body="line 1\nline 2\nline 3\nline 4\n", when=now - timedelta(hours=2))
    note = add_entry(project, kind="note", title="Recent note", body="note body",
                     when=now - timedelta(minutes=10))
    add_entry(project, kind="chat", title="Recent chat", body="chat body", when=now - timedelta(minutes=5))

    default = srv.get_updates()
    assert [item["id"] for item in default] == [note.id, journal.id]
    assert set(default[0]) == {"id", "kind", "title", "created", "path", "summary"}
    assert default[0]["kind"] == "note" and default[0]["summary"] == "note body"
    assert default[1]["summary"] == "line 1\nline 2\nline 3"
    assert default[1]["path"].startswith(".hub/journal/") and default[1]["path"].endswith(".md")
    assert default[0]["path"].startswith(".hub/notes/")
    assert default[0]["created"].endswith("Z")
    assert old.id not in {item["id"] for item in default}

    since = (now - timedelta(hours=3)).isoformat().replace("+00:00", "Z")
    assert [item["id"] for item in srv.get_updates(since=since)] == [note.id, journal.id]
    naive = (now - timedelta(hours=3)).replace(tzinfo=None).isoformat()
    assert [item["id"] for item in srv.get_updates(since=naive)] == [note.id, journal.id]
    assert [item["id"] for item in srv.get_updates(limit=1)] == [note.id]
    assert srv.get_updates(limit=0) == []
    assert srv.get_updates(since=(now - timedelta(minutes=1)).isoformat()) == []

    with pytest.raises(ToolError, match="since"):
        srv.get_updates(since="not-a-time")


# --- search_journal ----------------------------------------------------------------------------------

def test_search_journal_ranks_meta_matches_first_and_case_insensitive(tmp_path, monkeypatch):
    project = make_project(tmp_path)
    monkeypatch.setenv("HUB_PROJECT", str(project))
    now = datetime.now(UTC).replace(microsecond=0)
    pref = add_entry(project, title="Retry policy", body="body text", when=now - timedelta(hours=5),
                     tags=["http"])
    body_only = add_entry(project, title="Client notes",
                          body="the retry policy lives here\nsecond\nthird\nfourth\n",
                          when=now - timedelta(hours=1))
    tag_entry = add_entry(project, title="Misc", body="retry mentions", when=now - timedelta(hours=2),
                          tags=["POLICY"])
    note = add_entry(project, kind="note", title="Note",
                     body="retry policy note\nline2\nline3\nline4\n", when=now - timedelta(hours=3))
    add_entry(project, title="Retry", body="no second term", when=now - timedelta(hours=4))

    hits = srv.search_journal("RETRY policy")
    assert [item["id"] for item in hits] == [pref.id, body_only.id, tag_entry.id, note.id]
    assert all("summary" not in item and "body" not in item for item in hits)
    assert hits[2]["tags"] == ["POLICY"] and hits[0]["path"].startswith(".hub/journal/")

    summaries = srv.search_journal("retry policy", detail="summary")
    assert summaries[1]["summary"] == "the retry policy lives here\nsecond\nthird"
    assert "body" not in summaries[1]

    full = srv.search_journal("retry policy", detail="full")
    assert full[1]["body"] == "the retry policy lives here\nsecond\nthird\nfourth"
    assert [item["id"] for item in srv.search_journal("retry policy", limit=2)] == [pref.id, body_only.id]
    assert srv.search_journal("retry policy", limit=0) == []
    assert srv.search_journal("nothing-matches-this") == []

    with pytest.raises(ToolError, match="detail"):
        srv.search_journal("retry", detail="everything")
    with pytest.raises(ToolError, match="query"):
        srv.search_journal("  ")


# --- log_note ----------------------------------------------------------------------------------------

def test_log_note_writes_entry_and_rebuilds_index(tmp_path, monkeypatch):
    project = make_project(tmp_path)
    monkeypatch.setenv("HUB_PROJECT", str(project))
    monkeypatch.setenv("HUB_INSTANCE", "agent-7")

    result = srv.log_note("First line title\nSecond line\nThird", tags=["fact", "auth"])
    assert result["kind"] == "note" and result["title"] == "First line title"
    assert result["tags"] == ["fact", "auth"]
    assert result["path"].startswith(".hub/notes/") and result["path"].endswith(".md")
    assert set(result) == {"id", "kind", "title", "created", "path", "tags"}

    entry = read_entry(project / result["path"])
    assert entry.id == result["id"] and entry.title == "First line title"
    assert entry.instance == "agent-7" and entry.tags == ["fact", "auth"]
    assert entry.body == "First line title\nSecond line\nThird\n"

    index = (project / ".hub" / "notes" / "INDEX.md").read_text(encoding="utf-8")
    assert "First line title" in index and "#fact" in index and "#auth" in index

    monkeypatch.delenv("HUB_INSTANCE")
    second = srv.log_note("body only", title="Custom title")
    assert read_entry(project / second["path"]).instance == "mcp"
    assert second["title"] == "Custom title"

    long = srv.log_note("y" * 100 + "\nrest of body")
    assert long["title"] == "y" * 80

    with pytest.raises(ToolError, match="empty"):
        srv.log_note("   \n  ")


def test_log_note_secret_fails_with_finding_kinds_only(tmp_path, monkeypatch):
    project = make_project(tmp_path)
    monkeypatch.setenv("HUB_PROJECT", str(project))
    body = f"key {ANT}\ntoken {GHP}"
    with pytest.raises(ToolError) as exc:
        srv.log_note(body)
    msg = str(exc.value)
    assert "anthropic_key" in msg and "github_token" in msg
    assert ANT not in msg and GHP not in msg
    assert "sk-ant" not in msg and "ghp_" not in msg
    assert not list((project / ".hub").rglob("*.md"))
    assert not (project / ".hub" / "notes" / "INDEX.md").exists()

    with pytest.raises(ToolError, match="anthropic_key"):
        srv.log_note("clean body", title=f"key {ANT}")


def test_project_tools_require_a_project(tmp_path):
    with pytest.raises(ToolError, match="hub project"):
        srv.get_updates()
    with pytest.raises(ToolError, match="hub project"):
        srv.search_journal("anything")
    with pytest.raises(ToolError, match="hub project"):
        srv.log_note("anything")


# --- CLI registration and MCP round trip -------------------------------------------------------------

def test_register_adds_mcp_command(monkeypatch):
    parser = argparse.ArgumentParser(prog="hub")
    subparsers = parser.add_subparsers(dest="cmd")
    srv.register(subparsers)
    args = parser.parse_args(["mcp"])
    assert args.fn is srv.cmd_mcp

    class FakeServer:
        def __init__(self):
            self.runs = []

        def run(self, transport):
            self.runs.append(transport)

    fake = FakeServer()
    monkeypatch.setattr(srv, "create_server", lambda: fake)
    assert srv.cmd_mcp(args) == 0
    assert fake.runs == ["stdio"]


def test_mcp_in_process_round_trip_lists_tools_and_calls_get_updates(tmp_path, monkeypatch):
    project = make_project(tmp_path)
    monkeypatch.setenv("HUB_PROJECT", str(project))
    add_entry(project, title="Roundtrip entry", body="line a\nline b\nline c\nline d\n",
              when=datetime.now(UTC) - timedelta(minutes=5))

    async def run():
        async with Client(srv.create_server()) as client:
            tools = await client.list_tools()
            assert sorted(tool.name for tool in tools.tools) == [
                "get_brief", "get_updates", "log_note", "search_journal",
            ]
            result = await client.call_tool("get_updates", {"limit": 5})
            assert not result.is_error
            if result.structured_content and "result" in result.structured_content:
                items = result.structured_content["result"]
            else:
                items = [json.loads(block.text) for block in result.content]
            return items

    items = asyncio.run(run())
    assert len(items) == 1
    assert items[0]["title"] == "Roundtrip entry"
    assert items[0]["summary"] == "line a\nline b\nline c"
