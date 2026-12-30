import json
import pathlib
import random
import re
import sys

import pytest

from hub import context as ctx
from hub import personas as personas_mod
from hub.context import HANDOFF_PROTOCOL, NAMES_NOTE, ContextError, Layer, build_layers, claude_hook_output, render


def write(path: pathlib.Path, text: str) -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


@pytest.fixture
def tree(tmp_path):
    """groups/{AGENTS.md, a/, a/b/, a/c/} plus a project with AGENTS.md and .hub/state.md."""
    g = tmp_path / "groups"
    write(g / "AGENTS.md", "global rules\nLOCK: never commit secrets\n")
    write(g / "a" / "brief.md", "brief of a\n  LOCK: tests before merge\n")
    write(g / "a" / "state.md", "state of a\n")
    write(g / "a" / "b" / "brief.md", "brief of a/b\n")
    write(g / "a" / "b" / "state.md", "state of a/b\n")
    write(g / "a" / "c" / "brief.md", "SIBLING-SECRET brief of a/c\n")
    write(g / "a" / "c" / "state.md", "SIBLING-SECRET state of a/c\n")
    p = tmp_path / "proj"
    write(p / "AGENTS.md", "project agents\n")
    write(p / ".hub" / "state.md", "project state\n")
    return g, p


def names(layers):
    return [lay.name for lay in layers]


# ---- build_layers -------------------------------------------------------------------------

def test_layer_order_far_to_close(tree):
    g, p = tree
    layers = build_layers(project=p, groups_root=g, group="a/b", persona="coder", task="fix bug 7")
    assert names(layers) == [
        "Global", "Group a: brief", "Group a: state", "Group a/b: brief", "Group a/b: state",
        "Project: AGENTS.md", "Project: state", "Persona: Worker (Coder)", "Task",
    ]
    assert layers[-1].text == "fix bug 7"


def test_locks_collected_from_global_and_brief_only(tree):
    g, p = tree
    write(p / "AGENTS.md", "LOCK: project lines are not locks\n")
    write(g / "a" / "state.md", "state of a\nLOCK: agents cannot inject this\n")
    layers = {lay.name: lay for lay in build_layers(project=p, groups_root=g, group="a")}
    assert layers["Global"].locked == ["never commit secrets"]
    assert "LOCK:" not in layers["Global"].text
    assert layers["Group a: brief"].locked == ["tests before merge"]
    assert layers["Group a: state"].locked == []
    assert "LOCK: agents cannot inject this" in layers["Group a: state"].text
    assert layers["Project: AGENTS.md"].locked == []
    assert "LOCK: project lines" in layers["Project: AGENTS.md"].text
    assert "agents cannot inject this" not in render(list(layers.values())).split("\n\n## ")[0]


def test_lock_bullet_forms(tree):
    g, p = tree
    write(g / "AGENTS.md", "- LOCK: dash rule\n* LOCK: star rule\n  LOCK:indented\nnot a LOCK: line\n- LOCK:\n")
    (lay,) = build_layers(project=None, groups_root=g)
    assert lay.locked == ["dash rule", "star rule", "indented"]
    assert lay.text == "not a LOCK: line"


def test_bom_does_not_hide_first_lock(tree):
    g, p = tree
    (g / "AGENTS.md").write_bytes("\ufeffLOCK: bom rule\nbody\n".encode("utf-8"))
    (lay,) = build_layers(project=None, groups_root=g)
    assert lay.locked == ["bom rule"] and lay.text == "body"


def test_undecodable_file_does_not_abort(tree):
    g, p = tree
    (g / "a" / "brief.md").write_bytes(b"caf\xe9 brief\nLOCK: still locked\n")  # cp1252, not UTF-8
    layers = build_layers(project=p, groups_root=g, group="a/b")
    by = {lay.name: lay for lay in layers}
    assert by["Group a: brief"].locked == ["still locked"]
    assert "\ufffd" in by["Group a: brief"].text
    out = render(layers)
    assert "- never commit secrets" in out and "brief of a/b" in out and "project agents" in out


def test_unreadable_file_skipped_with_warning(tree, monkeypatch, capsys):
    g, p = tree
    bad = g / "a" / "brief.md"
    orig = pathlib.Path.read_bytes

    def read_bytes(self):
        if self == bad:
            raise PermissionError(13, "denied")
        return orig(self)

    monkeypatch.setattr(pathlib.Path, "read_bytes", read_bytes)
    layers = build_layers(project=p, groups_root=g, group="a/b")
    assert "Group a: brief" not in names(layers)
    assert "Group a/b: brief" in names(layers) and "Global" in names(layers)
    err = capsys.readouterr().err
    assert err.count("\n") == 1 and "groups/a/brief.md" in err and "PermissionError" in err


def test_file_symlink_escape_skipped(tree, tmp_path, capsys):
    g, p = tree
    secret = write(tmp_path / "outside.md", "OUTSIDE-SECRET\n")
    (g / "a" / "b" / "brief.md").unlink()
    (p / ".hub" / "state.md").unlink()
    try:
        (g / "a" / "b" / "brief.md").symlink_to(secret)
        (p / ".hub" / "state.md").symlink_to(secret)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not available")
    out = render(build_layers(project=p, groups_root=g, group="a/b"))
    assert "OUTSIDE-SECRET" not in out and "brief of a" in out
    err = capsys.readouterr().err
    assert "groups/a/b/brief.md" in err and ".hub/state.md" in err


def test_no_absolute_paths_in_output(tree, tmp_path):
    g, p = tree
    write(g / "AGENTS.md", "\n".join(f"global {i}" for i in range(400)))
    write(g / "a" / "state.md", "\n".join(f"s {i}" for i in range(100)))
    layers = build_layers(project=p, groups_root=g, group="a/b", persona="coder", task="t")
    sources = [lay.source for lay in layers]
    assert sources == ["groups/AGENTS.md", "groups/a/brief.md", "groups/a/state.md", "groups/a/b/brief.md",
                       "groups/a/b/state.md", "AGENTS.md", ".hub/state.md", "personas/coder.md", "task"]
    for budget in (10_000, 600, 200):
        out = render(layers, budget)
        for root in (tmp_path, tmp_path.resolve()):
            for form in (str(root), root.as_posix()):
                assert form not in out
        assert claude_hook_output(out).find(str(tmp_path).replace("\\", "\\\\")) == -1


def test_siblings_never_read(tree, monkeypatch):
    g, p = tree
    touched: list[pathlib.Path] = []
    for meth in ("read_text", "read_bytes", "open", "is_file", "exists", "iterdir", "glob"):
        orig = getattr(pathlib.Path, meth)

        def spy(self, *a, _orig=orig, **k):
            touched.append(pathlib.Path(self))
            return _orig(self, *a, **k)

        monkeypatch.setattr(pathlib.Path, meth, spy)
    layers = build_layers(project=p, groups_root=g, group="a/b")
    monkeypatch.undo()
    sibling = (g / "a" / "c").resolve()
    assert touched, "spy saw no file access"
    assert not [t for t in touched if t.resolve() == sibling or sibling in t.resolve().parents]
    assert "SIBLING-SECRET" not in render(layers)


@pytest.mark.parametrize("bad", [
    "..", "a/../c", "../outside", "a/./b", "/abs", "a//b", "", "a\\b", "..\\x", "C:/x", "C:x",
])
def test_group_escape_rejected(tree, bad):
    g, p = tree
    with pytest.raises(ValueError):
        build_layers(project=p, groups_root=g, group=bad)


def test_absolute_group_rejected(tree, tmp_path):
    g, p = tree
    with pytest.raises(ValueError):
        build_layers(project=p, groups_root=g, group=str(tmp_path.resolve()))


def test_symlink_escape_rejected(tree, tmp_path):
    g, p = tree
    (tmp_path / "outside").mkdir()
    try:
        (g / "link").symlink_to(tmp_path / "outside", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not available")
    with pytest.raises(ValueError):
        build_layers(project=p, groups_root=g, group="link")


def test_group_without_root_rejected(tree):
    with pytest.raises(ValueError):
        build_layers(project=None, group="a")


def test_missing_files_skipped(tmp_path):
    g = tmp_path / "groups"
    write(g / "x" / "y" / "state.md", "only state\n")
    assert names(build_layers(project=tmp_path / "nope", groups_root=g, group="x/y/z")) == ["Group x/y: state"]
    assert build_layers(project=None) == []


def test_state_capped_at_30_lines(tree):
    g, p = tree
    write(g / "a" / "state.md", "\n".join(f"line {i}" for i in range(80)))
    write(p / ".hub" / "state.md", "\n".join(f"p {i}" for i in range(80)))
    layers = {lay.name: lay for lay in build_layers(project=p, groups_root=g, group="a")}
    for key, src in (("Group a: state", "state.md"), ("Project: state", ".hub/state.md")):
        lines = layers[key].text.split("\n")
        assert len(lines) <= 30
        assert lines[-1].startswith("… trimmed, see ") and lines[-1].endswith(src)


def test_project_agents_first_100_lines(tree):
    g, p = tree
    write(p / "AGENTS.md", "\n".join(f"l{i}" for i in range(300)))
    (lay,) = [x for x in build_layers(project=p) if x.name == "Project: AGENTS.md"]
    lines = lay.text.split("\n")
    assert len(lines) <= 100 and lines[0] == "l0" and lines[-2] == f"l{len(lines) - 2}"


def test_char_budgets_enforced_and_locks_survive(tree):
    g, p = tree
    big = "\n".join(f"global filler line {i:04d}" for i in range(500)) + "\nLOCK: late rule\n"
    write(g / "AGENTS.md", big)
    write(g / "a" / "brief.md", "x" * 50 + "\n" + "\n".join("y" * 70 for _ in range(200)))
    layers = {lay.name: lay for lay in build_layers(project=p, groups_root=g, group="a")}
    assert len(layers["Global"].text) <= ctx.GLOBAL_CHARS
    assert layers["Global"].budget == ctx.GLOBAL_CHARS
    assert layers["Global"].locked == ["late rule"]  # lock after the cut is still collected
    assert len(layers["Group a: brief"].text) <= ctx.GROUP_CHARS
    gl = layers["Global"].text.split("\n")
    assert gl[-1] == "… trimmed, see groups/AGENTS.md"
    assert all(re.fullmatch(r"global filler line \d{4}", line) for line in gl[:-1])
    assert gl[:-1] == [f"global filler line {i:04d}" for i in range(len(gl) - 1)]  # whole lines, in order
    br = layers["Group a: brief"].text.split("\n")
    assert br[0] == "x" * 50 and br[-1] == "… trimmed, see groups/a/brief.md"
    assert br[1:-1] == ["y" * 70] * (len(br) - 2) and len(br) > 10


def test_persona_layer_uses_prompt_body(tree):
    g, p = tree
    (lay,) = build_layers(project=None, persona="coder")
    coder = personas_mod.load(personas_mod.PERSONAS_DIR / "coder.md")
    shell = "\n\n" + personas_mod.shell_note(coder)
    intro = "In this hub you are called **Worker** (the Coder). People and agents may name you either way.\n\n"
    assert lay.text == intro + coder.prompt + shell + HANDOFF_PROTOCOL + NAMES_NOTE and lay.source == "personas/coder.md"
    assert "hub:" not in lay.text and "---" not in lay.text.split("\n")[0]
    assert "Worker = coder" in NAMES_NOTE and "Architect = tech-lead" in NAMES_NOTE


@pytest.mark.parametrize("bad", ["nobody", "../coder", "Coder", "a/b"])
def test_unknown_persona_clear_error(bad):
    with pytest.raises(personas_mod.PersonaError, match="persona"):
        build_layers(project=None, persona=bad)


# ---- render -------------------------------------------------------------------------------

def test_render_sections_rules_first_closest_last(tree):
    g, p = tree
    out = render(build_layers(project=p, groups_root=g, group="a/b", task="the task"))
    assert out.startswith("## Rules (locked)\n- never commit secrets\n- tests before merge")
    heads = [line for line in out.split("\n") if line.startswith("## ")]
    assert heads[0] == "## Rules (locked)" and heads[-1] == "## Task"
    assert out.endswith("the task")


def test_render_skips_empty_and_dedupes_rules():
    layers = [Layer("A", "a", "", 0, ["r1"]), Layer("B", "b", "text b", 0, ["r1", "r2"])]
    assert render(layers) == "## Rules (locked)\n- r1\n- r2\n\n## B\ntext b"


def test_render_trims_farthest_first():
    far = Layer("Far", "far.md", "\n".join(f"far {i}" for i in range(100)), 0)
    close = Layer("Close", "task", "close text", 0)
    full = render([far, close], budget=100_000)
    out = render([far, close], budget=len(full) - 50)
    assert out.endswith("## Close\nclose text")
    assert "… trimmed, see far.md" in out
    assert len(out) <= len(full) - 50


def test_trim_note_kept_when_cut_twice(tree):
    g, p = tree
    write(g / "AGENTS.md", "\n".join(f"global filler {i:04d}" for i in range(500)))
    (lay,) = build_layers(project=None, groups_root=g)
    note = "… trimmed, see groups/AGENTS.md"
    assert lay.text.endswith("\n" + note)
    close = Layer("Close", "task", "close", 0)
    full = render([lay, close], budget=100_000)
    for cut in (1, 30, 300, 1500):  # 1 and 30: the stripped body would fit, the note must still be there
        out = render([lay, close], budget=len(full) - cut)
        assert out.count(note) == 1 and len(out) <= len(full) - cut
        assert out.endswith("## Close\nclose")


def test_render_drops_far_layer_when_no_room():
    far = Layer("Far", "far.md", "far " * 100, 0)
    close = Layer("Close", "task", "close", 0)
    assert render([far, close], budget=len("## Close\nclose")) == "## Close\nclose"


def test_locked_over_budget_raises():
    layers = [Layer("G", "g", "x", 0, ["a long locked rule " * 5])]
    with pytest.raises(ContextError, match="locked"):
        render(layers, budget=40)


def test_negative_budget_rejected():
    with pytest.raises(ValueError):
        render([], budget=-1)


def _random_layers(rng: random.Random) -> list[Layer]:
    layers = []
    for i in range(rng.randint(0, 7)):
        lines = ["".join(rng.choice("abc …é\t") for _ in range(rng.randint(0, 120)))
                 for _ in range(rng.randint(0, 40))]
        locked = [f"rule {i}.{j}" for j in range(rng.randint(0, 2))]
        layers.append(Layer(f"L{i}", f"src/{i}.md", "\n".join(lines).strip(), 0, locked))
    return layers


def test_render_property_never_over_budget():
    rng = random.Random(1234)
    checked = 0
    for _ in range(300):
        layers = _random_layers(rng)
        rules = [r for lay in layers for r in lay.locked]
        full = render(layers, budget=10**9)
        for budget in {0, 1, 10, 50, 200, len(full) // 2, len(full) - 1, len(full), rng.randint(0, 3000)}:
            budget = max(budget, 0)
            try:
                out = render(layers, budget)
            except ContextError:
                rules_len = len(render([Layer("x", "x", "", 0, rules)], budget=10**9))
                assert rules_len > budget
                continue
            checked += 1
            assert len(out) <= budget
            for r in rules:
                assert f"- {r}" in out
            if len(full) <= budget:
                assert out == full
            # Closer wins: if a layer section survives untrimmed, every closer one is present too.
            present = [lay for lay in layers if lay.text and f"## {lay.name}\n" in out]
            if present:
                first = layers.index(present[0])
                assert all(f"## {lay.name}\n" in out for lay in layers[first:] if lay.text)
    assert checked > 1000


# ---- hook output + CLI --------------------------------------------------------------------

def test_claude_hook_output_shape():
    text = 'line "one"\n… two'
    data = json.loads(claude_hook_output(text))
    assert data == {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": text}}
    assert json.loads(claude_hook_output("x", "PreCompact"))["hookSpecificOutput"]["hookEventName"] == "PreCompact"


def _run(argv, capsys):
    import argparse
    ap = argparse.ArgumentParser(prog="hub")
    ctx.register(ap.add_subparsers(dest="cmd", required=True))
    a = ap.parse_args(argv)
    rc = a.fn(a)
    out = capsys.readouterr()
    return rc, out.out, out.err


def test_cli_text_and_hook(tree, capsys, monkeypatch):
    g, p = tree
    monkeypatch.setenv("HUB_HOME", str(g.parent))  # HUB_HOME/groups == g
    rc, out, _ = _run(["context", "--project", str(p), "--group", "a/b", "--task", "T1"], capsys)
    assert rc == 0 and "## Group a/b: brief" in out and out.rstrip().endswith("T1")
    rc, out, _ = _run(["context", "--project", str(p), "--groups-root", str(g), "--format", "claude-hook",
                       "--budget", "300"], capsys)
    data = json.loads(out)
    assert rc == 0 and len(data["hookSpecificOutput"]["additionalContext"]) <= 300


def test_cli_errors_are_reported(tree, capsys, monkeypatch):
    g, p = tree
    monkeypatch.setenv("HUB_HOME", str(g.parent / "none"))
    rc, out, err = _run(["context", "--project", str(p), "--groups-root", str(g), "--group", "../x"], capsys)
    assert rc == 1 and out == "" and "group" in err
    rc, _, err = _run(["context", "--project", str(p), "--persona", "ghost"], capsys)
    assert rc == 1 and "unknown persona" in err


def test_default_groups_root_absent(tmp_path, monkeypatch):
    monkeypatch.setenv("HUB_HOME", str(tmp_path))
    assert ctx._default_groups_root() is None
    (tmp_path / "groups").mkdir()
    assert ctx._default_groups_root() == tmp_path / "groups"
