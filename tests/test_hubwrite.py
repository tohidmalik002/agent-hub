import argparse
import json
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from hub.hubwrite.outbox import TRAILER, repo_key
from hub.hubwrite import (
    Outbox, SecretFound, device_name, ensure_gitattributes, list_entries, new_ulid, read_entry,
    rebuild_index, register, scan_secrets, ulid_time, write_entry, write_state,
)

UTC = timezone.utc
# Fake secrets, assembled at runtime so this file itself never contains a literal key.
ANT = "sk-ant-" + "api03-" + "Ab3dEf6hIj9kLmN0pQrStUvWxYz12345"
GHP = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"


@pytest.fixture(autouse=True)
def hub_home(tmp_path, monkeypatch):
    home = tmp_path / "hubhome"
    monkeypatch.setenv("HUB_HOME", str(home))
    return home


# --- ULID ---------------------------------------------------------------------------------------------

def test_ulid_shape_and_time_roundtrip():
    ts = 1_766_000_000_123
    u = new_ulid(ts)
    assert len(u) == 26 and set(u) <= set("0123456789ABCDEFGHJKMNPQRSTVWXYZ")
    assert ulid_time(u) == datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=ts)
    assert ulid_time(u.lower()) == ulid_time(u)
    assert new_ulid(0).startswith("0000000000")


def test_ulid_now_is_close_to_clock():
    assert abs(ulid_time(new_ulid()) - datetime.now(UTC)) < timedelta(seconds=5)


def test_ulid_monotonic_and_sortable():
    ids = [new_ulid() for _ in range(2000)]
    assert ids == sorted(ids) and len(set(ids)) == len(ids)
    same = [new_ulid(5_000) for _ in range(50)]
    assert same == sorted(same) and len(set(same)) == 50
    assert {u[:10] for u in same} == {same[0][:10]}
    assert new_ulid(1_000) < new_ulid(2_000)


def test_ulid_explicit_times_do_not_drag_now_sequence():
    new_ulid(2 ** 47)  # far future, explicit
    assert ulid_time(new_ulid()).year < 3000


@pytest.mark.parametrize("bad", ["", "0" * 25, "0" * 27, "0" * 25 + "U", "8" + "0" * 25])
def test_ulid_time_rejects_malformed(bad):
    with pytest.raises(ValueError):
        ulid_time(bad)


def test_ulid_rejects_out_of_range():
    with pytest.raises(ValueError):
        new_ulid(-1)
    with pytest.raises(ValueError):
        new_ulid(2 ** 48)


# --- secrets ------------------------------------------------------------------------------------------

REAL = [
    ("anthropic_key", f"key is {ANT}"),
    ("openai_key", "OPENAI: sk-proj-" + "4fGh7JkL9mNpQ2rStV5wXyZ8aBcD"),
    ("openai_key", "sk-" + "T3BlbkFJ" + "x9Yz1Ab2Cd3Ef4Gh5Ij6"),
    ("github_token", f"push with {GHP}"),
    ("github_token", "github_pat_" + "11ABCDEFG0123456789_abcdefghijklmnopqrstuvwxyz"),
    ("aws_access_key", "aws id AKIA" + "IOSFODNN7EXAMPLE"[:16]),
    ("slack_token", "xoxb-" + "1234567890-abcdefGHIJ"),
    ("google_api_key", "AIza" + "SyD3x4mPl3K3y-abcdefghijklmnop12345"),
    ("nvidia_key", "nvapi-" + "Zx9Yw8Vu7Ts6Rq5Po4Nm3Lk2Ji1"),
    ("private_key", "-----BEGIN " + "RSA PRIVATE KEY-----\nMIIEpAIBAAKCAQEA\n-----END RSA PRIVATE KEY-----"),
    ("private_key", "-----BEGIN " + "OPENSSH PRIVATE KEY-----"),
    ("jwt", "Authorization: eyJhbGciOiJIUzI1NiJ9" + ".eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U"),
    ("assignment", 'DB_PASSWORD="Tr0ub4dor&3horse"'),
    ("assignment", "password: hunter2hunter2"),
    ("assignment", "API_KEY=9f8e7d6c5b4a39281706"),
    ("assignment", '{"client_secret": "q8W3e5R7t9Y1u3I5"}'),
    ("assignment", "  self.access_token = 'a1b2c3d4e5f6g7h8'"),
    ("bearer_token", "curl -H 'Authorization: Bearer " + "abcDEF123456ghiJKL789mno'"),
    ("url_credentials", "postgres://admin:" + "s3cretPassw0rd@db.internal:5432/app"),
]


@pytest.mark.parametrize("kind,text", REAL)
def test_scanner_finds_real_formats(kind, text):
    found = scan_secrets("first line\n" + text)
    assert [f.kind for f in found] == [kind]
    assert found[0].line == 2


def test_scanner_masks_excerpt():
    for text in [ANT, GHP, 'password = "Tr0ub4dor&3horse"']:
        f = scan_secrets(text)[0]
        secret = text.split('"')[1] if '"' in text else text
        assert secret not in f.excerpt
        assert len(f.excerpt) < len(text)


CLEAN = [
    "We decided to rotate the API key weekly and keep the token in the OS keyring.",
    "The password field is required; secret management lives in the vault.",
    "password: required for login",
    "token: authentication",
    "max_tokens = 100000000",
    "token_count = 12345678",
    "secret_name = 'prod-db'",
    "api_key = os.environ['OPENAI_API_KEY']",
    "password = getpass.getpass()",
    "token = self.token_store",
    "api_key: ${OPENAI_API_KEY}",
    "password = '<your-password-here>'",
    "API_KEY=changeme",
    "API_KEY=xxxxxxxxxxxx",
    "if password == 'abcdef123456':",
    "token: Optional[str] = None",
    "secret: SecretStr",
    "Use scikit-learn and the sk-learn-style naming convention for estimators.",
    "The task-runner and risk-assessment modules were merged.",
    "Commit a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6e7f8a9b0 fixed the AKIA lookup.",
    "def get_token(): return load('token')",
    "Read ghp_ tokens from the environment, never from files.",
    "https://github.com/org/repo/pull/12 and https://user@example.com/path",
    "-----BEGIN PUBLIC KEY-----",
    "uuid 123e4567-e89b-12d3-a456-426614174000 is the session id",
]


@pytest.mark.parametrize("text", CLEAN)
def test_scanner_ignores_prose_and_code(text):
    assert scan_secrets(text) == []


def test_scanner_overlapping_patterns_report_once():
    found = scan_secrets(f'ANTHROPIC_API_KEY="{ANT}"')
    assert len(found) == 1 and found[0].kind == "anthropic_key"


# --- entries ------------------------------------------------------------------------------------------

WHEN = datetime(2026, 12, 21, 9, 30, 15, 123456, tzinfo=UTC)


def test_write_and_read_entry_roundtrip(tmp_path):
    e = write_entry(tmp_path, kind="journal", title="Fixed  the\nlogin bug", body="Line 1\r\nLine 2",
                    instance="Claude Session #7", device="Sam's Laptop", tags=["auth", "bug"],
                    links=["decisions/0003.md"], when=WHEN)
    assert e.path.parent == tmp_path / "journal" / "2026-12-21"
    assert e.path.name == f"sam-s-laptop-claude-session-7-{e.id}.md"
    assert e.title == "Fixed the login bug" and e.body == "Line 1\nLine 2\n"
    assert e.created == WHEN.replace(microsecond=123000)
    assert ulid_time(e.id) == e.created
    assert read_entry(e.path) == e
    raw = e.path.read_bytes()
    assert raw.startswith(b"---\n") and b"\r\n" not in raw
    assert b"created: '2026-12-21T09:30:15.123Z'" in raw


@pytest.mark.parametrize("kind,sub", [("journal", "journal"), ("note", "notes"), ("chat", "chats")])
def test_kind_dirs(tmp_path, kind, sub):
    e = write_entry(tmp_path, kind=kind, title="t", body="b", instance="i", device="d", when=WHEN)
    assert e.path.relative_to(tmp_path).parts[0] == sub


def test_entry_validation(tmp_path):
    with pytest.raises(ValueError):
        write_entry(tmp_path, kind="diary", title="t", body="b", instance="i", device="d")
    with pytest.raises(ValueError):
        write_entry(tmp_path, kind="note", title="   ", body="b", instance="i", device="d")
    with pytest.raises(ValueError):
        write_entry(tmp_path, kind="note", title="t", body="b", instance="!!!", device="d")


def test_entries_never_overwrite(tmp_path):
    paths = {write_entry(tmp_path, kind="note", title="same", body="b", instance="i", device="d",
                         when=WHEN).path for _ in range(20)}
    assert len(paths) == 20
    assert len(list((tmp_path / "notes" / "2026-12-21").iterdir())) == 20


def test_entry_with_secret_raises_and_writes_nothing(tmp_path):
    with pytest.raises(SecretFound) as ei:
        write_entry(tmp_path, kind="journal", title="deploy", body=f"used {GHP} to push", instance="i",
                    device="d")
    assert ei.value.findings[0].kind == "github_token"
    assert GHP not in str(ei.value)
    assert isinstance(ei.value, ValueError)
    assert not (tmp_path / "journal").exists()


def test_read_entry_rejects_bad_files(tmp_path):
    p = tmp_path / "x.md"
    p.write_text("no frontmatter", encoding="utf-8")
    with pytest.raises(ValueError):
        read_entry(p)
    p.write_text("---\nid: 1\n---\nbody", encoding="utf-8")
    with pytest.raises(ValueError, match="missing"):
        read_entry(p)


def test_list_entries_newest_first_with_filters(tmp_path):
    a = write_entry(tmp_path, kind="journal", title="a", body="", instance="i", device="d", when=WHEN)
    b = write_entry(tmp_path, kind="journal", title="b", body="", instance="i", device="d",
                    when=WHEN + timedelta(days=1))
    n = write_entry(tmp_path, kind="note", title="n", body="", instance="i", device="d",
                    when=WHEN + timedelta(hours=1))
    assert [e.title for e in list_entries(tmp_path)] == ["b", "n", "a"]
    assert [e.title for e in list_entries(tmp_path, "journal")] == ["b", "a"]
    assert [e.id for e in list_entries(tmp_path, since=WHEN + timedelta(minutes=1))] == [b.id, n.id]
    assert list_entries(tmp_path / "missing") == []
    assert a.id < b.id


def test_device_name(hub_home, monkeypatch):
    monkeypatch.setattr("socket.gethostname", lambda: "DESKTOP_AB12.local")
    assert device_name() == "desktop-ab12-local"
    hub_home.mkdir()
    (hub_home / "config.yml").write_text("node: Work PC\n", encoding="utf-8")
    assert device_name() == "work-pc"


# --- derived ------------------------------------------------------------------------------------------

def test_rebuild_index(tmp_path):
    for i in range(5):
        write_entry(tmp_path, kind="journal", title=f"entry {i}", body="", instance="i", device="d",
                    tags=["x"] if i == 4 else [], when=WHEN + timedelta(days=i))
    path = rebuild_index(tmp_path)
    lines = path.read_text(encoding="utf-8").splitlines()
    assert path == tmp_path / "journal" / "INDEX.md"
    assert lines[0].startswith("# ")
    assert lines[1].startswith("- 2026-12-25 · entry 4 · 2026-12-25/d-i-") and lines[1].endswith(".md · #x")
    assert [ln.split(" · ")[1] for ln in lines[1:]] == [f"entry {i}" for i in range(4, -1, -1)]
    small = rebuild_index(tmp_path, max_lines=4).read_text(encoding="utf-8").splitlines()
    assert len(small) == 4 and small[-1] == "… 3 older"
    assert len(rebuild_index(tmp_path, max_lines=6).read_text(encoding="utf-8").splitlines()) == 6
    with pytest.raises(ValueError):
        rebuild_index(tmp_path, max_lines=2)


def test_rebuild_index_empty(tmp_path):
    lines = rebuild_index(tmp_path, "note").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1


def test_write_state(tmp_path):
    p = write_state(tmp_path, now=["build hubwrite"], next=["wire CLI", "  "], blocked=[], by="tech-lead",
                    when=WHEN)
    assert p.read_text(encoding="utf-8") == (
        "# State (updated 2026-12-21 by tech-lead)\n\n## Now\n- build hubwrite\n\n"
        "## Next\n- wire CLI\n\n## Blocked / needs you\n- (none)\n")


def test_write_state_raises_past_30_lines(tmp_path):
    write_state(tmp_path, now=["x"] * 21, next=["y"], blocked=["z"], by="pm")  # exactly 30
    assert len((tmp_path / "state.md").read_text(encoding="utf-8").splitlines()) == 30
    before = (tmp_path / "state.md").read_text(encoding="utf-8")
    with pytest.raises(ValueError, match="31 lines"):
        write_state(tmp_path, now=["x"] * 22, next=["y"], blocked=["z"], by="pm")
    assert (tmp_path / "state.md").read_text(encoding="utf-8") == before


# --- outbox -------------------------------------------------------------------------------------------

def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True,
                          encoding="utf-8").stdout.strip()


def make_clone(remote: Path, dest: Path, name: str) -> Path:
    git(dest.parent, "clone", "-q", "-c", "core.autocrlf=false", str(remote), dest.name)
    git(dest, "config", "user.name", name)
    git(dest, "config", "user.email", f"{name}@example.invalid")
    git(dest, "config", "remote.origin.url", f"../{remote.name}")  # relative: the folder can be copied
    return dest


@pytest.fixture(scope="module")
def repo_template(tmp_path_factory):
    """Built once (git calls are slow on Windows): a bare 'remote' seeded with .gitattributes, clones a and b."""
    base = tmp_path_factory.mktemp("repos")
    remote = base / "remote.git"
    remote.mkdir()
    git(remote, "init", "-q", "--bare", "-b", "main")
    seed = make_clone(remote, base / "seed", "seed")
    git(seed, "symbolic-ref", "HEAD", "refs/heads/main")
    ensure_gitattributes(seed)
    git(seed, "add", ".gitattributes")
    git(seed, "commit", "-q", "-m", "init")
    git(seed, "push", "-q", "-u", "origin", "main")
    make_clone(remote, base / "a", "alice")
    make_clone(remote, base / "b", "bob")
    return base


@pytest.fixture
def repos(repo_template, tmp_path):
    """A fresh copy of the template: (remote, a, b)."""
    base = tmp_path / "repos"
    shutil.copytree(repo_template, base)
    return base / "remote.git", base / "a", base / "b"


def log_entry(repo: Path, title: str, device: str, when: datetime = WHEN) -> Path:
    e = write_entry(repo, kind="journal", title=title, body="did things", instance="s1", device=device,
                    when=when)
    index = rebuild_index(repo)
    return Outbox(repo).enqueue([e.path, index], f"journal: {title}")


def test_ensure_gitattributes_idempotent(tmp_path):
    (tmp_path / ".gitattributes").write_text("*.png binary", encoding="utf-8")
    ensure_gitattributes(tmp_path)
    ensure_gitattributes(tmp_path)
    lines = (tmp_path / ".gitattributes").read_text(encoding="utf-8").splitlines()
    assert lines[0] == "*.png binary"
    assert lines.count("journal/** merge=union") == 1 and lines.count("chats/** merge=union") == 1


def test_enqueue_validates_paths(repos, tmp_path, hub_home):
    _, a, _ = repos
    ob = Outbox(a)
    with pytest.raises(ValueError, match="outside"):
        ob.enqueue([tmp_path / "elsewhere.md"], "x")
    with pytest.raises(ValueError):
        ob.enqueue([a / ".git" / "config"], "x")
    with pytest.raises(ValueError):
        ob.enqueue(["notes/a.md"], "  ")
    job = ob.enqueue(["notes/a.md"], "add a")
    assert job.parent == hub_home / "outbox" / repo_key(a)
    assert json.loads(job.read_text(encoding="utf-8"))["paths"] == ["notes/a.md"]
    assert ob.pending() == [job]


def test_sync_batches_commit_and_pushes(repos):
    remote, a, _ = repos
    log_entry(a, "first", "pc1")
    log_entry(a, "second", "pc1", WHEN + timedelta(minutes=1))
    (a / "scratch.txt").write_text("not queued", encoding="utf-8")
    r = Outbox(a).sync()
    assert (r.committed, r.pushed, r.blocked, r.error) == (2, True, [], None)
    assert Outbox(a).pending() == []
    assert git(remote, "rev-list", "--count", "main") == "2"  # init + one batch commit
    files = git(remote, "ls-tree", "-r", "--name-only", "main").splitlines()
    assert "journal/INDEX.md" in files and len([f for f in files if f.endswith(".md")]) == 3
    assert "scratch.txt" not in files  # only queued paths are committed
    assert "2 updates" in git(remote, "log", "-1", "--format=%B", "main")


def test_sync_offline_keeps_jobs_then_recovers(repos, tmp_path):
    remote, a, _ = repos
    log_entry(a, "offline work", "pc1")
    moved = tmp_path / "remote-away.git"
    remote.rename(moved)  # the remote is unreachable
    r = Outbox(a).sync()
    assert r.error and not r.pushed and r.committed == 1  # committed locally, nothing lost
    assert Outbox(a).pending() == []
    assert git(a, "status", "--porcelain") == ""
    r = Outbox(a).sync()  # still offline: no duplicate commit
    assert r.error and git(a, "rev-list", "--count", "HEAD") == "2"
    moved.rename(remote)
    r = Outbox(a).sync()  # the unpushed hub commit goes out
    assert (r.committed, r.pushed, r.error) == (0, True, None)
    assert git(remote, "log", "-1", "--format=%s", "main") == "journal: offline work"


def test_sync_without_remote_commits_locally(tmp_path):
    repo = tmp_path / "solo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.name", "solo")
    git(repo, "config", "user.email", "solo@example.invalid")
    log_entry(repo, "local only", "pc1")
    r = Outbox(repo).sync()
    assert (r.committed, r.pushed, r.error) == (1, False, None)
    assert git(repo, "log", "-1", "--format=%s") == "journal: local only"


def test_no_push_commits_then_later_sync_pushes(repos):
    remote, a, _ = repos
    log_entry(a, "later", "pc1")
    r = Outbox(a).sync(push=False)
    assert (r.committed, r.pushed, r.error) == (1, False, None)
    assert git(remote, "rev-list", "--count", "main") == "1"
    r = Outbox(a).sync()
    assert (r.committed, r.pushed, r.error) == (0, True, None)
    assert git(remote, "rev-list", "--count", "main") == "2"


@pytest.mark.parametrize("with_attributes", [True, False])
def test_concurrent_index_change_is_regenerated(repos, with_attributes):
    remote, a, b = repos
    if not with_attributes:  # plain 3-way merge must also end in a regenerated index, not a conflict
        git(a, "rm", "-q", ".gitattributes")
        git(a, "commit", "-q", "-m", "drop attrs")
        git(a, "push", "-q")
        git(b, "pull", "-q")
    log_entry(a, "from alice", "alice-pc")
    assert Outbox(a).sync().error is None
    log_entry(b, "from bob", "bob-pc", WHEN + timedelta(hours=1))  # b's INDEX lacks alice's entry
    r = Outbox(b).sync()
    assert (r.committed, r.pushed, r.error) == (1, True, None)
    assert git(b, "status", "--porcelain") == ""
    index = git(remote, "show", "main:journal/INDEX.md").splitlines()
    assert [ln.split(" · ")[1] for ln in index[1:]] == ["from bob", "from alice"]
    assert index.count(index[0]) == 1  # one header: regenerated, not spliced
    assert "<<<<<<<" not in "\n".join(index)
    git(a, "pull", "-q")
    assert (a / "journal" / "INDEX.md").read_text(encoding="utf-8") == \
        rebuild_index(a).read_text(encoding="utf-8")


def test_concurrent_state_change_keeps_local_writer(repos):
    remote, a, b = repos
    write_state(a, now=["alice"], next=[], blocked=[], by="alice", when=WHEN)
    Outbox(a).enqueue(["state.md"], "state: alice")
    assert Outbox(a).sync().error is None
    write_state(b, now=["bob"], next=[], blocked=[], by="bob", when=WHEN)
    Outbox(b).enqueue(["state.md"], "state: bob")
    r = Outbox(b).sync()
    assert r.error is None and r.pushed
    assert "- bob" in git(remote, "show", "main:state.md")


def test_real_conflict_aborts_cleanly_and_keeps_local_commit(repos):
    remote, a, b = repos
    for repo, text in [(a, "alice\n"), (b, "bob\n")]:
        (repo / "notes.txt").write_text(text, encoding="utf-8")
        Outbox(repo).enqueue(["notes.txt"], f"notes from {repo.name}")
    assert Outbox(a).sync().error is None
    r = Outbox(b).sync()
    assert r.error and "notes.txt" in r.error and not r.pushed and r.committed == 1
    assert git(b, "log", "-1", "--format=%s") == "notes from b"  # stays local, retried next sync
    assert git(b, "status", "--porcelain") == ""
    assert not (b / ".git" / "rebase-merge").exists()
    assert (b / "notes.txt").read_text(encoding="utf-8") == "bob\n"


def test_secret_job_is_blocked_and_stays_queued(repos):
    remote, a, _ = repos
    log_entry(a, "clean", "pc1")
    (a / "notes").mkdir()
    leaky = a / "notes" / "leak.md"
    leaky.write_text(f"token for CI: {GHP}\n", encoding="utf-8")
    bad_job = Outbox(a).enqueue([leaky], "add notes")
    r = Outbox(a).sync()
    assert r.committed == 1 and r.pushed and r.error is None
    assert len(r.blocked) == 1 and bad_job.name in r.blocked[0] and "github_token" in r.blocked[0]
    assert GHP not in r.blocked[0]
    assert Outbox(a).pending() == [bad_job]
    assert "notes/leak.md" not in git(remote, "ls-tree", "-r", "--name-only", "main")
    leaky.write_text("token lives in the keyring\n", encoding="utf-8")  # fixed: goes out next time
    r = Outbox(a).sync()
    assert (r.committed, r.blocked) == (1, [])
    assert "notes/leak.md" in git(remote, "ls-tree", "-r", "--name-only", "main")


def test_secret_in_message_is_blocked(repos):
    _, a, _ = repos
    (a / "x.md").write_text("fine\n", encoding="utf-8")
    Outbox(a).enqueue(["x.md"], f"oops {GHP}")
    r = Outbox(a).sync()
    assert r.committed == 0 and len(r.blocked) == 1


def test_deleted_file_is_committed_as_removal(repos):
    remote, a, _ = repos
    (a / "old.md").write_text("old\n", encoding="utf-8")
    Outbox(a).enqueue(["old.md"], "add old")
    assert Outbox(a).sync().error is None
    (a / "old.md").unlink()
    Outbox(a).enqueue(["old.md"], "remove old")
    r = Outbox(a).sync()
    assert r.error is None and r.committed == 1
    assert "old.md" not in git(remote, "ls-tree", "-r", "--name-only", "main")


# --- CLI ----------------------------------------------------------------------------------------------

def run_cli(*argv: str) -> int:
    ap = argparse.ArgumentParser(prog="hub")
    register(ap.add_subparsers(dest="cmd", required=True))
    args = ap.parse_args(list(argv))
    return args.fn(args)


def test_cli_log_and_sync(repos, capsys):
    remote, a, _ = repos
    hub_dir = a / ".hub"
    hub_dir.mkdir()
    assert run_cli("log", "Shipped the outbox\nmore detail", "--root", str(hub_dir)) == 0
    entries = list_entries(hub_dir)
    assert [e.title for e in entries] == ["Shipped the outbox"] and entries[0].instance == "cli"
    assert run_cli("log", "a note", "--root", str(hub_dir), "--kind", "note", "--title", "Note") == 0
    assert run_cli("log", f"leak {GHP}", "--root", str(hub_dir)) == 1
    assert GHP not in capsys.readouterr().err
    assert run_cli("sync", "--repo", str(hub_dir)) == 0
    files = git(remote, "ls-tree", "-r", "--name-only", "main")
    assert ".hub/journal/INDEX.md" in files and ".hub/notes/INDEX.md" in files
    assert run_cli("log", "x", "--root", str(a / "nope")) == 1


# --- outbox safety (review of module A) ---------------------------------------------------------------

def queue_note(repo: Path, rel: str = "n.md", text: str = "hello\n") -> Path:
    (repo / rel).parent.mkdir(parents=True, exist_ok=True)
    (repo / rel).write_text(text, encoding="utf-8")
    return Outbox(repo).enqueue([rel], f"add {rel}")


@pytest.mark.parametrize("marker", ["MERGE_HEAD", "CHERRY_PICK_HEAD", "rebase-merge"])
def test_sync_refuses_mid_operation_and_touches_nothing(repos, marker):
    _, a, _ = repos
    queue_note(a)
    head = git(a, "rev-parse", "HEAD")
    m = a / ".git" / marker
    m.mkdir() if marker == "rebase-merge" else m.write_text(head + "\n", encoding="utf-8")
    r = Outbox(a).sync()
    assert r.error and marker in r.error and r.committed == 0
    assert git(a, "rev-parse", "HEAD") == head and len(Outbox(a).pending()) == 1
    assert m.exists()  # the user's operation is left alone


def test_sync_refuses_detached_head(repos):
    _, a, _ = repos
    git(a, "checkout", "-q", "--detach")
    queue_note(a)
    r = Outbox(a).sync()
    assert r.error and "detached" in r.error and len(Outbox(a).pending()) == 1


def test_users_staged_changes_are_not_swept_in(repos):
    remote, a, _ = repos
    (a / "wip.txt").write_text("user's staged work\n", encoding="utf-8")
    git(a, "add", "wip.txt")
    queue_note(a)
    r = Outbox(a).sync()
    assert r.error is None and r.pushed
    assert "wip.txt" not in git(remote, "ls-tree", "-r", "--name-only", "main")
    assert git(a, "diff", "--cached", "--name-only") == "wip.txt"  # still staged for the user
    assert git(a, "status", "--porcelain", "--", "n.md") == ""


def test_foreign_unpushed_commit_blocks_push(repos):
    remote, a, _ = repos
    (a / "mine.txt").write_text("user commit\n", encoding="utf-8")
    git(a, "add", "mine.txt")
    git(a, "commit", "-q", "-m", "user's own work")
    queue_note(a)
    r = Outbox(a).sync()
    assert r.committed == 1 and not r.pushed and "aren't the hub's" in r.error
    assert git(remote, "rev-list", "--count", "main") == "1"
    assert f"{TRAILER}: " in git(a, "log", "-1", "--format=%B")


def test_outgoing_secret_blocks_push(repos):
    remote, a, _ = repos
    (a / "leak.txt").write_text(f"key {GHP}\n", encoding="utf-8")
    git(a, "add", "leak.txt")
    git(a, "commit", "-q", "-m", f"sneaky\n\n{TRAILER}: x")
    r = Outbox(a).sync()
    assert not r.pushed and "secret" in r.error and GHP not in r.error
    assert git(remote, "rev-list", "--count", "main") == "1"


def test_no_upstream_rebases_onto_existing_remote_branch(repos):
    remote, a, b = repos
    queue_note(b, "from-b.md")
    assert Outbox(b).sync().pushed
    git(a, "branch", "--unset-upstream")
    queue_note(a, "from-a.md")
    r = Outbox(a).sync()
    assert (r.pushed, r.error) == (True, None)
    files = git(remote, "ls-tree", "-r", "--name-only", "main").splitlines()
    assert "from-a.md" in files and "from-b.md" in files


def test_dirty_tree_defers_rebase_then_recovers(repos):
    remote, a, b = repos
    queue_note(b, "from-b.md")
    assert Outbox(b).sync().pushed
    (a / ".gitattributes").write_text("user edit\n", encoding="utf-8")  # tracked, uncommitted
    queue_note(a, "from-a.md")
    r = Outbox(a).sync()
    assert r.committed == 1 and not r.pushed and "uncommitted" in r.error
    assert (a / ".gitattributes").read_text(encoding="utf-8") == "user edit\n"
    git(a, "checkout", "--", ".gitattributes")
    r = Outbox(a).sync()
    assert (r.pushed, r.error) == (True, None)


def test_same_named_repos_get_separate_queues(tmp_path):
    x1, x2 = tmp_path / "one" / "x", tmp_path / "two" / "x"
    assert Outbox(x1).queue_dir != Outbox(x2).queue_dir


def test_job_from_another_repo_is_blocked_not_dropped(repos):
    _, a, b = repos
    job = queue_note(a)
    moved = Outbox(b).queue_dir / job.name
    moved.parent.mkdir(parents=True, exist_ok=True)
    job.replace(moved)
    r = Outbox(b).sync()
    assert r.committed == 0 and "another repo" in r.blocked[0] and moved.exists()


def test_missing_untracked_file_is_blocked_and_kept(repos):
    _, a, _ = repos
    job = queue_note(a, "gone.md")
    (a / "gone.md").unlink()
    queue_note(a, "ok.md")
    r = Outbox(a).sync()
    assert r.committed == 1 and len(r.blocked) == 1 and "missing" in r.blocked[0]
    assert Outbox(a).pending() == [job]


def test_ignored_path_blocks_only_its_job(repos):
    remote, a, _ = repos
    (a / ".gitignore").write_text("secret.log\n", encoding="utf-8")
    bad = queue_note(a, "secret.log", "x\n")
    queue_note(a, "ok.md")
    r = Outbox(a).sync()
    assert r.committed == 1 and "gitignored" in r.blocked[0] and Outbox(a).pending() == [bad]
    assert "ok.md" in git(remote, "ls-tree", "-r", "--name-only", "main")


def test_glob_characters_are_literal(repos):
    remote, a, _ = repos
    (a / "a1.md").write_text("not queued\n", encoding="utf-8")
    queue_note(a, "a[1].md")
    assert Outbox(a).sync().error is None
    files = git(remote, "ls-tree", "-r", "--name-only", "main").splitlines()
    assert "a[1].md" in files and "a1.md" not in files


def test_concurrent_sync_is_locked_out(repos):
    _, a, _ = repos
    queue_note(a)
    ob = Outbox(a)
    (ob.queue_dir / ".sync.lock").write_text("", encoding="utf-8")
    r = ob.sync()
    assert "another sync" in r.error and len(ob.pending()) == 1


def test_non_hub_state_md_conflict_is_not_auto_resolved(repos):
    _, a, b = repos
    for repo, text in [(a, "alice\n"), (b, "bob\n")]:
        queue_note(repo, "docs/state.md", text)
    assert Outbox(a).sync().error is None
    r = Outbox(b).sync()
    assert r.error and "docs/state.md" in r.error
    assert (b / "docs" / "state.md").read_text(encoding="utf-8") == "bob\n"
    assert not (b / ".git" / "rebase-merge").exists()
