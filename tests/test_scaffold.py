import argparse
import json
import shutil
import subprocess

import pytest
import yaml

from hub import scaffold as sc


@pytest.fixture(autouse=True)
def hub_home(tmp_path, monkeypatch):
    home = tmp_path / "hubhome"
    monkeypatch.setenv("HUB_HOME", str(home))
    return home


def git(repo, *args):
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


@pytest.fixture(scope="session")
def repo_template(tmp_path_factory):
    """One initialised repo, copied per test: git subprocesses are slow on Windows."""
    path = tmp_path_factory.mktemp("template")
    git(path, "init", "-q")
    git(path, "config", "user.name", "Test")
    git(path, "config", "user.email", "test@example.com")
    return path


@pytest.fixture
def git_repo(repo_template):
    def make(path, remote=None):
        shutil.copytree(repo_template, path)
        if remote:
            git(path, "remote", "add", "origin", remote)
        return path
    return make


def snapshot(root):
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*")
            if p.is_file() and ".git" not in p.relative_to(root).parts[:1]}


# ---------------------------------------------------------------- detect

@pytest.mark.parametrize("files, stack, test_cmd", [
    ({"pyproject.toml": "[project]\nname='x'\n[project.optional-dependencies]\ndev=['pytest']\n"},
     ["python"], "python -m pytest"),
    ({"pyproject.toml": "[project]\nname='x'\n"}, ["python"], None),
    ({"setup.py": "from setuptools import setup\n", "requirements-dev.txt": "pytest\n"},
     ["python"], "python -m pytest"),
    ({"package.json": json.dumps({"name": "x", "scripts": {"test": "vitest"}})}, ["node"], "npm test"),
    ({"package.json": json.dumps({"name": "x"})}, ["node"], None),
    ({"package.json": json.dumps({"scripts": {"build": "tsc"}})}, ["node"], None),
    ({"package.json": json.dumps({"scripts": {"test": sc.NPM_PLACEHOLDER_TEST}})}, ["node"], None),
    ({"package.json": "{not json"}, ["node"], None),
    ({"package.json": json.dumps({"scripts": {"test": "jest"}}), "pnpm-lock.yaml": ""}, ["node"], "pnpm test"),
    ({"go.mod": "module x\n"}, ["go"], "go test ./..."),
    ({"Cargo.toml": "[package]\n"}, ["rust"], "cargo test"),
    ({"pom.xml": "<project/>"}, ["java"], "mvn test"),
    ({"build.gradle.kts": "", "gradlew": ""}, ["java"], "./gradlew test"),
    ({"src/App/App.csproj": "<Project/>"}, ["dotnet"], "dotnet test"),
    ({"App.csproj": "<Project/>"}, ["dotnet"], "dotnet test"),
    ({"App.sln": ""}, ["dotnet"], "dotnet test"),
    ({"README.md": "hi"}, [], None),
])
def test_detect(tmp_path, files, stack, test_cmd):
    proj = tmp_path / "my-proj"
    for rel, text in files.items():
        (proj / rel).parent.mkdir(parents=True, exist_ok=True)
        (proj / rel).write_text(text, encoding="utf-8")
    d = sc.detect(proj)
    assert d == sc.Detected(name="my-proj", stack=stack, test_cmd=test_cmd)


def test_detect_polyglot_takes_first_known_test_cmd(tmp_path):
    (tmp_path / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    (tmp_path / "package.json").write_text(json.dumps({"scripts": {"test": "jest"}}), encoding="utf-8")
    d = sc.detect(tmp_path)
    assert d.stack == ["python", "node"]
    assert d.test_cmd == "npm test"


# ---------------------------------------------------------------- scaffold

EXPECTED = {
    "AGENTS.md", "CLAUDE.md", ".hub/project.yml", ".hub/state.md", ".gitignore", ".gitattributes",
    ".hub/journal/.gitkeep", ".hub/decisions/.gitkeep", ".hub/personas/.gitkeep", ".hub/inbox/.gitkeep",
}


def rels(paths, root):
    return {p.relative_to(root).as_posix() for p in paths}


def test_new_project_creates_layout(tmp_path):
    proj = tmp_path / "fresh"
    out = sc.scaffold(proj, name="Fresh", stack=["python"], test_cmd="pytest -q")
    assert rels(out, proj) == EXPECTED
    assert (proj / "CLAUDE.md").read_text(encoding="utf-8") == "@AGENTS.md\n"
    cfg = yaml.safe_load((proj / ".hub/project.yml").read_text(encoding="utf-8"))
    assert cfg == {"name": "Fresh", "stack": ["python"], "commands": {"test": "pytest -q"},
                   "protected_paths": [".env", "credentials*"],
                   "default_personas": ["PM", "Coder", "Tester", "Reviewer"], "code_graph": "none"}
    gi = (proj / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert ".hub/worktrees/" in gi and ".hub/cache/" in gi
    assert ".hub/journal/** merge=union" in (proj / ".gitattributes").read_text(encoding="utf-8")
    state = (proj / ".hub/state.md").read_text(encoding="utf-8")
    assert state.startswith("# State (updated ") and len(state.splitlines()) < 30
    for d in ("journal", "decisions", "personas", "inbox"):
        assert (proj / ".hub" / d).is_dir()
    assert b"\r\n" not in (proj / "AGENTS.md").read_bytes()


def test_agents_md_is_short_index_without_invented_facts(tmp_path):
    (tmp_path / "README.md").write_text("# x\n", encoding="utf-8")
    sc.scaffold(tmp_path, name="demo", stack=["go"], test_cmd="go test ./...")
    text = (tmp_path / "AGENTS.md").read_text(encoding="utf-8")
    assert len(text.splitlines()) < 100
    for heading in ("## Status", "## Commands", "## Rules", "## Where things are"):
        assert heading in text
    assert text.startswith("# demo\n")
    assert "`go test ./...`" in text and "`README.md`" in text
    assert "Detailed docs" not in text   # no docs folder → not referenced


def test_agents_md_without_test_cmd_says_so(tmp_path):
    sc.scaffold(tmp_path)
    text = (tmp_path / "AGENTS.md").read_text(encoding="utf-8")
    assert "Test: not set yet" in text and "not detected yet" in text


def test_scaffold_uses_detect_defaults(tmp_path):
    proj = tmp_path / "svc"
    proj.mkdir()
    (proj / "go.mod").write_text("module svc\n", encoding="utf-8")
    sc.scaffold(proj)
    cfg = yaml.safe_load((proj / ".hub/project.yml").read_text(encoding="utf-8"))
    assert cfg["name"] == "svc" and cfg["stack"] == ["go"] and cfg["commands"]["test"] == "go test ./..."


def test_idempotent(tmp_path):
    proj = tmp_path / "p"
    sc.scaffold(proj)
    before = snapshot(proj)
    assert sc.scaffold(proj) == []
    assert sc.scaffold(proj, adopt=True) == []
    assert snapshot(proj) == before


def test_dry_run_writes_nothing(tmp_path):
    proj = tmp_path / "p"
    out = sc.scaffold(proj, dry_run=True)
    assert rels(out, proj) == EXPECTED
    assert not proj.exists()
    proj.mkdir()
    (proj / ".gitignore").write_bytes(b"node_modules/\n")
    out = sc.scaffold(proj, adopt=True, dry_run=True)
    assert rels(out, proj) == EXPECTED
    assert snapshot(proj) == {".gitignore": b"node_modules/\n"}


def test_existing_files_are_kept_and_appended(tmp_path):
    proj = tmp_path / "old"
    proj.mkdir()
    agents = b"# Old project\r\nReal rules here.\r\n"
    (proj / "AGENTS.md").write_bytes(agents)
    (proj / "CLAUDE.md").write_bytes(b"@AGENTS.md\n")
    (proj / ".gitignore").write_bytes(b"node_modules/\r\n/.hub/cache\r\n")     # CRLF, one line already there
    (proj / ".gitattributes").write_bytes(b"* text=auto")                    # no trailing newline
    out = sc.scaffold(proj, adopt=True)
    assert rels(out, proj) == EXPECTED - {"AGENTS.md", "CLAUDE.md"}
    assert (proj / "AGENTS.md").read_bytes() == agents
    assert (proj / "CLAUDE.md").read_bytes() == b"@AGENTS.md\n"
    assert (proj / ".gitignore").read_bytes() == b"node_modules/\r\n/.hub/cache\r\n# agent-hub\r\n.hub/worktrees/\r\n"
    assert (proj / ".gitattributes").read_bytes() == b"* text=auto\n# agent-hub\n.hub/journal/** merge=union\n"
    before = snapshot(proj)
    assert sc.scaffold(proj, adopt=True) == []
    assert snapshot(proj) == before


def test_marker_not_repeated_when_later_lines_go_missing(tmp_path):
    sc.scaffold(tmp_path)
    gi = tmp_path / ".gitignore"
    gi.write_text(gi.read_text(encoding="utf-8").replace(".hub/cache/\n", ""), encoding="utf-8")
    assert rels(sc.scaffold(tmp_path), tmp_path) == {".gitignore"}
    assert gi.read_text(encoding="utf-8").count("# agent-hub") == 1
    assert gi.read_text(encoding="utf-8").count(".hub/cache/") == 1


def test_adopt_leaves_custom_claude_md_untouched_and_reports(tmp_path):
    claude = b"# My rules\n\nUse tabs.\n"
    (tmp_path / "CLAUDE.md").write_bytes(claude)
    out = sc.scaffold(tmp_path, adopt=True)
    assert "CLAUDE.md" not in rels(out, tmp_path)
    assert (tmp_path / "CLAUDE.md").read_bytes() == claude
    note = sc.claude_md_note(tmp_path)
    assert "left untouched" in note and "@AGENTS.md" in note


def test_claude_md_note(tmp_path):
    assert sc.claude_md_note(tmp_path) is None
    (tmp_path / "CLAUDE.md").write_text("@AGENTS.md\n", encoding="utf-8")
    assert sc.claude_md_note(tmp_path) is None
    (tmp_path / "CLAUDE.md").write_text("@AGENTS.md\n\nExtra rule.\n", encoding="utf-8")
    assert "already imports" in sc.claude_md_note(tmp_path)


def test_existing_nonempty_hub_dir_gets_no_gitkeep(tmp_path):
    (tmp_path / ".hub/journal").mkdir(parents=True)
    (tmp_path / ".hub/journal/2026-01-01.md").write_text("x", encoding="utf-8")
    (tmp_path / ".hub/inbox").mkdir()    # empty → still needs a .gitkeep for git to keep it
    out = rels(sc.scaffold(tmp_path, adopt=True), tmp_path)
    assert ".hub/journal/.gitkeep" not in out and ".hub/inbox/.gitkeep" in out


def test_adopt_requires_existing_folder(tmp_path):
    with pytest.raises(FileNotFoundError):
        sc.scaffold(tmp_path / "missing", adopt=True)
    (tmp_path / "file").write_text("x", encoding="utf-8")
    with pytest.raises(NotADirectoryError):
        sc.scaffold(tmp_path / "file")


# ---------------------------------------------------------------- register_project

def test_register_project_writes_projects_yml(tmp_path, hub_home, git_repo):
    a = git_repo(tmp_path / "a", "https://github.com/me/a.git")
    b = git_repo(tmp_path / "b", "git@github.com:me/b.git")
    sc.register_project(a)
    sc.register_project(b)
    reg = hub_home / "projects.yml"
    data = yaml.safe_load(reg.read_text(encoding="utf-8"))
    assert data == {"https://github.com/me/a.git": str(a.resolve()), "git@github.com:me/b.git": str(b.resolve())}
    before = reg.read_bytes()
    sc.register_project(a)
    assert reg.read_bytes() == before


def test_register_project_updates_moved_path(tmp_path, hub_home, git_repo):
    url = "https://github.com/me/a.git"
    sc.register_project(git_repo(tmp_path / "a", url))
    moved = git_repo(tmp_path / "moved", url)
    sc.register_project(moved)
    assert yaml.safe_load((hub_home / "projects.yml").read_text(encoding="utf-8")) == {url: str(moved.resolve())}


def test_register_project_without_remote_raises_and_writes_nothing(tmp_path, hub_home, git_repo):
    with pytest.raises(sc.NoRemote, match="origin"):
        sc.register_project(git_repo(tmp_path / "local"))
    with pytest.raises(sc.NoRemote):
        sc.register_project(tmp_path)   # not a git repo at all
    assert not (hub_home / "projects.yml").exists()


def test_register_project_refuses_to_clobber_bad_file(tmp_path, hub_home, git_repo):
    hub_home.mkdir()
    (hub_home / "projects.yml").write_text("- a list\n", encoding="utf-8")
    with pytest.raises(ValueError, match="not a mapping"):
        sc.register_project(git_repo(tmp_path / "a", "https://x/a.git"))
    assert (hub_home / "projects.yml").read_text(encoding="utf-8") == "- a list\n"


# ---------------------------------------------------------------- CLI

def cli(argv):
    ap = argparse.ArgumentParser(prog="hub")
    sc.register(ap.add_subparsers(dest="cmd", required=True))
    a = ap.parse_args(argv)
    return a.fn(a)


def test_cli_new_project(tmp_path, hub_home, capsys, git_repo):
    proj = git_repo(tmp_path / "np", "https://github.com/me/np.git")
    assert cli(["new-project", str(proj), "--name", "NP", "--stack", "python, node", "--test-cmd", "make test"]) == 0
    out = capsys.readouterr().out
    assert "created: AGENTS.md" in out and "registered in" in out
    cfg = yaml.safe_load((proj / ".hub/project.yml").read_text(encoding="utf-8"))
    assert cfg["name"] == "NP" and cfg["stack"] == ["python", "node"] and cfg["commands"]["test"] == "make test"
    assert "https://github.com/me/np.git" in yaml.safe_load((hub_home / "projects.yml").read_text(encoding="utf-8"))
    assert cli(["new-project", str(proj)]) == 0
    assert "nothing to do" in capsys.readouterr().out


def test_cli_adopt_dry_run_and_report(tmp_path, hub_home, capsys):
    proj = tmp_path / "legacy"
    proj.mkdir()
    (proj / "CLAUDE.md").write_text("# Mine\n", encoding="utf-8")
    (proj / ".gitignore").write_text("x\n", encoding="utf-8")
    assert cli(["adopt", str(proj), "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "would create: AGENTS.md" in out and "would change: .gitignore" in out
    assert "note: CLAUDE.md has its own content" in out
    assert not (proj / "AGENTS.md").exists() and not hub_home.exists()
    assert cli(["adopt", str(proj)]) == 0
    out = capsys.readouterr().out
    assert "changed: .gitignore" in out and "not registered:" in out
    assert (proj / "CLAUDE.md").read_text(encoding="utf-8") == "# Mine\n"


def test_cli_adopt_missing_folder(tmp_path, capsys):
    assert cli(["adopt", str(tmp_path / "nope")]) == 1
    assert "error:" in capsys.readouterr().out


# ---------------------------------------------------------------- review fixes

def symlink_or_skip(link, target, is_dir=False):
    try:
        link.symlink_to(target, target_is_directory=is_dir)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not permitted here")


def test_register_project_malformed_yaml_is_valueerror(tmp_path, hub_home, capsys, git_repo):
    hub_home.mkdir()
    bad = "key: [unclosed\n"
    (hub_home / "projects.yml").write_text(bad, encoding="utf-8")
    proj = git_repo(tmp_path / "a", "https://x/a.git")
    with pytest.raises(ValueError, match="not valid YAML"):
        sc.register_project(proj)
    assert (hub_home / "projects.yml").read_text(encoding="utf-8") == bad
    assert cli(["adopt", str(proj)]) == 0
    assert "not registered: " in capsys.readouterr().out


def test_git_timeout_becomes_runtimeerror(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise subprocess.TimeoutExpired(cmd="git", timeout=30)
    monkeypatch.setattr(sc.subprocess, "run", boom)
    with pytest.raises(RuntimeError, match="failed"):
        sc.register_project(tmp_path)


@pytest.mark.parametrize("url, clean", [
    ("https://user:token@host/o/r.git", "https://host/o/r.git"),
    ("http://token@host:8080/o/r.git", "http://host:8080/o/r.git"),
    ("ssh://git:secret@host/o/r.git", "ssh://git@host/o/r.git"),
    ("ssh://git@host/o/r.git", "ssh://git@host/o/r.git"),
    ("git@github.com:me/r.git", "git@github.com:me/r.git"),
    ("https://github.com/me/r.git", "https://github.com/me/r.git"),
])
def test_strip_credentials(url, clean):
    assert sc._strip_credentials(url) == clean


def test_register_project_stores_url_without_credentials(tmp_path, hub_home, git_repo):
    sc.register_project(git_repo(tmp_path / "a", "https://user:token@host/o/r.git"))
    text = (hub_home / "projects.yml").read_text(encoding="utf-8")
    assert "token" not in text and "https://host/o/r.git" in yaml.safe_load(text)


def test_register_project_lock_and_no_leftovers(tmp_path, hub_home, monkeypatch, git_repo):
    proj = git_repo(tmp_path / "a", "https://x/a.git")
    sc.register_project(proj)
    assert sorted(p.name for p in hub_home.iterdir()) == ["projects.yml"]
    (hub_home / "projects.yml.lock").write_text("", encoding="utf-8")
    monkeypatch.setattr(sc, "LOCK_TIMEOUT_S", 0.1)
    with pytest.raises(RuntimeError, match="locked"):
        sc.register_project(git_repo(tmp_path / "b", "https://x/b.git"))
    assert "https://x/b.git" not in yaml.safe_load((hub_home / "projects.yml").read_text(encoding="utf-8"))


def test_register_monorepo_subfolders(tmp_path, hub_home, git_repo):
    repo = git_repo(tmp_path / "mono", "https://x/mono.git")
    (repo / "apps" / "web").mkdir(parents=True)
    (repo / "svc").mkdir()
    sc.register_project(repo)
    sc.register_project(repo / "apps" / "web")
    sc.register_project(repo / "svc")
    data = yaml.safe_load((hub_home / "projects.yml").read_text(encoding="utf-8"))
    assert data == {
        "https://x/mono.git": str(repo.resolve()),
        "https://x/mono.git#apps/web": str((repo / "apps" / "web").resolve()),
        "https://x/mono.git#svc": str((repo / "svc").resolve()),
    }


def test_gitignore_note(tmp_path, capsys, git_repo):
    assert sc.gitignore_note(tmp_path) is None               # not a git repo
    repo = git_repo(tmp_path / "r")
    sc.scaffold(repo, adopt=True)
    assert sc.gitignore_note(repo) is None
    ignore = repo / ".gitignore"
    ignore.write_bytes(ignore.read_bytes() + b".hub/\n")
    before = ignore.read_bytes()
    assert "ignored by git" in sc.gitignore_note(repo)
    assert cli(["adopt", str(repo)]) == 0
    assert "note: .hub/state.md is ignored by git" in capsys.readouterr().out
    assert ignore.read_bytes() == before


def test_claude_md_symlink_to_agents_md_is_fine(tmp_path):
    (tmp_path / "AGENTS.md").write_text("# real\n", encoding="utf-8")
    symlink_or_skip(tmp_path / "CLAUDE.md", "AGENTS.md")
    assert sc.claude_md_note(tmp_path) is None
    assert "CLAUDE.md" not in rels(sc.scaffold(tmp_path, adopt=True), tmp_path)


def test_dangling_symlinks_are_reported_not_written(tmp_path):
    symlink_or_skip(tmp_path / "CLAUDE.md", "missing-target.md")
    symlink_or_skip(tmp_path / ".gitignore", "missing-ignore")
    out = rels(sc.scaffold(tmp_path, adopt=True), tmp_path)
    assert "CLAUDE.md" not in out and ".gitignore" not in out
    assert not (tmp_path / "missing-target.md").exists() and not (tmp_path / "missing-ignore").exists()
    found = sc.notes(tmp_path)
    assert "CLAUDE.md is a broken symlink; left untouched" in found
    assert ".gitignore is a broken symlink; left untouched" in found


def test_empty_test_cmd_means_none(tmp_path):
    (tmp_path / "go.mod").write_text("module x\n", encoding="utf-8")
    sc.scaffold(tmp_path, test_cmd="  ")
    assert yaml.safe_load((tmp_path / ".hub/project.yml").read_text(encoding="utf-8"))["commands"]["test"] is None
