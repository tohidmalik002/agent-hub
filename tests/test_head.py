"""Tests for hub/head/daemon.py: config, dotenv, mentions, ProjectManager and Head.

No discord or network: a real Db in tmp_path, fake bot/manager objects, and plain test
functions running async code with asyncio.run.
"""
from __future__ import annotations

import asyncio
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from hub import discord_bot as dbot
from hub import messages as messages_mod
from hub.db import Db, Instance
from hub.head import Guards
from hub.head.daemon import (
    frame_delivery,
    Head,
    HeadConfig,
    NewProjectService,
    ProjectManager,
    add_discord_group,
    add_head_project,
    load_dotenv_token,
    load_head_config,
    mentions,
    wire_new_project,
)

OWNER_ID = 222


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setenv("HUB_HOME", str(tmp_path))
    database = Db(tmp_path / "hub.db")
    yield database
    database.close()


class FakeBot:
    def __init__(self, owner_id: int = OWNER_ID) -> None:
        self.config = SimpleNamespace(owner_id=owner_id, channel_for_group=lambda group: None)
        self.summon_calls: list[tuple[Any, ...]] = []
        self.agent_events: list[tuple[str, Any]] = []
        self.cards: list[tuple[messages_mod.Message, str]] = []

    def _group_for_channel(self, channel: Any) -> str | None:
        return "g1" if getattr(channel, "name", None) == "g1" else None

    async def _do_summon(
        self, channel: Any, persona: str, task: str, harness: str, model: str | None
    ) -> str:
        self.summon_calls.append((channel, persona, task, harness, model))
        return f"summoned {persona}"

    async def on_agent_event(self, instance_id: str, event: Any) -> None:
        self.agent_events.append((instance_id, event))

    async def post_card(self, message: messages_mod.Message, instance_id: str) -> None:
        self.cards.append((message, instance_id))


class FakeManager:
    def __init__(self, db: Db) -> None:
        self.db = db
        self.calls: list[tuple[Any, ...]] = []

    async def summon(
        self,
        persona: str,
        group: str,
        workdir: Path,
        task: str,
        *,
        harness: str = "opencode",
        model: str | None = None,
    ) -> Instance:
        self.calls.append(("summon", persona, group, workdir, task, harness, model))
        return self.db.add_instance(
            persona, group, node="n1", harness=harness, workdir=str(workdir), model=model
        )

    async def send(self, instance_id: str, text: str) -> None:
        self.calls.append(("send", instance_id, text))

    async def stop(self, instance_id: str) -> None:
        self.calls.append(("stop", instance_id))

    async def resume(self, instance_id: str) -> None:
        self.calls.append(("resume", instance_id))


class FakeChannel:
    def __init__(self, name: str, channel_id: str | None = None) -> None:
        self.name = name
        if channel_id is not None:
            self.id = channel_id


def _head(
    db: Db,
    *,
    hop_cap: int = 5,
    projects: dict[str, Path] | None = None,
    harness: str = "opencode",
) -> tuple[Head, FakeManager, FakeBot]:
    inner = FakeManager(db)
    bot = FakeBot()
    head = Head(db, ProjectManager(inner, projects or {}), Guards(db, hop_cap=hop_cap), harness=harness)
    head.bot = bot
    return head, inner, bot


def _add_instance(
    db: Db, tmp_path: Path, persona: str, group: str = "g1", **fields: Any
) -> Instance:
    inst = db.add_instance(
        persona, group, node="n1", harness="opencode", workdir=str(tmp_path / "proj")
    )
    if fields:
        db.update_instance(inst.id, **fields)
    return inst


def _hub_message(
    frm: str,
    to: str,
    *,
    task: str = "t1",
    refs: list[str] | None = None,
    body: dict[str, Any] | None = None,
) -> tuple[messages_mod.Message, str]:
    raw = messages_mod.Message(
        type="info",
        task=task,
        status="submitted",
        frm=frm,
        to=to,
        refs=list(refs or []),
        body=dict(body or {}),
    )
    text = messages_mod.render(raw)
    return messages_mod.parse(text), text


def _unset(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    """Remove an env var and let monkeypatch restore the original value on teardown."""
    monkeypatch.setenv(name, "")
    monkeypatch.delenv(name)


# -- config ----------------------------------------------------------------


def test_load_head_config_defaults_when_missing(tmp_path):
    cfg = load_head_config(tmp_path / "head.yml")
    assert cfg.projects == {}
    assert cfg.serve is None
    assert cfg.hop_cap == 5
    assert cfg.idle_timeout == 900.0
    assert cfg.harness == "opencode"


def test_load_head_config_reads_projects_serve_hop_cap(tmp_path):
    path = tmp_path / "head.yml"
    path.write_text(
        "projects:\n  g1: ~/proj-a\nserve: [g1, g2]\nhop_cap: 3\n", encoding="utf-8"
    )
    cfg = load_head_config(path)
    assert cfg.projects == {"g1": Path("~/proj-a").expanduser()}
    assert cfg.serve == ["g1", "g2"]
    assert cfg.hop_cap == 3


def test_load_head_config_rejects_zero_hop_cap(tmp_path):
    path = tmp_path / "head.yml"
    path.write_text("hop_cap: 0\n", encoding="utf-8")
    with pytest.raises(ValueError):
        load_head_config(path)


def test_load_head_config_rejects_non_list_serve(tmp_path):
    path = tmp_path / "head.yml"
    path.write_text("serve: g1\n", encoding="utf-8")
    with pytest.raises(ValueError):
        load_head_config(path)


# -- dotenv and mentions ---------------------------------------------------


def test_load_dotenv_token_reads_only_discord_token(tmp_path, monkeypatch):
    _unset(monkeypatch, "DISCORD_TOKEN")
    env_file = tmp_path / ".env"
    env_file.write_text(
        "HUB_TEST_OTHER=ignored\n# comment\nDISCORD_TOKEN=secret-one\nHUB_TEST_ANOTHER=ignored\n",
        encoding="utf-8",
    )
    load_dotenv_token([env_file])
    assert os.environ["DISCORD_TOKEN"] == "secret-one"
    assert "HUB_TEST_OTHER" not in os.environ
    assert "HUB_TEST_ANOTHER" not in os.environ


def test_load_dotenv_token_keeps_existing_env_value(tmp_path, monkeypatch):
    monkeypatch.setenv("DISCORD_TOKEN", "already-set")
    env_file = tmp_path / ".env"
    env_file.write_text("DISCORD_TOKEN=from-file\n", encoding="utf-8")
    load_dotenv_token([env_file])
    assert os.environ["DISCORD_TOKEN"] == "already-set"


def test_load_dotenv_token_ignores_other_keys(tmp_path, monkeypatch):
    _unset(monkeypatch, "DISCORD_TOKEN")
    env_file = tmp_path / ".env"
    env_file.write_text("MY_DISCORD_TOKEN=no\nTOKEN=no\n", encoding="utf-8")
    load_dotenv_token([env_file])
    assert "DISCORD_TOKEN" not in os.environ


def test_mentions_finds_personas_not_discord_mentions_or_emails():
    assert mentions("@tester do x") == ["tester"]
    assert mentions("ping @Tester and @reviewer, then @tester") == ["tester", "reviewer"]
    assert mentions("<@123> <@!456> bob@example.com") == []


# -- ProjectManager --------------------------------------------------------


def test_project_manager_uses_mapped_project_path(db, tmp_path):
    inner = FakeManager(db)
    mapped = tmp_path / "mapped-project"
    other = tmp_path / "other-workdir"
    manager = ProjectManager(inner, {"g1": mapped})

    inst = asyncio.run(
        manager.summon("coder", "g1", other, "do it", harness="claude", model="m1")
    )
    assert mapped.is_dir()
    assert inner.calls[0] == ("summon", "coder", "g1", mapped, "do it", "claude", "m1")
    assert inst.group == "g1"
    assert Path(inst.workdir) == mapped

    inst2 = asyncio.run(manager.summon("tester", "g2", other, "check"))
    assert other.is_dir()
    assert inner.calls[1][3] == other
    assert Path(inst2.workdir) == other


# -- on_owner_message ------------------------------------------------------


def test_on_owner_message_unmapped_channel_returns_none(db):
    head, inner, bot = _head(db)
    channel = FakeChannel("other")
    assert asyncio.run(head.on_owner_message(channel, "hello")) is None
    assert inner.calls == []
    assert bot.summon_calls == []


def test_on_owner_message_plain_text_summons_chief_without_live_chief(db, tmp_path):
    head, inner, bot = _head(db, harness="claude")
    channel = FakeChannel("g1")
    result = asyncio.run(head.on_owner_message(channel, "hello there"))
    assert result == "summoned pm"
    assert bot.summon_calls == [(channel, "pm", "hello there", "claude", None)]
    assert inner.calls == []


def test_on_owner_message_plain_text_goes_to_live_chief(db, tmp_path):
    head, inner, bot = _head(db)
    _add_instance(db, tmp_path, "pm", "g1", state="done")
    _add_instance(db, tmp_path, "operator", "g1", state="working")  # a live Guide is no longer the default
    live = _add_instance(db, tmp_path, "pm", "g1", state="working")
    channel = FakeChannel("g1")
    result = asyncio.run(head.on_owner_message(channel, "hello there"))
    assert result is None
    assert inner.calls == [("send", live.id, "hello there")]
    assert bot.summon_calls == []


def test_on_owner_message_mention_summons_tester(db):
    head, inner, bot = _head(db)
    channel = FakeChannel("g1")
    result = asyncio.run(head.on_owner_message(channel, "@tester do x"))
    assert result == "summoned tester"
    assert bot.summon_calls == [(channel, "tester", "@tester do x", "opencode", None)]
    assert inner.calls == []


def test_on_owner_message_mention_goes_to_live_tester(db, tmp_path):
    head, inner, bot = _head(db)
    tester = _add_instance(db, tmp_path, "tester", "g1", state="idle")
    channel = FakeChannel("g1")
    result = asyncio.run(head.on_owner_message(channel, "@tester do x"))
    assert result is None
    assert inner.calls == [("send", tester.id, "@tester do x")]
    assert bot.summon_calls == []


# -- deliver ---------------------------------------------------------------


def test_deliver_to_you_is_not_agent(db, tmp_path):
    head, inner, bot = _head(db)
    sender = _add_instance(db, tmp_path, "coder", "g1")
    msg, _ = _hub_message(sender.id, "you")
    assert asyncio.run(head.deliver(sender.id, msg)) == "not-agent"
    assert inner.calls == []
    assert bot.summon_calls == []
    assert bot.cards == []


def test_deliver_to_persona_without_live_instance_summons(db, tmp_path):
    head, inner, bot = _head(db)
    sender = _add_instance(db, tmp_path, "coder", "g1")
    dead = _add_instance(db, tmp_path, "tester", "g1", state="done")
    msg, text = _hub_message(sender.id, "tester")

    result = asyncio.run(head.deliver(sender.id, msg))
    assert result.startswith("summoned ")
    assert len(inner.calls) == 1
    framed = frame_delivery("coder", msg.task, msg)
    assert inner.calls[0] == (
        "summon", "tester", "g1", tmp_path / "proj", framed, "opencode", None
    )
    assert framed.startswith("Message from coder") and text in framed
    new = db.instance(result.split()[1])
    assert new is not None and new.id != dead.id
    assert new.persona == "tester" and new.group == "g1"


def test_deliver_to_live_persona_sends(db, tmp_path):
    head, inner, bot = _head(db)
    sender = _add_instance(db, tmp_path, "coder", "g1")
    tester = _add_instance(db, tmp_path, "tester", "g1", state="idle")
    msg, text = _hub_message(sender.id, "tester")

    assert asyncio.run(head.deliver(sender.id, msg)) == f"sent {tester.id}"
    assert inner.calls == [("send", tester.id, frame_delivery("coder", msg.task, msg))]
    assert bot.summon_calls == []


def test_deliver_hop_cap_tells_live_pm(db, tmp_path):
    head, inner, bot = _head(db, hop_cap=1)
    sender = _add_instance(db, tmp_path, "coder", "g1")
    pm = _add_instance(db, tmp_path, "pm", "g1", state="idle")
    head.guards.record_hop("chain-1", "x", "y", None)
    msg, _ = _hub_message(sender.id, "tester", task="chain-1")

    result = asyncio.run(head.deliver(sender.id, msg))
    assert result == f"halted: hop cap reached; told {pm.id}"
    assert len(inner.calls) == 1
    kind, target_id, note = inner.calls[0]
    assert kind == "send" and target_id == pm.id
    assert "hop cap reached" in note and "chain-1" in note and sender.id in note
    assert bot.cards == []
    assert len(db.events(kind="hop")) == 1


def test_deliver_hop_cap_without_pm_posts_owner_card(db, tmp_path):
    head, inner, bot = _head(db, hop_cap=1)
    sender = _add_instance(db, tmp_path, "coder", "g1")
    _add_instance(db, tmp_path, "pm", "g1", state="done")
    head.guards.record_hop("chain-2", "x", "y", None)
    msg, _ = _hub_message(sender.id, "tester", task="chain-2")

    result = asyncio.run(head.deliver(sender.id, msg))
    assert result == "halted: hop cap reached; asked owner"
    assert inner.calls == []
    assert len(bot.cards) == 1
    card, instance_id = bot.cards[0]
    assert instance_id == sender.id
    assert card.type == "question" and card.to == "you" and card.task == "chain-2"
    assert "hop cap reached" in card.body["question"]


# -- on_agent_event --------------------------------------------------------


def test_on_agent_event_forwards_all_but_delivers_only_valid_message_events(db, tmp_path):
    head, inner, bot = _head(db)
    sender = _add_instance(db, tmp_path, "coder", "g1")
    _, valid_text = _hub_message(sender.id, "tester")
    events = [
        SimpleNamespace(kind="thought", text=valid_text),
        SimpleNamespace(kind="message", text="plain text, no hub block"),
        SimpleNamespace(kind="tool_call", text=valid_text),
        SimpleNamespace(kind="message", text="```hub\ntype: info\n```"),
    ]
    for event in events:
        asyncio.run(head.on_agent_event(sender.id, event))

    assert bot.agent_events == [(sender.id, event) for event in events]
    assert inner.calls == []
    assert bot.summon_calls == []
    assert bot.cards == []


def test_on_agent_event_delivers_valid_hub_message(db, tmp_path):
    head, inner, bot = _head(db)
    sender = _add_instance(db, tmp_path, "coder", "g1")
    tester = _add_instance(db, tmp_path, "tester", "g1", state="idle")
    _, text = _hub_message(sender.id, "tester")
    # A turn streams in chunks; the head delivers once the turn is done.
    chunks = [SimpleNamespace(kind="message", text=text[:20]), SimpleNamespace(kind="message", text=text[20:])]
    done = SimpleNamespace(kind="done", text="end_turn")

    async def run():
        for ev in [*chunks, done]:
            await head.on_agent_event(sender.id, ev)

    asyncio.run(run())
    assert bot.agent_events == [(sender.id, ev) for ev in [*chunks, done]]
    msg = messages_mod.parse(text)
    assert inner.calls == [("send", tester.id, frame_delivery("coder", msg.task, msg))]
    assert bot.summon_calls == []


# ---- behaviour found in the live sandbox test -------------------------------------------------------------

from hub.head.daemon import extract_message, parse_turn  # noqa: E402

_DONE_WITH_COLON = """All good.

```hub
type: done
task: t1
status: completed
from: coder
to: pm
refs: []
evidence: Test printed hello. Diff vs main: 1 file changed
```"""


def test_extract_repairs_colon_in_value_and_drops_leading_prose():
    m = extract_message(_DONE_WITH_COLON)
    assert m is not None and m.type == "done" and m.to == "pm"
    assert m.body["evidence"].endswith("Diff vs main: 1 file changed")


def test_parse_turn_none_without_block_and_error_when_unreadable():
    assert parse_turn("just prose") is None
    with pytest.raises(messages_mod.MessageError):
        parse_turn("```hub\ntype: done\n")  # unterminated


def test_unreadable_block_is_reported_back_at_most_twice(db, tmp_path):
    head, inner, bot = _head(db)
    sender = _add_instance(db, tmp_path, "coder", "g1")
    bad = SimpleNamespace(kind="message", text="```hub\ntype: nope\ntask: t\n```")
    done = SimpleNamespace(kind="done", text="end_turn")

    async def turn():
        await head.on_agent_event(sender.id, bad)
        await head.on_agent_event(sender.id, done)

    for _ in range(3):
        asyncio.run(turn())
    sends = [c for c in inner.calls if c[0] == "send" and c[1] == sender.id]
    assert len(sends) == 2 and "not delivered" in sends[0][2]


def test_replayed_history_is_neither_posted_nor_delivered(db, tmp_path):
    head, inner, bot = _head(db)
    sender = _add_instance(db, tmp_path, "coder", "g1")
    _add_instance(db, tmp_path, "tester", "g1", state="idle")
    _, text = _hub_message(sender.id, "tester")

    async def run():
        await head.on_agent_event(sender.id, SimpleNamespace(kind="message", text=text, replay=True))
        await head.on_agent_event(sender.id, SimpleNamespace(kind="done", text="end_turn", replay=True))

    asyncio.run(run())
    assert bot.agent_events == [] and inner.calls == []


def test_owner_bound_question_becomes_a_card_not_a_delivery(db, tmp_path):
    head, inner, bot = _head(db)
    sender = _add_instance(db, tmp_path, "coder", "g1")
    q = ("```hub\ntype: question\ntask: t1\nstatus: input-required\nfrom: coder\nto: you\nrefs: []\n"
         "question: Which name?\noptions: [a, b]\ndefault: a\n```")

    async def run():
        await head.on_agent_event(sender.id, SimpleNamespace(kind="message", text=q))
        await head.on_agent_event(sender.id, SimpleNamespace(kind="done", text="end_turn"))

    asyncio.run(run())
    assert [c[0].type for c in bot.cards] == ["question"] and inner.calls == []


# ---- worktree per code-writing persona ----------------------------------------------------------------------

import subprocess  # noqa: E402

from hub.head.daemon import ProjectManager, main_checkout, make_worktree  # noqa: E402


def _repo(path):
    path.mkdir()
    run = lambda *a: subprocess.run(["git", *a], cwd=path, check=True, capture_output=True)  # noqa: E731
    run("init", "-q", "-b", "main")
    run("config", "user.email", "t@t")
    run("config", "user.name", "t")
    (path / "a.txt").write_text("a\n")
    run("add", "a.txt")
    run("commit", "-qm", "init")
    return path


def test_make_worktree_new_branch_excluded_and_maps_back(tmp_path):
    repo = _repo(tmp_path / "proj")
    wt = make_worktree(repo, "coder")
    assert wt.parent == repo / ".hub" / "worktrees" and (wt / "a.txt").exists()
    branch = subprocess.run(["git", "branch", "--show-current"], cwd=wt, capture_output=True, text=True).stdout
    assert branch.strip() == f"hub/coder/{wt.name}"
    assert subprocess.run(["git", "status", "--porcelain"], cwd=repo, capture_output=True, text=True).stdout == ""
    assert main_checkout(wt).resolve() == repo.resolve()


def test_make_worktree_from_base_branch_and_rejects_bad_refs(tmp_path):
    repo = _repo(tmp_path / "proj")
    coder = make_worktree(repo, "coder")
    (coder / "b.txt").write_text("b\n")
    subprocess.run(["git", "add", "b.txt"], cwd=coder, check=True)
    subprocess.run(["git", "commit", "-qm", "b"], cwd=coder, check=True)
    branch = f"hub/coder/{coder.name}"
    tester = make_worktree(repo, "tester", base=branch)
    assert (tester / "b.txt").exists()
    for bad in ("--upload-pack=x", "a..b", "nope/missing"):
        with pytest.raises((ValueError, RuntimeError)):
            make_worktree(repo, "tester", base=bad)


def test_project_manager_worktree_for_coder_not_for_pm(db, tmp_path):
    repo = _repo(tmp_path / "proj")
    inner = FakeManager(db)
    pm_ = ProjectManager(inner, {"g1": repo})
    coder = asyncio.run(pm_.summon("coder", "g1", tmp_path / "x", "do it"))
    pm = asyncio.run(pm_.summon("pm", "g1", tmp_path / "x", "plan"))
    assert Path(coder.workdir).parent == repo / ".hub" / "worktrees"
    assert "own git worktree" in inner.calls[0][4] and inner.calls[0][4].endswith("do it")
    assert Path(pm.workdir) == repo and inner.calls[1][4] == "plan"


def test_persona_spec_edits_allowed_only_in_own_worktree(tmp_path):
    import json
    from hub.acp.adapter import HarnessSpec
    from hub.head.daemon import persona_spec
    spec = HarnessSpec(name="opencode", command=["opencode", "acp"], env={"OPENCODE_CONFIG_CONTENT": "{}"})
    wt = SimpleNamespace(persona="coder", workdir=str(tmp_path / "p" / ".hub" / "worktrees" / "coder-abc"))
    main = SimpleNamespace(persona="coder", workdir=str(tmp_path / "p"))
    perm_wt = json.loads(persona_spec(wt, spec).env["OPENCODE_CONFIG_CONTENT"])["permission"]
    perm_main = json.loads(persona_spec(main, spec).env["OPENCODE_CONFIG_CONTENT"])["permission"]
    assert perm_wt["edit"] == "allow" and perm_main["edit"] == "ask"
    assert perm_wt["task"] == "deny" and perm_main["task"] == "deny"  # no OpenCode subagents around the hub
    # HUB_HOME is readable without asking only where edits still ask (a folder "allow" covers writes too).
    assert perm_wt["external_directory"] == "ask"
    ext = perm_main["external_directory"]
    assert ext["*"] == "ask" and list(ext)[0] == "*" and any(v == "allow" for k, v in ext.items() if k != "*")
    assert perm_wt["bash"]["git commit*"] == "allow" and perm_wt["bash"]["*"] == "ask"
    other = HarnessSpec(name="claude", command=["x"])
    assert persona_spec(wt, other) is other
    unknown = SimpleNamespace(persona="nobody", workdir=str(tmp_path))
    assert persona_spec(unknown, spec) is spec


def test_project_test_allow_reads_project_yml_and_main_venv(tmp_path):
    import subprocess
    from hub.head.daemon import project_test_allow
    repo = tmp_path / "p"
    (repo / ".hub").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / ".hub" / "project.yml").write_text("commands: { test: scripts/test }\n", encoding="utf-8")
    venv = repo / ".venv" / "Scripts"
    venv.mkdir(parents=True)
    (venv / "python.exe").write_text("", encoding="utf-8")
    pats = project_test_allow(repo)
    assert "scripts/test*" in pats and "sh scripts/test*" in pats
    assert f"{(venv / 'python').as_posix()} -m pytest*" in pats
    (repo / ".hub" / "project.yml").write_text("commands: { test: 'make test; rm -rf x' }\n", encoding="utf-8")
    assert not any("make" in p for p in project_test_allow(repo))  # chained test command: not allowed


def test_parse_turn_finds_block_glued_to_prose():
    # Live: text chunks around tool calls are joined without newlines, so the fence lands mid-line.
    turn = ("Running the full suite.```hub\ntype: pr\ntask: t\nstatus: submitted\nfrom: coder\nto: pm\n"
            "branch: hub/coder/x\nsummary: s\ntests: \"pytest => 3 passed\"\n```\n\nCommitted.")
    m = parse_turn(turn)
    assert m is not None and m.type == "pr" and m.to == "pm" and m.body["branch"] == "hub/coder/x"


def test_auto_decider_only_for_auto_groups(tmp_path):
    from hub.db import Db
    from hub.head.daemon import auto_decider
    db = Db(tmp_path / "hub.db")
    wd = tmp_path / "proj"
    a = db.add_instance("coder", "auto-group", node="n", harness="opencode", workdir=str(wd))
    db.update_instance(a.id, session_id="s-auto")
    b = db.add_instance("coder", "careful", node="n", harness="opencode", workdir=str(wd))
    db.update_instance(b.id, session_id="s-careful")
    decide = auto_decider(db, ["auto-group"], tmp_path / "home")
    opts = [{"optionId": "once", "kind": "allow_once"}, {"optionId": "always", "kind": "allow_always"}]

    def req(session: str, command: str, options=opts) -> SimpleNamespace:
        tool = {"kind": "execute", "rawInput": {"command": command, "cwd": str(wd)}}
        return SimpleNamespace(session_id=session, tool=tool, options=options)

    assert asyncio.run(decide(req("s-auto", "git status"))) == ("once", "command inside the project")
    assert asyncio.run(decide(req("s-auto", "git status > x"))) == (None, "redirect")
    assert asyncio.run(decide(req("s-careful", "git status"))) is None  # group not in auto mode
    assert asyncio.run(decide(req("s-unknown", "git status"))) is None
    only_always = [{"optionId": "always", "kind": "allow_always"}]
    assert asyncio.run(decide(req("s-auto", "git status", only_always)))[0] is None  # never "always" by itself


def test_head_config_auto_groups(tmp_path):
    from hub.head.daemon import load_head_config
    p = tmp_path / "head.yml"
    p.write_text("auto: [sandbox, agent-hub]\n", encoding="utf-8")
    assert load_head_config(p).auto == ["sandbox", "agent-hub"]
    p.write_text("hop_cap: 5\n", encoding="utf-8")
    assert load_head_config(p).auto == []
    p.write_text("auto: sandbox\n", encoding="utf-8")
    with pytest.raises(ValueError, match="auto must be a list"):
        load_head_config(p)


# -- task tracker ---------------------------------------------------------------


class NeedsYouBot(FakeBot):
    def __init__(self) -> None:
        super().__init__()
        self.alerts: list[str] = []

    async def _needs_you_for(self, group: str | None) -> Any:
        bot = self

        class Chan:
            async def send(self, text: str) -> None:
                bot.alerts.append(text)

        return Chan()


def _later(seconds: float):
    from datetime import datetime, timedelta, timezone
    return datetime.now(timezone.utc) + timedelta(seconds=seconds)


def test_handoffs_track_who_holds_the_task(db, tmp_path):
    head, inner, bot = _head(db)
    pm = _add_instance(db, tmp_path, "pm", "g1", state="idle")
    msg, _ = _hub_message(pm.id, "coder", task="feat-x", body={"summary": "build feature x"})
    result = asyncio.run(head.deliver(pm.id, msg))
    coder_id = result.split()[1]
    task = db.task("feat-x")
    assert (task.owner, task.persona, task.status, task.group) == (coder_id, "coder", "working", "g1")
    assert task.summary == "build feature x"
    # coder sends its PR to the PM: the PM holds it now, with the branch
    db.update_instance(coder_id, state="idle")
    pr, _ = _hub_message(coder_id, "pm", task="feat-x", refs=["branch:hub/coder/x"])
    asyncio.run(head.deliver(coder_id, pr))
    task = db.task("feat-x")
    assert (task.owner, task.persona, task.branch, task.summary) == (pm.id, "pm", "hub/coder/x", "build feature x")


def test_owner_bound_messages_close_or_park_the_task(db, tmp_path):
    head, inner, bot = _head(db)
    pm = _add_instance(db, tmp_path, "pm", "g1", state="idle")
    question = messages_mod.Message(type="question", task="feat-y", status="input-required", frm="pm", to="you",
                                    refs=[], body={"question": "which db?", "options": ["a", "b"], "default": "a"})
    head._track_owner_bound(pm.id, question)
    assert (db.task("feat-y").status, db.task("feat-y").owner, db.task("feat-y").summary) == ("you", "you", "which db?")
    done = messages_mod.Message(type="done", task="feat-y", status="completed", frm="pm", to="you", refs=[],
                                body={"evidence": "tests pass"})
    head._track_owner_bound(pm.id, done)
    assert db.task("feat-y").status == "done" and db.tasks(open_only=True) == []


def test_watchdog_nudges_then_reports_stuck(db, tmp_path):
    inner = FakeManager(db)
    bot = NeedsYouBot()
    head = Head(db, ProjectManager(inner, {}), Guards(db), stall_after=300)
    head.bot = bot
    coder = _add_instance(db, tmp_path, "coder", "g1", state="idle")
    db.set_task("feat-z", "g1", owner=coder.id, persona="coder")
    assert asyncio.run(head.check_tasks(_later(60))) == []  # not quiet long enough
    assert asyncio.run(head.check_tasks(_later(400))) == [f"nudged {coder.id}"]
    assert inner.calls[-1][0:2] == ("send", coder.id) and "feat-z" in inner.calls[-1][2]
    assert "usually to pm" in inner.calls[-1][2]
    assert asyncio.run(head.check_tasks(_later(200))) == []  # the nudge reset the clock
    assert asyncio.run(head.check_tasks(_later(800))) == ["stuck feat-z"]
    assert db.task("feat-z").status == "stuck"
    assert len(bot.alerts) == 1 and "feat-z" in bot.alerts[0] and "after a nudge" in bot.alerts[0]
    assert asyncio.run(head.check_tasks(_later(2000))) == []  # reported once


def test_watchdog_leaves_busy_agents_and_flags_dead_ones(db, tmp_path):
    inner = FakeManager(db)
    bot = NeedsYouBot()
    head = Head(db, ProjectManager(inner, {}), Guards(db), stall_after=300)
    head.bot = bot
    busy = _add_instance(db, tmp_path, "coder", "g1", state="working")
    db.set_task("busy", "g1", owner=busy.id, persona="coder")
    dead = _add_instance(db, tmp_path, "tester", "g1", state="paused")
    db.set_task("dead", "g1", owner=dead.id, persona="tester")
    db.set_task("mine", "g1", owner="you", persona="you", status="you")
    assert asyncio.run(head.check_tasks(_later(5000))) == ["stuck dead"]
    assert inner.calls == [] and db.task("busy").status == "working" and db.task("mine").status == "you"


def test_halt_marks_task_stuck(db, tmp_path):
    head, inner, bot = _head(db, hop_cap=1)
    sender = _add_instance(db, tmp_path, "coder", "g1")
    head.guards.record_hop("chain-h", "x", "y", None)
    msg, _ = _hub_message(sender.id, "tester", task="chain-h")
    asyncio.run(head.deliver(sender.id, msg))
    assert db.task("chain-h").status == "stuck"


def test_task_board_and_cli(db, tmp_path, capsys, monkeypatch):
    from hub.discord_bot import task_board
    from hub.head.daemon import cmd_tasks
    db.set_task("a", "g1", owner="coder-1", persona="coder", branch="hub/coder/a", summary="do a")
    db.set_task("b", "g1", owner="you", persona="you", status="you")
    board = task_board(db.tasks(open_only=True), now=_later(120))
    assert "🔨 `a` · working · Worker `coder-1` · `hub/coder/a` · 2m ago\n    do a" in board
    assert "🙋 `b` · you · you" in board
    assert task_board([]) == "No open tasks."
    monkeypatch.setattr("hub.head.daemon.Db", lambda: db)
    assert cmd_tasks(SimpleNamespace(group="g1", all=False, close=None)) == 0
    assert "a · working · Worker coder-1" in capsys.readouterr().out
    assert cmd_tasks(SimpleNamespace(group=None, all=False, close="a")) == 0
    assert db.task("a").status == "done"
    assert cmd_tasks(SimpleNamespace(group=None, all=False, close="nope")) == 1


def test_head_config_stall_after(tmp_path):
    from hub.head.daemon import load_head_config
    p = tmp_path / "head.yml"
    p.write_text("stall_after: 120\n", encoding="utf-8")
    assert load_head_config(p).stall_after == 120


def test_pm_and_operator_get_the_live_task_board(db, tmp_path):
    inner = FakeManager(db)
    pm_ = ProjectManager(inner, {})
    pm = _add_instance(db, tmp_path, "pm", "g1", state="idle")
    coder = _add_instance(db, tmp_path, "coder", "g1", state="idle")
    db.set_task("feat-x", "g1", owner=coder.id, persona="coder", summary="build x")
    db.set_task("old", "g1", owner="you", persona="you", status="done")
    db.set_task("elsewhere", "g2", owner="c9", persona="coder")
    asyncio.run(pm_.send(pm.id, "what's the status?"))
    sent = inner.calls[-1][2]
    assert sent.startswith("[Hub task board for g1") and sent.endswith("what's the status?")
    assert f"feat-x · working · Worker {coder.id}" in sent and "Recently finished" in sent and "old" in sent
    assert "elsewhere" not in sent
    asyncio.run(pm_.send(coder.id, "fix it"))
    assert inner.calls[-1] == ("send", coder.id, "fix it")  # other personas get the text as is
    asyncio.run(pm_.summon("operator", "g1", tmp_path / "proj", "hello"))
    assert inner.calls[-1][4].startswith("[Hub task board for g1") and inner.calls[-1][4].endswith("hello")


def test_branch_artifact_includes_the_commit(tmp_path):
    import subprocess
    from hub.head.daemon import branch_artifact
    repo = tmp_path / "r"
    repo.mkdir()
    run = lambda *a: subprocess.run(["git", *a], cwd=repo, check=True, capture_output=True)
    run("init", "-q", "-b", "main")
    run("-c", "user.email=a@b", "-c", "user.name=a", "commit", "-q", "--allow-empty", "-m", "one")
    first = branch_artifact("branch:main", repo)
    run("-c", "user.email=a@b", "-c", "user.name=a", "commit", "-q", "--allow-empty", "-m", "two")
    second = branch_artifact("branch:main", repo)
    assert first.startswith("branch:main@") and second.startswith("branch:main@") and first != second
    assert branch_artifact("branch:nope", repo) == "branch:nope"
    assert branch_artifact("file:x.py", repo) == "file:x.py" and branch_artifact(None, repo) is None

# -- /new-project service + config merging ---------------------------------


class _FakeRunner:
    """Records (argv, cwd) and returns success unless ``fail(argv)`` is true."""

    def __init__(self, fail=None):
        self.calls: list[tuple[list[str], Path]] = []
        self.fail = fail

    def __call__(self, argv: list[str], cwd: Path) -> SimpleNamespace:
        self.calls.append((list(argv), Path(cwd)))
        if self.fail is not None and self.fail(argv):
            return SimpleNamespace(returncode=1, stdout="", stderr="boom")
        return SimpleNamespace(returncode=0, stdout="", stderr="")


def _git_out(cwd: Path, *args: str) -> str:
    result = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def test_add_config_helpers_merge_preserve_and_create(tmp_path):
    discord = tmp_path / "discord.yml"
    head = tmp_path / "head.yml"
    discord.write_text(
        "guild_id: 111\nowner_id: 222\nneeds_you_channel: needs-you\n"
        "groups:\n  shop: shop\ncustom: keep-me\n",
        encoding="utf-8",
    )
    head.write_text(
        "projects:\n  shop: C:/shop\nserve: [shop]\nhop_cap: 3\nharness: claude\ncustom: keep-me\n",
        encoding="utf-8",
    )
    project = tmp_path / "projects" / "new-app"
    add_discord_group(discord, "new-app", "new-app")
    add_head_project(head, "new-app", project)

    d = yaml.safe_load(discord.read_text(encoding="utf-8"))
    assert d["guild_id"] == 111 and d["owner_id"] == 222
    assert d["needs_you_channel"] == "needs-you" and d["custom"] == "keep-me"
    assert d["groups"] == {"shop": "shop", "new-app": "new-app"}
    h = yaml.safe_load(head.read_text(encoding="utf-8"))
    assert h["hop_cap"] == 3 and h["harness"] == "claude" and h["custom"] == "keep-me"
    assert h["projects"] == {"shop": "C:/shop", "new-app": str(project)}
    assert h["serve"] == ["shop", "new-app"]

    # Missing files are created; serve is not invented when absent.
    fresh_home = tmp_path / "fresh-home"
    add_discord_group(fresh_home / "discord.yml", "solo")
    add_head_project(fresh_home / "head.yml", "solo", tmp_path / "solo")
    assert yaml.safe_load((fresh_home / "discord.yml").read_text(encoding="utf-8")) == {
        "groups": {"solo": "solo"}
    }
    assert yaml.safe_load((fresh_home / "head.yml").read_text(encoding="utf-8")) == {
        "projects": {"solo": str(tmp_path / "solo")}
    }

    # Bad existing shapes are refused, never clobbered.
    bad_head = tmp_path / "bad-head.yml"
    bad_head.write_text("serve: not-a-list\n", encoding="utf-8")
    with pytest.raises(ValueError):
        add_head_project(bad_head, "x", tmp_path / "x")
    assert bad_head.read_text(encoding="utf-8") == "serve: not-a-list\n"
    bad_discord = tmp_path / "bad-discord.yml"
    bad_discord.write_text("groups: [a, b]\n", encoding="utf-8")
    with pytest.raises(ValueError):
        add_discord_group(bad_discord, "x")

    # Collisions are refused without changing either file.
    before_discord = discord.read_bytes()
    before_head = head.read_bytes()
    with pytest.raises(ValueError, match="already exists"):
        add_discord_group(discord, "new-app", "new-app")
    with pytest.raises(ValueError, match="already mapped"):
        add_discord_group(discord, "other", "#Shop")
    with pytest.raises(ValueError, match="already exists"):
        add_head_project(head, "new-app", project)
    with pytest.raises(ValueError, match="already mapped"):
        add_head_project(head, "other", project)
    assert discord.read_bytes() == before_discord
    assert head.read_bytes() == before_head


def test_new_project_service_local_remote_flow(db, tmp_path, monkeypatch):
    empty_gitconfig = tmp_path / "empty-gitconfig"
    empty_gitconfig.write_text("", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(empty_gitconfig))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")

    projects_root = tmp_path / "projects"
    channels: list[str] = []
    activated: list[tuple[str, Path, str]] = []

    async def ensure_channel(name: str):
        channels.append(name)
        return SimpleNamespace(name=name), True

    def activate(name: str, project: Path, channel: str) -> None:
        activated.append((name, project, channel))

    service = NewProjectService(
        projects_root=projects_root,
        hub_home_dir=tmp_path,
        ensure_channel=ensure_channel,
        activate=activate,
    )
    result = asyncio.run(service.create_project("local-app"))

    project = projects_root / "local-app"
    remote = projects_root / "local-app-remote.git"
    assert project.is_dir() and remote.is_dir()
    assert _git_out(project, "branch", "--show-current") == "main"
    assert _git_out(project, "rev-list", "--count", "HEAD") == "2"
    assert _git_out(project, "log", "--reverse", "--format=%s") == "Initial commit\nhub: scaffold"
    assert _git_out(project, "diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD~1") == ""
    assert _git_out(project, "status", "--porcelain") == ""
    assert Path(_git_out(project, "remote", "get-url", "origin")) == remote
    assert _git_out(project, "rev-parse", "HEAD") == _git_out(remote, "rev-parse", "main")
    assert _git_out(remote, "symbolic-ref", "HEAD") == "refs/heads/main"
    clone = tmp_path / "clone"
    cloned = subprocess.run(
        ["git", "clone", str(remote), str(clone)], capture_output=True, text=True
    )
    assert cloned.returncode == 0, cloned.stderr
    assert "nonexistent ref" not in cloned.stderr.lower()
    assert _git_out(clone, "branch", "--show-current") == "main"
    assert _git_out(clone, "rev-list", "--count", "HEAD") == "2"
    assert (clone / "AGENTS.md").is_file() and (clone / ".hub" / "state.md").is_file()

    for rel in ("AGENTS.md", "CLAUDE.md", ".hub/project.yml", ".hub/state.md", ".gitignore", ".gitattributes"):
        assert (project / rel).is_file()
        assert rel in result.scaffold
    assert result.name == "local-app" and result.path == str(project)
    assert result.mode == "local" and result.registration_error is None
    assert result.channel == "local-app" and result.channel_created is True
    assert channels == ["local-app"] and activated == [("local-app", project, "local-app")]

    # Registered in HUB_HOME/projects.yml by origin URL.
    registry = yaml.safe_load((tmp_path / "projects.yml").read_text(encoding="utf-8"))
    assert str(project.resolve()) in registry.values()
    discord_cfg = yaml.safe_load((tmp_path / "discord.yml").read_text(encoding="utf-8"))
    assert discord_cfg["groups"] == {"local-app": "local-app"}
    head_cfg = yaml.safe_load((tmp_path / "head.yml").read_text(encoding="utf-8"))
    assert head_cfg["projects"] == {"local-app": str(project)}
    assert "serve" not in head_cfg


def test_new_project_service_github_flow_uses_gh_with_fake_runner(db, tmp_path):
    projects_root = tmp_path / "projects"
    (tmp_path / "discord.yml").write_text(
        "guild_id: 111\nowner_id: 222\ngroups:\n  shop: shop\nkeep: yes\n", encoding="utf-8"
    )
    (tmp_path / "head.yml").write_text(
        "projects:\n  shop: C:/shop\nserve: [shop]\nhop_cap: 4\n", encoding="utf-8"
    )
    runner = _FakeRunner()
    channels: list[str] = []
    activated: list[tuple[str, Path, str]] = []

    async def ensure_channel(name: str):
        channels.append(name)
        return SimpleNamespace(name=name), True

    service = NewProjectService(
        projects_root=projects_root,
        hub_home_dir=tmp_path,
        runner=runner,
        ensure_channel=ensure_channel,
        activate=lambda n, p, c: activated.append((n, p, c)),
    )
    result = asyncio.run(service.create_project("gh-app", github=True))
    project = projects_root / "gh-app"
    assert runner.calls[0] == (["git", "init", "-b", "main"], project)
    committed = [call for call in runner.calls if call[0][:2] == ["git", "commit"]]
    assert len(committed) == 2 and "--allow-empty" in committed[0][0]
    assert "Initial commit" in committed[0][0]
    assert committed[1][0] == ["git", "commit", "-m", "hub: scaffold"]
    gh_call = ["gh", "repo", "create", "gh-app", "--private", "--source", str(project), "--push"]
    assert (gh_call, project) in runner.calls
    assert not (projects_root / "gh-app-remote.git").exists()
    assert result.mode == "github" and result.path == str(project)
    for rel in ("AGENTS.md", "CLAUDE.md", ".hub/project.yml", ".hub/state.md", ".gitignore", ".gitattributes"):
        assert (project / rel).is_file()
    # Fake gh did not add a real origin: scaffold still succeeded, registration noted as skipped.
    assert result.registration_error is not None
    assert result.channel_created is True and channels == ["gh-app"]
    assert activated == [("gh-app", project, "gh-app")]

    d = yaml.safe_load((tmp_path / "discord.yml").read_text(encoding="utf-8"))
    assert d["groups"] == {"shop": "shop", "gh-app": "gh-app"}
    assert d["guild_id"] == 111 and d["keep"] is True
    h = yaml.safe_load((tmp_path / "head.yml").read_text(encoding="utf-8"))
    assert h["projects"] == {"shop": "C:/shop", "gh-app": str(project)}
    assert h["serve"] == ["shop", "gh-app"] and h["hop_cap"] == 4


def test_new_project_service_refuses_existing_bad_and_gh_failure(tmp_path):
    projects_root = tmp_path / "projects"
    projects_root.mkdir()
    (projects_root / "taken").mkdir()
    (projects_root / "remote-taken-remote.git").mkdir()
    runner = _FakeRunner()
    service = NewProjectService(projects_root=projects_root, hub_home_dir=tmp_path, runner=runner)
    with pytest.raises(ValueError, match="already exists"):
        asyncio.run(service.create_project("taken"))
    with pytest.raises(ValueError, match="already exists"):
        asyncio.run(service.create_project("remote-taken"))
    with pytest.raises(ValueError):
        asyncio.run(service.create_project("Bad Name"))
    assert runner.calls == []
    assert not (tmp_path / "discord.yml").exists()
    assert not (tmp_path / "head.yml").exists()

    # Local remote existing does not block github mode; gh failure surfaces clearly.
    failing = _FakeRunner(fail=lambda argv: argv[0] == "gh")
    gh_service = NewProjectService(
        projects_root=projects_root, hub_home_dir=tmp_path, runner=failing
    )
    with pytest.raises(RuntimeError, match="gh repo"):
        asyncio.run(gh_service.create_project("remote-taken", github=True))
    assert not (projects_root / "remote-taken").exists()
    assert not (tmp_path / "discord.yml").exists()
    assert not (tmp_path / "head.yml").exists()


def test_default_runner_strips_discord_token(monkeypatch, tmp_path):
    from hub.head import daemon as daemon_mod

    captured = {}

    def fake_run(argv, **kwargs):
        captured["argv"] = argv
        captured["env"] = kwargs.get("env")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setenv("DISCORD_TOKEN", "super-secret-token")
    monkeypatch.setenv("KEEP_ME", "yes")
    monkeypatch.setattr(daemon_mod.subprocess, "run", fake_run)
    result = daemon_mod._default_runner(["git", "status"], tmp_path)
    assert result.returncode == 0
    assert captured["env"]["KEEP_ME"] == "yes"
    assert captured["env"]["GIT_TERMINAL_PROMPT"] == "0"
    assert "DISCORD_TOKEN" not in captured["env"]
    assert "super-secret-token" not in repr(captured["env"])


def test_new_project_service_gh_failure_cleans_up_and_retry_succeeds(db, tmp_path):
    projects_root = tmp_path / "projects"
    failing = NewProjectService(
        projects_root=projects_root,
        hub_home_dir=tmp_path,
        runner=_FakeRunner(fail=lambda argv: argv[0] == "gh"),
    )
    with pytest.raises(RuntimeError, match="gh repo"):
        asyncio.run(failing.create_project("retry-app", github=True))
    assert not (projects_root / "retry-app").exists()
    assert not (projects_root / "retry-app-remote.git").exists()
    assert not (tmp_path / "discord.yml").exists()
    assert not (tmp_path / "head.yml").exists()
    assert not (tmp_path / "projects.yml").exists()

    retry = NewProjectService(
        projects_root=projects_root, hub_home_dir=tmp_path, runner=_FakeRunner()
    )
    result = asyncio.run(retry.create_project("retry-app", github=True))
    project = projects_root / "retry-app"
    assert result.mode == "github" and (project / "AGENTS.md").is_file()
    assert yaml.safe_load((tmp_path / "discord.yml").read_text(encoding="utf-8"))["groups"] == {
        "retry-app": "retry-app"
    }
    assert yaml.safe_load((tmp_path / "head.yml").read_text(encoding="utf-8"))["projects"] == {
        "retry-app": str(project)
    }


def test_new_project_service_channel_failure_rolls_back_and_retry_succeeds(db, tmp_path):
    projects_root = tmp_path / "projects"
    discord = tmp_path / "discord.yml"
    head = tmp_path / "head.yml"
    original_discord = "guild_id: 111\nowner_id: 222\ngroups:\n  shop: shop\n"
    original_head = "projects:\n  shop: C:/shop\nserve: [shop]\nhop_cap: 3\n"
    discord.write_text(original_discord, encoding="utf-8")
    head.write_text(original_head, encoding="utf-8")

    async def failing_channel(name: str):
        raise RuntimeError("discord down")

    failing = NewProjectService(
        projects_root=projects_root,
        hub_home_dir=tmp_path,
        ensure_channel=failing_channel,
    )
    with pytest.raises(RuntimeError, match="discord down"):
        asyncio.run(failing.create_project("retry-local"))
    project = projects_root / "retry-local"
    remote = projects_root / "retry-local-remote.git"
    assert not project.exists() and not remote.exists()
    assert yaml.safe_load(discord.read_text(encoding="utf-8")) == yaml.safe_load(original_discord)
    assert yaml.safe_load(head.read_text(encoding="utf-8")) == yaml.safe_load(original_head)
    assert not (tmp_path / "projects.yml").exists()

    channels: list[str] = []
    activated: list[tuple[str, Path, str]] = []

    async def ok_channel(name: str):
        channels.append(name)
        return SimpleNamespace(name=name), True

    retry = NewProjectService(
        projects_root=projects_root,
        hub_home_dir=tmp_path,
        ensure_channel=ok_channel,
        activate=lambda n, p, c: activated.append((n, p, c)),
    )
    result = asyncio.run(retry.create_project("retry-local"))
    assert project.is_dir() and remote.is_dir()
    assert result.channel_created is True and channels == ["retry-local"]
    assert activated == [("retry-local", project, "retry-local")]
    d = yaml.safe_load(discord.read_text(encoding="utf-8"))
    h = yaml.safe_load(head.read_text(encoding="utf-8"))
    assert d["groups"] == {"shop": "shop", "retry-local": "retry-local"}
    assert h["projects"] == {"shop": "C:/shop", "retry-local": str(project)}
    assert h["serve"] == ["shop", "retry-local"] and h["hop_cap"] == 3
    assert (tmp_path / "projects.yml").is_file()


def test_new_project_service_rejects_config_collisions_without_side_effects(db, tmp_path):
    projects_root = tmp_path / "projects"
    discord = tmp_path / "discord.yml"
    head = tmp_path / "head.yml"
    head.write_text("projects: {}\n", encoding="utf-8")

    runner = _FakeRunner()
    service = NewProjectService(
        projects_root=projects_root, hub_home_dir=tmp_path, runner=runner
    )

    # Existing group name in discord.yml.
    text = "guild_id: 111\nowner_id: 222\ngroups:\n  new-app: other\n"
    discord.write_text(text, encoding="utf-8")
    with pytest.raises(ValueError, match="`new-app` is already in the hub: talk to it in #new-app"):
        asyncio.run(service.create_project("new-app"))
    assert not (projects_root / "new-app").exists()
    assert discord.read_text(encoding="utf-8") == text

    # Channel already mapped to another group (normalized, with '#').
    text = "guild_id: 111\nowner_id: 222\ngroups:\n  other: '#New-App'\n"
    discord.write_text(text, encoding="utf-8")
    with pytest.raises(ValueError, match="already mapped"):
        asyncio.run(service.create_project("new-app"))
    assert not (projects_root / "new-app").exists()
    assert discord.read_text(encoding="utf-8") == text

    # Existing project name or path in head.yml.
    discord.write_text("guild_id: 111\nowner_id: 222\ngroups: {}\n", encoding="utf-8")
    head_text = "projects:\n  new-app: C:/elsewhere\nserve: [new-app]\n"
    head.write_text(head_text, encoding="utf-8")
    with pytest.raises(ValueError, match="is already in the hub"):
        asyncio.run(service.create_project("new-app"))
    assert not (projects_root / "new-app").exists()
    assert head.read_text(encoding="utf-8") == head_text
    assert runner.calls == []


def test_github_failure_after_gh_create_deletes_remote_and_allows_retry(db, tmp_path):
    class StatefulGhRunner:
        def __init__(self) -> None:
            self.repos: set[str] = set()
            self.calls: list[list[str]] = []

        def __call__(self, argv: list[str], cwd: Path) -> SimpleNamespace:
            self.calls.append(list(argv))
            if argv[:3] == ["gh", "repo", "create"]:
                self.repos.add(argv[3])
            elif argv[:3] == ["gh", "repo", "delete"]:
                self.repos.discard(argv[3])
            return SimpleNamespace(returncode=0, stdout="", stderr="")

    runner = StatefulGhRunner()
    channels: list[str] = []

    async def ensure_channel(name: str):
        channels.append(name)
        return SimpleNamespace(name=name), True

    def failing_activate(name: str, project: Path, channel: str) -> None:
        raise RuntimeError("activate failed")

    projects_root = tmp_path / "projects"
    failing = NewProjectService(
        projects_root=projects_root,
        hub_home_dir=tmp_path,
        runner=runner,
        ensure_channel=ensure_channel,
        activate=failing_activate,
    )
    with pytest.raises(RuntimeError, match="activate failed"):
        asyncio.run(failing.create_project("gh-retry", github=True))
    assert ["gh", "repo", "delete", "gh-retry", "--yes"] in runner.calls
    assert runner.repos == set()
    assert not (projects_root / "gh-retry").exists()
    assert not (tmp_path / "discord.yml").exists()
    assert not (tmp_path / "head.yml").exists()

    retry = NewProjectService(
        projects_root=projects_root,
        hub_home_dir=tmp_path,
        runner=runner,
        ensure_channel=ensure_channel,
    )
    result = asyncio.run(retry.create_project("gh-retry", github=True))
    project = projects_root / "gh-retry"
    assert result.mode == "github" and (project / "AGENTS.md").is_file()
    assert runner.repos == {"gh-retry"}
    assert yaml.safe_load((tmp_path / "discord.yml").read_text(encoding="utf-8"))["groups"] == {
        "gh-retry": "gh-retry"
    }
    assert yaml.safe_load((tmp_path / "head.yml").read_text(encoding="utf-8"))["projects"] == {
        "gh-retry": str(project)
    }


def test_rollback_after_activation_failure_removes_registry_entry_and_keeps_others(
    db, tmp_path, monkeypatch
):
    empty_gitconfig = tmp_path / "empty-gitconfig"
    empty_gitconfig.write_text("", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(empty_gitconfig))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")

    projects_root = tmp_path / "projects"
    projects_yml = tmp_path / "projects.yml"
    other_entry = {"https://example.com/other.git": "C:/other"}
    projects_yml.write_text(yaml.safe_dump(other_entry), encoding="utf-8")

    def failing_activate(name: str, project: Path, channel: str) -> None:
        # register_project ran just before activate: prove it wrote into the isolated
        # HUB_HOME/projects.yml so the rollback assertion below is not vacuous.
        during = yaml.safe_load(projects_yml.read_text(encoding="utf-8"))
        assert len(during) == 2
        assert during["https://example.com/other.git"] == "C:/other"
        assert str(project.resolve()) in during.values()
        raise RuntimeError("activate failed")

    service = NewProjectService(
        projects_root=projects_root,
        hub_home_dir=tmp_path,
        activate=failing_activate,
    )
    with pytest.raises(RuntimeError, match="activate failed"):
        asyncio.run(service.create_project("rollback-reg"))

    assert not (projects_root / "rollback-reg").exists()
    assert not (projects_root / "rollback-reg-remote.git").exists()
    assert not (tmp_path / "discord.yml").exists()
    assert not (tmp_path / "head.yml").exists()
    assert yaml.safe_load(projects_yml.read_text(encoding="utf-8")) == other_entry
    assert not (tmp_path / "projects.yml.lock").exists()


def test_rollback_preserves_other_config_entries_added_concurrently(db, tmp_path):
    projects_root = tmp_path / "projects"
    discord = tmp_path / "discord.yml"
    head = tmp_path / "head.yml"
    other_project = projects_root / "other"

    async def channel_then_other_update(name: str):
        # Another update lands after our config writes and before this call fails.
        add_discord_group(discord, "other", "other-channel")
        add_head_project(head, "other", other_project)
        raise RuntimeError("discord down")

    service = NewProjectService(
        projects_root=projects_root,
        hub_home_dir=tmp_path,
        runner=_FakeRunner(),
        ensure_channel=channel_then_other_update,
    )
    with pytest.raises(RuntimeError, match="discord down"):
        asyncio.run(service.create_project("rolled-back", github=True))
    assert not (projects_root / "rolled-back").exists()
    d = yaml.safe_load(discord.read_text(encoding="utf-8"))
    h = yaml.safe_load(head.read_text(encoding="utf-8"))
    assert d["groups"] == {"other": "other-channel"}
    assert h["projects"] == {"other": str(other_project)}


def test_concurrent_new_project_calls_serialize_and_preserve_both_entries(db, tmp_path):
    import threading
    import time as time_mod
    from concurrent.futures import ThreadPoolExecutor

    projects_root = tmp_path / "projects"
    guard = threading.Lock()
    active = 0
    peak = 0

    class SlowRunner(_FakeRunner):
        def __call__(self, argv: list[str], cwd: Path) -> SimpleNamespace:
            nonlocal active, peak
            with guard:
                active += 1
                peak = max(peak, active)
            try:
                time_mod.sleep(0.05)
                return super().__call__(argv, cwd)
            finally:
                with guard:
                    active -= 1

    runner = SlowRunner()

    async def ensure_channel(name: str):
        return SimpleNamespace(name=name), True

    def make(name: str):
        service = NewProjectService(
            projects_root=projects_root,
            hub_home_dir=tmp_path,
            runner=runner,
            ensure_channel=ensure_channel,
        )
        return asyncio.run(service.create_project(name, github=True))

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(make, ["one", "two"]))
    assert sorted(r.name for r in results) == ["one", "two"]
    assert peak == 1  # serialized by the .new-project.lock file
    d = yaml.safe_load((tmp_path / "discord.yml").read_text(encoding="utf-8"))
    h = yaml.safe_load((tmp_path / "head.yml").read_text(encoding="utf-8"))
    assert d["groups"] == {"one": "one", "two": "two"}
    assert h["projects"] == {
        "one": str(projects_root / "one"),
        "two": str(projects_root / "two"),
    }
    assert (projects_root / "one" / "AGENTS.md").is_file()
    assert (projects_root / "two" / "AGENTS.md").is_file()


def test_wire_new_project_makes_group_served_and_routed_live(db, tmp_path):
    projects_root = tmp_path / "projects"
    config = dbot.BotConfig(
        guild_id=111, owner_id=OWNER_ID, needs_you_channel="needs-you", groups={"shop": "shop"}
    )
    inner = FakeManager(db)
    manager = ProjectManager(inner, {"shop": tmp_path / "shop"})
    head_cfg = HeadConfig(serve=["shop"])
    bot = dbot.HubBot(config, db, manager, serve=head_cfg.serve)
    channels: list[str] = []

    async def fake_ensure(name: str):
        channels.append(name)
        return SimpleNamespace(name=name, id=42), True

    bot.ensure_text_channel = fake_ensure
    service = wire_new_project(
        bot, manager, head_cfg, projects_root=projects_root, hub_home_dir=tmp_path,
        runner=_FakeRunner(),
    )
    result = asyncio.run(service.create_project("fresh"))
    project = projects_root / "fresh"
    assert result.channel_created is True and channels == ["fresh", "fresh-needs-you"]  # its cards channel is made live too

    # Live in memory without a restart: config lookups, serve gating, project mapping, routing.
    assert bot.serve is head_cfg.serve and head_cfg.serve == ["shop", "fresh"]
    assert bot.config.channel_for_group("fresh") == "fresh"
    channel = FakeChannel("fresh", "777")
    assert bot._group_for_channel(channel) == "fresh"
    assert manager.projects["fresh"] == project

    head = Head(db, manager, Guards(db), harness="opencode")
    head.bot = bot
    reply = asyncio.run(head.on_owner_message(channel, "hello there"))
    assert reply and "fresh" in reply and "Chief" in reply
    who, persona, group, workdir, _task, _harness, _model = inner.calls[-1]
    assert (who, persona, group, workdir) == ("summon", "pm", "fresh", project)


# -- config edits keep comments ---------------------------------------------

_HEAD_YML = (
    "# hub head config (see hub/head/daemon.py)\n"
    "projects:\n"
    "  sandbox: C:/Users/me/Projects/hub-sandbox\n"
    "  agent-hub: C:/Users/me/Projects/agent-hub   # the hub itself\n"
    "hop_cap: 5\n"
    "auto: [sandbox, agent-hub]   # auto mode: rules approve safe requests\n"
    "idle_timeout: 900\n"
)
_DISCORD_YML = (
    "guild_id: '1'\n"
    "owner_id: '2'\n"
    "groups:\n"
    "  agent-hub: agent-hub\n"
    "  # sandbox is for experiments\n"
    "  sandbox: sandbox\n"
    "\n"
    "# trailing note\n"
)


def test_add_and_remove_keep_comments_and_layout(tmp_path):
    from hub.head.daemon import (
        _remove_discord_group,
        _remove_head_project,
        add_discord_group,
        add_head_project,
    )

    head, discord = tmp_path / "head.yml", tmp_path / "discord.yml"
    head.write_text(_HEAD_YML, encoding="utf-8")
    discord.write_text(_DISCORD_YML, encoding="utf-8")
    project = r"C:\Users\me\Projects\new-app"

    add_head_project(head, "new-app", project)
    add_discord_group(discord, "new-app")

    head_text = head.read_text(encoding="utf-8")
    assert head_text == _HEAD_YML.replace(
        "# the hub itself\n", "# the hub itself\n  new-app: " + project + "\n"
    )
    assert yaml.safe_load(head_text)["projects"]["new-app"] == project
    discord_text = discord.read_text(encoding="utf-8")
    assert discord_text == _DISCORD_YML.replace(
        "  sandbox: sandbox\n", "  sandbox: sandbox\n  new-app: new-app\n"
    )

    _remove_head_project(head, "new-app", project, existed_before=True, remove_from_serve=True)
    _remove_discord_group(discord, "new-app", "new-app", existed_before=True)
    assert head.read_text(encoding="utf-8") == _HEAD_YML
    assert discord.read_text(encoding="utf-8") == _DISCORD_YML


def test_block_serve_list_gets_new_group_in_place(tmp_path):
    from hub.head.daemon import add_head_project

    head = tmp_path / "head.yml"
    original = "projects:\n  a: /p/a\nserve:   # this PC\n- a\nhop_cap: 5\n"
    head.write_text(original, encoding="utf-8")
    add_head_project(head, "b", "/p/b")
    assert head.read_text(encoding="utf-8") == (
        "projects:\n  a: /p/a\n  b: /p/b\nserve:   # this PC\n- a\n- b\nhop_cap: 5\n"
    )


def test_unusual_layout_falls_back_to_full_rewrite(tmp_path):
    from hub.head.daemon import add_discord_group

    discord = tmp_path / "discord.yml"
    discord.write_text("# note\ngroups: {a: a}\n", encoding="utf-8")
    add_discord_group(discord, "b")
    assert yaml.safe_load(discord.read_text(encoding="utf-8"))["groups"] == {"a": "a", "b": "b"}


def test_missing_section_is_appended(tmp_path):
    from hub.head.daemon import add_discord_group

    discord = tmp_path / "discord.yml"
    discord.write_text("# keep me\nguild_id: '1'\n", encoding="utf-8")
    add_discord_group(discord, "b")
    assert discord.read_text(encoding="utf-8") == "# keep me\nguild_id: '1'\ngroups:\n  b: b\n"


def test_only_one_head_holds_the_lock(tmp_path):
    import subprocess, sys
    from hub.head.daemon import HeadAlreadyRunning, acquire_head_lock
    holder = acquire_head_lock(tmp_path)
    code = ("import sys; from pathlib import Path; from hub.head.daemon import acquire_head_lock, HeadAlreadyRunning\n"
            "try:\n    acquire_head_lock(Path(sys.argv[1]))\nexcept HeadAlreadyRunning as e:\n    print('refused', e)")
    out = subprocess.run([sys.executable, "-c", code, str(tmp_path)], capture_output=True, text=True).stdout
    assert out.startswith("refused") and str(__import__("os").getpid()) in out
    holder.close()  # released: the next head may start
    out = subprocess.run([sys.executable, "-c", code, str(tmp_path)], capture_output=True, text=True).stdout
    assert out == ""


# -- /add-project ------------------------------------------------------------------


def _isolated_git(monkeypatch, tmp_path):
    cfg = tmp_path / "empty-gitconfig"
    cfg.write_text("[user]\n  name = t\n  email = t@t\n", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(cfg))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


def _repo_with_work(path: Path) -> None:
    path.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=path, check=True)
    (path / "app.py").write_text("print(1)\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.py"], cwd=path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "app"], cwd=path, check=True)


def _add_service(tmp_path, *, channel_ok=True, runner=None, log=None):
    log = log if log is not None else []

    async def ensure_channel(name: str):
        log.append(("channel", name))
        return (SimpleNamespace(name=name, delete=lambda: log.append(("deleted", name))), True) if channel_ok \
            else (None, False)

    async def after(name: str):
        log.append(("after", name))

    return NewProjectService(projects_root=tmp_path / "projects", hub_home_dir=tmp_path, runner=runner,
                             ensure_channel=ensure_channel, after_create=after,
                             activate=lambda n, p, c: log.append(("activate", n, p))), log


def test_classify_source_and_repo_slug(tmp_path):
    from hub.head.daemon import classify_source, repo_slug
    assert classify_source("https://github.com/me/My_App.git") == ("clone", "https://github.com/me/My_App.git")
    assert classify_source("me/app") == ("clone", "me/app")
    assert classify_source(str(tmp_path)) == ("folder", str(tmp_path))
    for bad in ("", "relative/dir/x", "https://x/--upload-pack=evil"):
        with pytest.raises(ValueError):
            classify_source(bad)
    assert repo_slug("https://github.com/me/My_App.git") == "my-app"
    assert repo_slug("C:\\Users\\me\\Shop Site") == "shop-site"


def test_add_project_existing_folder_commits_only_hub_files(db, tmp_path, monkeypatch):
    _isolated_git(monkeypatch, tmp_path)
    repo = tmp_path / "work" / "shop"
    _repo_with_work(repo)
    (repo / "app.py").write_text("print(2)\n", encoding="utf-8")  # the owner's unstaged change
    (repo / "notes.txt").write_text("wip\n", encoding="utf-8")
    subprocess.run(["git", "add", "notes.txt"], cwd=repo, check=True)  # and a staged one
    service, log = _add_service(tmp_path)
    result = asyncio.run(service.add_project(str(repo)))
    assert (result.name, result.mode, result.path) == ("shop", "folder", str(repo))
    assert _git_out(repo, "log", "-1", "--format=%s") == "hub: add hub layout"
    committed = _git_out(repo, "show", "--name-only", "--format=", "HEAD").splitlines()
    assert "AGENTS.md" in committed and ".hub/state.md" in committed
    assert "notes.txt" not in committed and "app.py" not in committed
    status = _git_out(repo, "status", "--porcelain")
    assert "A  notes.txt" in status and "M app.py" in status  # the owner's work is untouched
    assert ("channel", "shop") in log and ("activate", "shop", repo) in log and ("after", "shop") in log
    assert yaml.safe_load((tmp_path / "head.yml").read_text(encoding="utf-8"))["projects"] == {"shop": str(repo)}


def test_add_project_refuses_without_side_effects(db, tmp_path, monkeypatch):
    _isolated_git(monkeypatch, tmp_path)
    plain = tmp_path / "plain"
    plain.mkdir()
    service, log = _add_service(tmp_path)
    with pytest.raises(ValueError, match="not a git repo"):
        asyncio.run(service.add_project(str(plain)))
    with pytest.raises(ValueError, match="no such folder"):
        asyncio.run(service.add_project(str(tmp_path / "missing")))
    assert log == [] and not (tmp_path / "head.yml").exists() and not (plain / ".hub").exists()


def test_add_project_channel_failure_undoes_everything(db, tmp_path, monkeypatch):
    _isolated_git(monkeypatch, tmp_path)
    repo = tmp_path / "work" / "shop"
    _repo_with_work(repo)
    head_before = _git_out(repo, "rev-parse", "HEAD")
    service, log = _add_service(tmp_path, channel_ok=False)
    with pytest.raises(RuntimeError, match="channel"):
        asyncio.run(service.add_project(str(repo)))
    assert _git_out(repo, "rev-parse", "HEAD") == head_before and not (repo / ".hub").exists()
    assert _git_out(repo, "status", "--porcelain") == ""
    assert not (tmp_path / "head.yml").exists() and not (tmp_path / "discord.yml").exists()  # created, so removed


def test_add_project_clones_a_repo(db, tmp_path, monkeypatch):
    _isolated_git(monkeypatch, tmp_path)
    src = tmp_path / "src" / "tool"
    _repo_with_work(src)
    service, log = _add_service(tmp_path)
    result = asyncio.run(service.add_project(src.as_uri(), "my-tool"))
    clone = tmp_path / "projects" / "my-tool"
    assert (result.name, result.mode, result.path) == ("my-tool", "cloned", str(clone))
    assert (clone / "app.py").is_file() and (clone / ".hub" / "state.md").is_file()
    assert _git_out(clone, "log", "-1", "--format=%s") == "hub: add hub layout"
    with pytest.raises(ValueError, match="already exists"):
        asyncio.run(service.add_project(src.as_uri(), "my-tool"))


def test_add_project_clone_failure_removes_the_folder(db, tmp_path):
    runner = _FakeRunner(fail=lambda argv: argv[:2] == ["gh", "repo"])
    service, log = _add_service(tmp_path, runner=runner)
    (tmp_path / "projects").mkdir()
    with pytest.raises(RuntimeError, match="gh repo"):
        asyncio.run(service.add_project("me/app"))
    assert runner.calls[0][0][:3] == ["gh", "repo", "clone"]
    assert not (tmp_path / "projects" / "app").exists() and not (tmp_path / "head.yml").exists()


def test_head_config_persona_models(tmp_path):
    from hub.head.daemon import load_head_config
    p = tmp_path / "head.yml"
    p.write_text("personas:\n  PM: {model: opencode-go/kimi-k3.1-pro, effort: medium, junk: x}\n",
                 encoding="utf-8")
    assert load_head_config(p).personas == {"pm": {"model": "opencode-go/kimi-k3.1-pro", "effort": "medium"}}
    p.write_text("personas: {pm: opus}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="personas must map"):
        load_head_config(p)


def test_instance_options_applied_on_summon_and_resume(db, tmp_path, monkeypatch):
    from hub.head import instances as inst_mod

    configured: list[tuple[str, dict]] = []

    class FakeAdapter:
        def __init__(self, spec, workdir, policy):
            self.events_q = asyncio.Queue()

        async def events(self):
            while True:
                item = await self.events_q.get()
                if item is None:
                    return
                yield item

        async def summon(self, model=None):
            return "sess-1"

        async def resume(self, session_id):
            return None

        async def configure(self, options):
            configured.append(("configure", dict(options)))

        async def close(self):
            self.events_q.put_nowait(None)

    monkeypatch.setattr(inst_mod, "AcpAdapter", FakeAdapter)
    monkeypatch.setenv("HUB_HOME", str(tmp_path))
    mgr = inst_mod.InstanceManager(db, harnesses={"opencode": SimpleNamespace(name="opencode")}, policy=None,
                                   on_event=lambda *a: asyncio.sleep(0),
                                   options_for=lambda inst: {"model": "opus", "effort": "medium"} if inst.persona == "pm" else {})

    async def scenario():
        rt = inst_mod._Runtime()
        pm = db.add_instance("pm", "g", node="n", harness="opencode", workdir=str(tmp_path))
        pm = db.update_instance(pm.id, session_id="s-pm")
        live = await mgr._ensure_live(pm.id, rt, pm)  # resume path
        coder = db.add_instance("coder", "g", node="n", harness="opencode", workdir=str(tmp_path))
        coder = db.update_instance(coder.id, session_id="s-c")
        live2 = await mgr._ensure_live(coder.id, inst_mod._Runtime(), coder)
        for lv in (live, live2):
            await lv.adapter.close()

    asyncio.run(scenario())
    assert configured == [("configure", {"model": "opus", "effort": "medium"})]  # pm only; coder unchanged


def test_adapter_configure_falls_back_when_model_unavailable():
    from hub.acp.adapter import AcpAdapter, AdapterError
    calls = []

    class Conn:
        async def set_config_option(self, config_id, session_id, value):
            calls.append((config_id, value))
            if value == "opus":
                raise RuntimeError("no credits")
            return None

    ad = AcpAdapter.__new__(AcpAdapter)
    ad._conn, ad.session_id = Conn(), "s"
    ad.harness = SimpleNamespace(name="opencode", model_option="model")

    async def request(coro, label):
        return await coro

    ad._request = request
    asyncio.run(ad.configure({"model": "opus", "fallback": "kimi", "effort": "medium"}))
    assert calls == [("model", "opus"), ("model", "kimi"), ("effort", "medium")]
    calls.clear()
    with pytest.raises(AdapterError, match="could not use model"):
        asyncio.run(ad.configure({"model": "opus"}))


def test_persona_harness_and_fallback(db, tmp_path):
    class Inner(FakeManager):
        def __init__(self, db, fail_claude):
            super().__init__(db)
            self.fail_claude = fail_claude

        async def summon(self, persona, group, workdir, task, *, harness="opencode", model=None):
            if harness == "claude" and self.fail_claude:
                self.calls.append(("failed", harness, model))
                raise RuntimeError("not signed in")
            return await super().summon(persona, group, workdir, task, harness=harness, model=model)

    cfg = {"pm": {"harness": "claude", "model": "opus", "effort": "medium", "fallback": "opencode-go/kimi-k3.1-pro"}}
    ok = ProjectManager(Inner(db, False), {})
    ok.personas = cfg
    inst = asyncio.run(ok.summon("pm", "g1", tmp_path / "p", "hi"))
    assert (inst.harness, inst.model) == ("claude", "opus")
    broken = ProjectManager(Inner(db, True), {})
    broken.personas = cfg
    inst = asyncio.run(broken.summon("pm", "g1", tmp_path / "p", "hi"))
    assert (inst.harness, inst.model) == ("opencode", "opencode-go/kimi-k3.1-pro")
    assert broken.inner.calls[0] == ("failed", "claude", "opus")
    coder = asyncio.run(ok.summon("coder", "g1", tmp_path / "p", "hi"))  # personas without config: unchanged
    assert (coder.harness, coder.model) == ("opencode", None)
    explicit = asyncio.run(ok.summon("pm", "g1", tmp_path / "p", "hi", model="opencode-go/x"))  # explicit wins
    assert (explicit.harness, explicit.model) == ("opencode", "opencode-go/x")


def test_claude_harness_blocks_its_own_subagents():
    from hub.acp.adapter import load_harnesses
    meta = load_harnesses()["claude"].session_meta
    assert set(meta["claudeCode"]["options"]["disallowedTools"]) >= {"Agent", "Task"}
    assert load_harnesses()["opencode"].session_meta == {}


def test_friendly_persona_names():
    from hub import personas as P
    from hub.head.daemon import mentions
    assert P.canonical("@Worker") == "coder" and P.canonical("coder") == "coder" and P.canonical("Architect") == "tech-lead"
    assert P.display("pm") == "Chief" and P.display("reviewer") == "Judge" and P.display("nobody") == "nobody"
    assert mentions("@worker and @Judge please") == ["coder", "reviewer"]
    assert set(P.DISPLAY_NAMES) == {p.stem for p in P.PERSONAS_DIR.glob("*.md")}


def test_only_claude_and_opencode_go_are_allowed(tmp_path):
    from hub.head.daemon import check_route, load_head_config
    check_route("claude", "opus")
    check_route("opencode", "opencode-go/deepseek-v4.1-flash")
    check_route("opencode", None)
    for harness, model in [("opencode", "openrouter/anthropic/claude-opus-5.5"), ("opencode", "nvidia/x"),
                           ("gemini", None)]:
        with pytest.raises(ValueError, match="not allowed"):
            check_route(harness, model)
    p = tmp_path / "head.yml"
    p.write_text("personas:\n  pm: {harness: claude, model: opus, fallback: openrouter/moonshotai/kimi-k3}\n",
                 encoding="utf-8")
    with pytest.raises(ValueError, match="personas.pm: model 'openrouter/moonshotai/kimi-k3' is not allowed"):
        load_head_config(p)


def test_opencode_agents_always_get_a_named_model(tmp_path):
    from hub.head.daemon import HeadConfig, load_head_config
    assert HeadConfig().default_model == "opencode-go/deepseek-v4.1-flash"
    p = tmp_path / "head.yml"
    p.write_text("default_model: openrouter/x\n", encoding="utf-8")
    with pytest.raises(ValueError, match="not allowed"):
        load_head_config(p)


def test_persona_options_name_a_model():
    from hub.head.daemon import HeadConfig, persona_options
    cfg = HeadConfig(personas={"pm": {"harness": "claude", "model": "opus", "effort": "medium",
                                      "fallback": "opencode-go/kimi-k3.1-pro"}})
    inst = lambda persona, harness, model=None: SimpleNamespace(persona=persona, harness=harness, model=model)
    assert persona_options(cfg, inst("operator", "opencode")) == {"model": "opencode-go/deepseek-v4.1-flash"}
    assert persona_options(cfg, inst("operator", "opencode", "opencode-go/x")) == {}
    assert persona_options(cfg, inst("pm", "claude", "opus")) == {"effort": "medium", "mode": "default"}
    assert persona_options(cfg, inst("pm", "opencode", "opencode-go/kimi-k3.1-pro")) == {"effort": "medium"}
