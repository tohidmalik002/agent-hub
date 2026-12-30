"""Tests for hub/discord_bot.py: pure parts, config/CLI and handlers with fake objects.

No network and no Discord login: the discord.Client is constructed (intents + command
tree) but never started, and all Discord objects used by handlers are fakes.
"""
from __future__ import annotations

import argparse
import asyncio
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import discord
import pytest

from hub import discord_bot as dbot
from hub import messages as messages_mod
from hub.db import Db, Instance

OWNER = 222
GUILD = 111


# ------------------------------------------------------------------- helpers


async def _wait_until(predicate: Any, timeout: float = 1.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.002)


class FakeUser:
    def __init__(self, user_id: int, bot: bool = False) -> None:
        self.id = user_id
        self.bot = bot


class FakeResponse:
    def __init__(self) -> None:
        self.sent: list[tuple[Any, dict[str, Any]]] = []
        self.deferred: dict[str, Any] | None = None
        self.edits: list[dict[str, Any]] = []

    async def send_message(self, content: Any = None, **kwargs: Any) -> None:
        self.sent.append((content, kwargs))

    async def defer(self, *, ephemeral: bool = False, thinking: bool = False) -> None:
        self.deferred = {"ephemeral": ephemeral, "thinking": thinking}

    async def edit_message(self, **kwargs: Any) -> None:
        self.edits.append(kwargs)


class FakeFollowup:
    def __init__(self) -> None:
        self.sent: list[tuple[Any, dict[str, Any]]] = []

    async def send(self, content: Any = None, **kwargs: Any) -> None:
        self.sent.append((content, kwargs))


class FakeInteraction:
    def __init__(self, user_id: int, guild_id: int | None = GUILD, channel: Any = None) -> None:
        self.user = FakeUser(user_id)
        self.guild_id = guild_id
        self.channel = channel
        self.response = FakeResponse()
        self.followup = FakeFollowup()

    def replies(self) -> list[str]:
        return [str(content) for content, _ in self.response.sent + self.followup.sent]


class FakeMessage:
    def __init__(
        self, message_id: int = 1, *, webhook_id: int | None = None, channel: Any = None
    ) -> None:
        self.id = message_id
        self.webhook_id = webhook_id
        self.channel = channel
        self.edits: list[dict[str, Any]] = []

    async def edit(self, **kwargs: Any) -> None:
        self.edits.append(kwargs)


class FakeWebhook:
    def __init__(self, name: str = "Agent Hub") -> None:
        self.name = name
        self.token = "fake-webhook-token"
        self.sends: list[dict[str, Any]] = []
        self.edits: list[tuple[int, Any, Any]] = []

    async def send(self, **kwargs: Any) -> FakeMessage:
        self.sends.append(kwargs)
        return FakeMessage(700 + len(self.sends), webhook_id=1)

    async def edit_message(self, message_id: int, **kwargs: Any) -> None:
        self.edits.append((message_id, kwargs.get("content"), kwargs.get("thread")))


class FakeThread:
    def __init__(
        self, thread_id: int, name: str, *, parent: Any = None, mention: str | None = None
    ) -> None:
        self.id = thread_id
        self.name = name
        self.parent = parent
        self.mention = mention or f"<#{thread_id}>"
        self.messages: dict[int, FakeMessage] = {}

    async def fetch_message(self, message_id: int) -> FakeMessage:
        return self.messages[message_id]


class FakeChannel:
    def __init__(self, channel_id: int, name: str, *, parent: Any = None) -> None:
        self.id = channel_id
        self.name = name
        self.parent = parent
        self.created_threads: list[dict[str, Any]] = []
        self.sent: list[tuple[Any, dict[str, Any]]] = []
        self.returned_messages: list[FakeMessage] = []
        self._webhooks: list[FakeWebhook] = []

    async def create_thread(
        self, *, name: str, type: Any = None, auto_archive_duration: Any = None, **kwargs: Any
    ) -> FakeThread:
        thread = FakeThread(9000 + len(self.created_threads), name, parent=self)
        self.created_threads.append(
            {
                "name": name,
                "type": type,
                "auto_archive_duration": auto_archive_duration,
                "thread": thread,
            }
        )
        return thread

    async def send(self, content: Any = None, **kwargs: Any) -> FakeMessage:
        message = FakeMessage(5000 + len(self.sent), channel=self)
        self.sent.append((content, kwargs))
        self.returned_messages.append(message)
        return message

    async def webhooks(self) -> list[FakeWebhook]:
        return list(self._webhooks)

    async def create_webhook(self, *, name: str = "Agent Hub") -> FakeWebhook:
        webhook = FakeWebhook(name)
        self._webhooks.append(webhook)
        return webhook


class FakeInbound:
    def __init__(
        self,
        author_id: int,
        content: str,
        channel: Any,
        *,
        guild_id: int | None = GUILD,
        bot: bool = False,
    ) -> None:
        self.author = FakeUser(author_id, bot=bot)
        self.content = content
        self.channel = channel
        self.guild = SimpleNamespace(id=guild_id) if guild_id is not None else None


class FakeManager:
    """InstanceManagerProtocol fake that records calls and registers instances in Db."""

    def __init__(self, db: Db) -> None:
        self.db = db
        self.summons: list[tuple[Any, ...]] = []
        self.sends: list[tuple[str, str]] = []
        self.stops: list[str] = []
        self.resumes: list[str] = []
        self.summon_error: Exception | None = None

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
        self.summons.append((persona, group, workdir, task, harness, model))
        if self.summon_error is not None:
            raise self.summon_error
        return self.db.add_instance(
            persona,
            group,
            node="test-node",
            harness=harness,
            workdir=str(workdir),
            model=model,
        )

    async def send(self, instance_id: str, text: str) -> None:
        self.sends.append((instance_id, text))

    async def stop(self, instance_id: str) -> None:
        self.stops.append(instance_id)

    async def resume(self, instance_id: str) -> None:
        self.resumes.append(instance_id)


@pytest.fixture
def hub_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HUB_HOME", str(tmp_path))
    return tmp_path


@pytest.fixture
def db(hub_env: Path):
    database = Db(hub_env / "hub.db")
    yield database
    database.close()


def _config(**kwargs: Any) -> dbot.BotConfig:
    values: dict[str, Any] = {
        "guild_id": GUILD,
        "owner_id": OWNER,
        "needs_you_channel": "needs-you",
        "groups": {"shop": "shop", "client/shop": "client-shop"},
    }
    values.update(kwargs)
    return dbot.BotConfig(**values)


def _bot(db: Db, **kwargs: Any) -> tuple[dbot.BotConfig, FakeManager, dbot.HubBot]:
    config = _config()
    manager = FakeManager(db)
    bot = dbot.HubBot(config, db, manager, **kwargs)
    return config, manager, bot


# --------------------------------------------------------------- pure helpers


def test_split_message_short_and_blank():
    assert dbot.split_message("hello") == ["hello"]
    assert dbot.split_message("") == []
    assert dbot.split_message("   \n\t ") == []
    assert dbot.split_message("x" * 2000) == ["x" * 2000]
    with pytest.raises(ValueError):
        dbot.split_message("hi", 0)


def test_split_message_prefers_paragraph_line_word_and_hard_cut():
    text = "para one " + "a" * 20 + "\n\npara two"
    chunks = dbot.split_message(text, 30)
    assert all(len(chunk) <= 30 for chunk in chunks)
    assert "".join("".join(chunks).split()) == "".join(text.split())
    assert chunks[0] == "para one " + "a" * 20

    lines = "line one\nline two\nline three"
    chunks = dbot.split_message(lines, 16)
    assert all(len(chunk) <= 16 for chunk in chunks)
    assert chunks[0] == "line one"
    assert "line two" in " ".join(chunks[1:])

    words = "alpha beta gamma delta"
    chunks = dbot.split_message(words, 12)
    assert all(len(chunk) <= 12 for chunk in chunks)
    assert " ".join(chunks) == words

    hard = "z" * 25
    assert dbot.split_message(hard, 10) == ["z" * 10, "z" * 10, "z" * 5]


def test_thread_name():
    inst = SimpleNamespace(persona="coder", id="coder-abc123")
    assert dbot.thread_name(inst) == "Worker · coder-abc123"
    assert dbot.thread_name("plain-id") == "plain-id"
    long_name = dbot.thread_name("x" * 200)
    assert len(long_name) == 100 and long_name.endswith("…")
    assert "\n" not in dbot.thread_name("a\nb\tc")
    assert dbot.thread_name("   ") == "instance"


def test_status_table():
    assert dbot.status_table([]) == "No instances."
    rows = [
        SimpleNamespace(
            id="coder-1", persona="coder", group="shop", state="working",
            node="desktop", harness="opencode", model="deepseek-v4",
        ),
        SimpleNamespace(
            id="pm-2", persona="pm", group="shop", state="idle",
            node="desktop", harness="claude", model=None,
        ),
    ]
    table = dbot.status_table(rows)
    lines = table.splitlines()
    assert lines[0].split() == ["id", "persona", "group", "state", "node", "harness", "model"]
    assert set(lines[1]) <= {"-", " "}
    assert "coder-1" in lines[2] and "working" in lines[2] and "deepseek-v4" in lines[2]
    assert "pm-2" in lines[3] and "—" in lines[3]
    assert len(lines) == 4


def test_option_choice_helpers():
    options = [
        {"optionId": "a2", "name": "Always allow", "kind": "allow_always"},
        {"optionId": "r2", "name": "Always reject", "kind": "reject_always"},
        {"optionId": "a1", "name": "Allow once", "kind": "allow_once"},
        {"optionId": "r1", "name": "Reject", "kind": "reject_once"},
    ]
    assert dbot.approve_option_id(options) == "a1"
    assert dbot.reject_option_id(options) == "r1"
    assert dbot.approve_option_id([{"optionId": "a2", "kind": "allow_always"}]) == "a2"
    assert dbot.reject_option_id([{"optionId": "r2", "kind": "reject_always"}]) == "r2"
    assert dbot.reject_option_id([{"optionId": "a1", "kind": "allow_once"}]) is None
    assert dbot.approve_option_id([{"optionId": "x", "name": "Allow all"}]) == "x"
    assert dbot.approve_option_id([]) is None
    assert dbot.always_option_id(options) == "a2" and dbot.always_option_id(options[2:]) is None
    assert dbot.option_status(options, "a1") == "Approved (once)"
    assert dbot.option_status(options, "a2").startswith("Always allowed")
    assert dbot.option_status(options, "r1") == "Rejected" == dbot.option_status(options, None)
    assert dbot.option_status([{"optionId": "reject", "kind": "reject_once"}], "reject") == "Rejected"
    assert dbot.reject_option_id([{"optionId": "d", "name": "Deny"}]) == "d"


def test_tool_preview_sanitizes_and_truncates():
    tool = {
        "toolCall": {
            "title": "Edit file\nnow",
            "kind": "edit",
            "content": [{"type": "text", "text": "SECRET SOURCE CODE"}],
            "rawInput": {"new_string": "SECRET CODE"},
        },
        "input": {"command": "SECRET COMMAND"},
    }
    preview = dbot.tool_preview(tool, limit=100)
    assert "edit" in preview and "Edit file now" in preview.replace("  ", " ")
    assert "\n" not in preview
    assert "SECRET" not in preview
    assert len(preview) <= 100
    assert dbot.tool_preview({}) == "tool"
    assert len(dbot.tool_preview({"name": "x" * 500}, limit=50)) == 50


def test_approval_card_has_short_id_preview_and_options():
    approval = dbot.Approval(
        id="AB12CD",
        session_id="sess-1",
        tool={"toolCall": {"title": "Run tests", "kind": "execute", "content": "SECRET CODE"}},
        options=[
            {"optionId": "a1", "name": "Allow once", "kind": "allow_once"},
            {"optionId": "r1", "name": "Reject", "kind": "reject_once"},
        ],
    )
    embed = dbot.approval_card(approval)
    assert "AB12CD" in embed["title"]
    names = [field["name"] for field in embed["fields"]]
    assert names == ["request", "session", "tool", "options"]
    text = str(embed)
    assert "SECRET" not in text
    assert "Allow once" in text and "Reject" in text
    assert "Run tests" in text


# ------------------------------------------------------------------- Batcher


def test_batcher_coalesces_and_flushes():
    async def scenario():
        edits: list[tuple[str, str]] = []

        async def edit(key: str, text: str) -> None:
            edits.append((key, text))

        batcher = dbot.Batcher(edit, flush_interval=0.03)
        batcher.push("m1", "a")
        batcher.push("m1", "ab")
        batcher.push("m1", "abc")
        batcher.push("m2", "x")
        await _wait_until(lambda: len(edits) >= 2)
        assert sorted(edits) == [("m1", "abc"), ("m2", "x")]

        edits.clear()
        batcher.push("m1", "final")
        await batcher.flush()
        assert edits == [("m1", "final")]
        await batcher.close()
        with pytest.raises(RuntimeError):
            batcher.push("m1", "late")

    asyncio.run(scenario())


def test_batcher_close_flushes_pending_and_survives_errors():
    async def scenario():
        edits: list[tuple[str, str]] = []

        async def edit(key: str, text: str) -> None:
            edits.append((key, text))
            if key == "bad":
                raise RuntimeError("edit failed")

        batcher = dbot.Batcher(edit, flush_interval=10.0)
        batcher.push("bad", "boom")
        batcher.push("good", "ok")
        await batcher.close()
        assert sorted(edits) == [("bad", "boom"), ("good", "ok")]

        with pytest.raises(ValueError):
            dbot.Batcher(edit, flush_interval=0)

    asyncio.run(scenario())


# ------------------------------------------------------------- config and CLI


def test_load_config_defaults_and_normalization(hub_env: Path):
    (hub_env / "discord.yml").write_text(
        "guild_id: 111\n"
        "owner_id: '222'\n"
        "groups:\n"
        "  shop: '#Shop'\n"
        "  client/shop: client-shop\n",
        encoding="utf-8",
    )
    config = dbot.load_config()
    assert config.guild_id == 111
    assert config.owner_id == 222
    assert config.needs_you_channel == "needs-you"
    assert config.groups == {"shop": "shop", "client/shop": "client-shop"}
    assert config.channel_for_group("shop") == "shop"
    assert config.channel_for_group("SHOP") == "shop"
    assert config.group_for_channel("#Shop") == "shop"
    assert config.group_for_channel("client-shop") == "client/shop"
    assert config.channel_for_group("missing") is None
    assert config.group_for_channel("missing") is None


@pytest.mark.parametrize(
    "content, fragment",
    [
        ("", "mapping"),
        ("guild_id: 1\n", "owner_id"),
        ("guild_id: 1\nowner_id: 2\ngroups: [a, b]\n", "groups"),
        ("guild_id: 1\nowner_id: 2\ngroups:\n  shop: '#a b'\n", "channel name"),
        ("guild_id: 1\nowner_id: 2\ngroups:\n  a: x\n  b: x\n", "mapped to both"),
        ("guild_id: -1\nowner_id: 2\n", "guild_id"),
        ("guild_id: 1\nowner_id: 2\nneeds_you_channel: ''\n", "needs_you_channel"),
        ("guild_id: 1\nowner_id: 2\ntoken: super-secret-token\n", "DISCORD_TOKEN"),
    ],
)
def test_load_config_rejects_bad_files(hub_env: Path, content: str, fragment: str):
    (hub_env / "discord.yml").write_text(content, encoding="utf-8")
    with pytest.raises(dbot.ConfigError) as exc:
        dbot.load_config()
    assert fragment in str(exc.value)
    assert "super-secret-token" not in str(exc.value)


def test_load_config_missing_and_invalid_yaml(hub_env: Path):
    with pytest.raises(dbot.ConfigError):
        dbot.load_config()
    (hub_env / "discord.yml").write_text("guild_id: [unclosed", encoding="utf-8")
    with pytest.raises(dbot.ConfigError):
        dbot.load_config()


def test_load_token_only_from_env(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("DISCORD_TOKEN", raising=False)
    with pytest.raises(dbot.ConfigError) as exc:
        dbot.load_token()
    assert "DISCORD_TOKEN" in str(exc.value)
    monkeypatch.setenv("DISCORD_TOKEN", "  tok-123  ")
    assert dbot.load_token() == "tok-123"
    monkeypatch.setenv("DISCORD_TOKEN", "   ")
    with pytest.raises(dbot.ConfigError):
        dbot.load_token()


def test_build_intents():
    intents = dbot.build_intents()
    assert intents.guilds is True
    assert intents.guild_messages is True
    assert intents.message_content is True
    assert intents.reactions is True
    assert intents.members is False
    assert intents.dm_messages is False
    assert intents.presences is False


def test_cli_check_and_missing_token(
    hub_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    monkeypatch.setenv("DISCORD_TOKEN", "do-not-print-this-token")
    (hub_env / "discord.yml").write_text(
        "guild_id: 111\nowner_id: 222\ngroups:\n  shop: shop\n", encoding="utf-8"
    )
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)
    dbot.register(sub)
    args = parser.parse_args(["discord", "--check"])
    assert args.fn is dbot.cmd_discord
    assert args.check is True
    assert dbot.cmd_discord(args) == 0
    captured = capsys.readouterr()
    assert "config ok" in captured.out
    assert "111" in captured.out and "shop" in captured.out
    assert "do-not-print-this-token" not in captured.out + captured.err

    monkeypatch.delenv("DISCORD_TOKEN", raising=False)
    run_args = parser.parse_args(["discord"])
    assert dbot.cmd_discord(run_args) == 1
    captured = capsys.readouterr()
    assert "DISCORD_TOKEN" in captured.err


def test_cli_check_bad_config(hub_env: Path, capsys: pytest.CaptureFixture[str]):
    (hub_env / "discord.yml").write_text("guild_id: 1\n", encoding="utf-8")
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)
    dbot.register(sub)
    args = parser.parse_args(["discord", "--check"])
    assert dbot.cmd_discord(args) == 1
    assert "error:" in capsys.readouterr().err


# ------------------------------------------------------------ ApprovalPolicy


def test_approval_policy_owner_first_answer_and_notifier():
    async def scenario():
        policy = dbot.ApprovalPolicy(owner_id=42, timeout=2.0)
        events: list[tuple[Any, ...]] = []

        async def on_request(approval: dbot.Approval) -> None:
            events.append(("request", approval.id))

        async def on_resolved(approval: dbot.Approval, option: str | None, timed_out: bool) -> None:
            events.append(("resolved", approval.id, option, timed_out))

        policy.set_notifier(on_request, on_resolved)
        options = [
            {"optionId": "a1", "name": "Allow once", "kind": "allow_once"},
            {"optionId": "r1", "name": "Reject", "kind": "reject_once"},
        ]
        task = asyncio.create_task(policy.decide("sess-1", {"name": "bash"}, options))
        await _wait_until(lambda: bool(policy.pending()))
        approval = policy.pending()[0]
        assert approval.session_id == "sess-1"
        assert approval.tool == {"name": "bash"}
        assert approval.options == options
        assert len(approval.id) == 6 and policy.get(approval.id) is approval
        assert events == [("request", approval.id)]

        assert await policy.resolve(approval.id, "a1", user_id=999) is False
        assert policy.get(approval.id) is not None
        assert await policy.resolve(approval.id, "a1", user_id=42) is True
        assert await policy.resolve(approval.id, "r1", user_id=42) is False  # first wins
        assert await task == "a1"
        assert policy.pending() == [] and policy.get(approval.id) is None
        assert events[-1] == ("resolved", approval.id, "a1", False)
        assert await policy.resolve(approval.id, "a1", user_id=42) is False

        # Reject button resolving to None (no reject option).
        task2 = asyncio.create_task(policy.decide("sess-2", {}, []))
        await _wait_until(lambda: bool(policy.pending()))
        approval2 = policy.pending()[0]
        assert await policy.resolve(approval2.id, None, user_id=42) is True
        assert await task2 is None

    asyncio.run(scenario())


def test_approval_policy_timeout_and_failed_card_reject():
    async def scenario():
        events: list[tuple[Any, ...]] = []
        policy = dbot.ApprovalPolicy(owner_id=42, timeout=0.02)

        async def on_resolved(approval: dbot.Approval, option: str | None, timed_out: bool) -> None:
            events.append((option, timed_out))

        policy.set_notifier(None, on_resolved)
        assert await policy.decide("sess", {}, []) is None
        assert policy.pending() == []
        assert events == [(None, True)]

        async def broken(approval: dbot.Approval) -> None:
            raise RuntimeError("no channel")

        policy2 = dbot.ApprovalPolicy(owner_id=42, timeout=5.0)
        policy2.set_notifier(broken)
        result = await asyncio.wait_for(policy2.decide("sess", {}, []), 0.5)
        assert result is None
        assert policy2.pending() == []

        with pytest.raises(ValueError):
            dbot.ApprovalPolicy(owner_id=1, timeout=0)

    asyncio.run(scenario())


# --------------------------------------------------------- slash command handlers


def test_commands_registered_with_guild_and_params(db: Db, hub_env: Path):
    _, _, bot = _bot(db)
    commands = {cmd.name: cmd for cmd in bot.tree.get_commands(guild=bot._guild)}
    assert set(commands) == {
        "status", "summon", "ask", "stop", "pause", "resume", "brief", "tasks", "new-project", "add-project",
    }
    assert list(commands["tasks"]._params) == ["everything"]
    assert list(commands["add-project"]._params) == ["source", "name"]
    assert list(commands["summon"]._params) == ["persona", "task", "harness", "model"]
    assert commands["summon"]._params["persona"].required is True
    assert commands["summon"]._params["task"].required is False
    assert list(commands["ask"]._params) == ["text"]
    assert list(commands["stop"]._params) == ["instance"]
    assert list(commands["resume"]._params) == ["instance"]
    assert list(commands["pause"]._params) == []
    assert list(commands["brief"]._params) == ["group"]
    assert commands["brief"]._params["group"].required is False
    assert list(commands["new-project"]._params) == ["name", "github"]
    assert commands["new-project"]._params["name"].required is True
    assert commands["new-project"]._params["github"].required is False


def test_non_owner_and_wrong_guild_are_refused(db: Db, hub_env: Path):
    async def scenario():
        _, manager, bot = _bot(db)
        channel = FakeChannel(1001, "shop")
        for interaction in (
            FakeInteraction(999, GUILD, channel),
            FakeInteraction(OWNER, 999, channel),
        ):
            await bot.cmd_status(interaction)
            assert interaction.replies() == ["Not allowed."]
            assert interaction.response.deferred is None
            await bot.cmd_summon(interaction, "coder")
            await bot.cmd_pause(interaction)
        assert manager.summons == [] and manager.stops == []

    asyncio.run(scenario())


def test_status_and_summon_commands(db: Db, hub_env: Path):
    async def scenario():
        _, manager, bot = _bot(db)
        db.add_instance("pm", "shop", node="n", harness="claude", workdir="w")
        channel = FakeChannel(1001, "shop")

        status = FakeInteraction(OWNER, GUILD, channel)
        await bot.cmd_status(status)
        assert status.response.deferred == {"ephemeral": True, "thinking": False}
        assert "pm-" in status.followup.sent[0][0]

        interaction = FakeInteraction(OWNER, GUILD, channel)
        await bot.cmd_summon(interaction, "@Coder", "fix the bug", "claude", "opus")
        assert len(manager.summons) == 1
        persona, group, workdir, task, harness, model = manager.summons[0]
        assert (persona, group, task, harness, model) == (
            "coder", "shop", "fix the bug", "claude", "opus",
        )
        assert workdir == hub_env / "groups" / "shop"
        assert len(channel.created_threads) == 1
        created = channel.created_threads[0]
        inst = db.instances()[1]
        assert created["name"] == dbot.thread_name(inst)
        assert created["type"] == discord.ChannelType.public_thread
        assert created["auto_archive_duration"] == 1440
        assert db.instance(inst.id).thread_id == str(created["thread"].id)
        reply = interaction.replies()[0]
        assert "Summoned" in reply and inst.id in reply and created["thread"].mention in reply

        # The PM talks in the main channel: no thread of its own.
        pm_summon = FakeInteraction(OWNER, GUILD, channel)
        await bot.cmd_summon(pm_summon, "pm", "plan it")
        assert len(channel.created_threads) == 1 and db.instances()[-1].thread_id is None
        manager.summons.pop()

        # Defaults: harness opencode, model none.
        second = FakeInteraction(OWNER, GUILD, FakeChannel(1002, "client-shop"))
        await bot.cmd_summon(second, "researcher", task=None)
        assert manager.summons[1][:4] == (
            "researcher", "client/shop", hub_env / "groups" / "client" / "shop", "",
        )
        assert manager.summons[1][4:] == ("opencode", None)

        # Unmapped channel.
        unmapped = FakeInteraction(OWNER, GUILD, FakeChannel(1003, "general"))
        await bot.cmd_summon(unmapped, "coder")
        assert "not mapped" in unmapped.replies()[0]
        assert len(manager.summons) == 2

    asyncio.run(scenario())


def test_ask_stop_pause_resume_commands(db: Db, hub_env: Path):
    async def scenario():
        _, manager, bot = _bot(db)
        channel = FakeChannel(1001, "shop")
        pm = db.add_instance("pm", "shop", node="n", harness="opencode", workdir="w")
        coder = db.add_instance("coder", "shop", node="n", harness="opencode", workdir="w")
        done = db.add_instance("coder", "shop", node="n", harness="opencode", workdir="w")
        db.update_instance(coder.id, state="working")
        db.update_instance(pm.id, state="idle")
        db.update_instance(done.id, state="done")

        # /ask in group channel goes to the live PM.
        ask_group = FakeInteraction(OWNER, GUILD, channel)
        await bot.cmd_ask(ask_group, "what is next?")
        assert manager.sends == [(pm.id, "what is next?")]
        assert pm.id in ask_group.replies()[0]

        # /ask in an instance thread goes to the thread owner.
        db.update_instance(coder.id, thread_id="9001")
        thread = FakeThread(9001, "coder thread")
        ask_thread = FakeInteraction(OWNER, GUILD, thread)
        await bot.cmd_ask(ask_thread, "status please")
        assert manager.sends[-1] == (coder.id, "status please")

        # /ask in unmapped channel without instance.
        ask_none = FakeInteraction(OWNER, GUILD, FakeChannel(1003, "general"))
        await bot.cmd_ask(ask_none, "anyone?")
        assert "error:" in ask_none.replies()[0]
        assert len(manager.sends) == 2

        # /stop known and unknown.
        stop = FakeInteraction(OWNER, GUILD, channel)
        await bot.cmd_stop(stop, coder.id)
        assert manager.stops == [coder.id] and "Stopped" in stop.replies()[0]
        stop_bad = FakeInteraction(OWNER, GUILD, channel)
        await bot.cmd_stop(stop_bad, "nope-1")
        assert "unknown instance" in stop_bad.replies()[0]
        assert manager.stops == [coder.id]

        # /pause stops live states only.
        pause = FakeInteraction(OWNER, GUILD, channel)
        await bot.cmd_pause(pause)
        assert set(manager.stops[1:]) == {pm.id, coder.id}
        assert done.id not in manager.stops
        assert "Paused 2 instance(s)" in pause.replies()[0]

        # /resume known and unknown.
        resume = FakeInteraction(OWNER, GUILD, channel)
        await bot.cmd_resume(resume, coder.id)
        assert manager.resumes == [coder.id] and "Resumed" in resume.replies()[0]
        resume_bad = FakeInteraction(OWNER, GUILD, channel)
        await bot.cmd_resume(resume_bad, "nope-1")
        assert "unknown instance" in resume_bad.replies()[0]
        assert manager.resumes == [coder.id]

    asyncio.run(scenario())


def test_pause_with_no_active_instances(db: Db, hub_env: Path):
    async def scenario():
        _, manager, bot = _bot(db)
        interaction = FakeInteraction(OWNER, GUILD, FakeChannel(1001, "shop"))
        await bot.cmd_pause(interaction)
        assert manager.stops == []
        assert "No active instances" in interaction.replies()[0]

    asyncio.run(scenario())


def test_brief_command(db: Db, hub_env: Path):
    async def scenario():
        _, _, bot = _bot(db)
        group_dir = hub_env / "groups" / "shop"
        group_dir.mkdir(parents=True)
        (group_dir / "brief.md").write_text("Ship the shop.\n", encoding="utf-8")
        (group_dir / "state.md").write_text("- now: coding\n", encoding="utf-8")

        explicit = FakeInteraction(OWNER, GUILD, FakeChannel(1003, "general"))
        await bot.cmd_brief(explicit, "shop")
        text = explicit.replies()[0]
        assert "Ship the shop." in text and "now: coding" in text

        mapped = FakeInteraction(OWNER, GUILD, FakeChannel(1001, "shop"))
        await bot.cmd_brief(mapped)
        assert "Ship the shop." in mapped.replies()[0]

        unmapped = FakeInteraction(OWNER, GUILD, FakeChannel(1003, "general"))
        await bot.cmd_brief(unmapped)
        assert "pass a group" in unmapped.replies()[0]

        missing = FakeInteraction(OWNER, GUILD, FakeChannel(1003, "general"))
        await bot.cmd_brief(missing, "empty")
        assert "No brief found" in missing.replies()[0]

        bad = FakeInteraction(OWNER, GUILD, FakeChannel(1003, "general"))
        await bot.cmd_brief(bad, "../escape")
        assert "error:" in bad.replies()[0]

    asyncio.run(scenario())


def test_manager_errors_become_ephemeral_replies(db: Db, hub_env: Path):
    async def scenario():
        _, manager, bot = _bot(db)
        manager.summon_error = RuntimeError("boom")
        interaction = FakeInteraction(OWNER, GUILD, FakeChannel(1001, "shop"))
        await bot.cmd_summon(interaction, "coder")
        assert "boom" in interaction.replies()[0]
        assert len(manager.summons) == 1
        assert db.instances() == [] and interaction.channel.created_threads == []

    asyncio.run(scenario())


# ------------------------------------------------------------ /new-project


class FakeProjectService:
    def __init__(self, result: Any = None, error: Exception | None = None) -> None:
        self.calls: list[tuple[str, bool]] = []
        self.error = error
        self.result = result or dbot.NewProjectResult(
            name="my-app",
            path="C:/tmp/my-app",
            mode="github",
            scaffold=["AGENTS.md", ".hub/project.yml"],
            config_files=["C:/home/discord.yml", "C:/home/head.yml"],
            channel="my-app",
            channel_created=True,
        )

    async def create_project(self, name: str, *, github: bool = False) -> dbot.NewProjectResult:
        self.calls.append((name, github))
        if self.error is not None:
            raise self.error
        return self.result


@pytest.mark.parametrize(
    "name",
    ["", "  ", "My-App", "my app", "my_app", "my.app", ".", "..", "../escape", "a/b", "a\\b", "a--b", "-a", "a-"],
)
def test_validate_project_name_rejects_non_slugs(name: str):
    with pytest.raises(ValueError):
        dbot.validate_project_name(name)


@pytest.mark.parametrize("name", ["a", "my-app", "app2", "a-b-c"])
def test_validate_project_name_accepts_slugs(name: str):
    assert dbot.validate_project_name(name) == name


def test_new_project_non_owner_and_wrong_guild_refused(db: Db, hub_env: Path):
    async def scenario():
        service = FakeProjectService()
        _, _, bot = _bot(db, project_service=service)
        channel = FakeChannel(1001, "shop")
        for interaction in (
            FakeInteraction(999, GUILD, channel),
            FakeInteraction(OWNER, 999, channel),
        ):
            await bot.cmd_new_project(interaction, "my-app", True)
            assert interaction.replies() == ["Not allowed."]
            assert interaction.response.deferred is None
        assert service.calls == []
        assert not (hub_env / "discord.yml").exists()
        assert not (hub_env / "head.yml").exists()

    asyncio.run(scenario())


def test_new_project_invalid_name_refused_before_service(db: Db, hub_env: Path):
    async def scenario():
        service = FakeProjectService()
        _, _, bot = _bot(db, project_service=service)
        for bad in ("", "Bad Name", "../escape", "a/b", ".."):
            interaction = FakeInteraction(OWNER, GUILD, FakeChannel(1001, "shop"))
            await bot.cmd_new_project(interaction, bad)
            reply = interaction.replies()[0]
            assert reply.startswith("error:")
            assert "project name" in reply or "invalid" in reply
            assert interaction.response.deferred == {"ephemeral": True, "thinking": False}
        assert service.calls == []

    asyncio.run(scenario())


def test_new_project_success_and_error_replies(db: Db, hub_env: Path):
    async def scenario():
        service = FakeProjectService()
        _, _, bot = _bot(db, project_service=service)
        interaction = FakeInteraction(OWNER, GUILD, FakeChannel(1001, "shop"))
        await bot.cmd_new_project(interaction, "my-app", True)
        assert service.calls == [("my-app", True)]
        defer = interaction.response.deferred
        assert defer == {"ephemeral": True, "thinking": False}
        reply = interaction.replies()[0]
        assert "C:/tmp/my-app" in reply
        assert "github" in reply
        assert "AGENTS.md" in reply
        assert "discord.yml" in reply and "head.yml" in reply
        assert "#my-app" in reply and "created" in reply

        # Default github=False reaches the service.
        second = dbot.NewProjectResult(
            name="plain", path="C:/tmp/plain", mode="local",
            config_files=["discord.yml", "head.yml"], channel="plain", channel_created=False,
        )
        service.result = second
        call2 = FakeInteraction(OWNER, GUILD, FakeChannel(1001, "shop"))
        await bot.cmd_new_project(call2, "plain")
        assert service.calls[-1] == ("plain", False)
        assert "local" in call2.replies()[0] and "linked" in call2.replies()[0]

        service.error = RuntimeError("disk full")
        failed = FakeInteraction(OWNER, GUILD, FakeChannel(1001, "shop"))
        await bot.cmd_new_project(failed, "plain")
        assert failed.replies() == ["error: disk full"]

        # No service wired: clear error, still ephemeral.
        _, _, bare = _bot(db)
        unwired = FakeInteraction(OWNER, GUILD, FakeChannel(1001, "shop"))
        await bare.cmd_new_project(unwired, "plain")
        assert unwired.replies()[0].startswith("error:")

    asyncio.run(scenario())


def test_new_project_live_group_lookup_and_serve_gating(db: Db, hub_env: Path):
    async def scenario():
        serve = ["shop"]
        config = _config()
        manager = FakeManager(db)
        bot = dbot.HubBot(config, db, manager, serve=serve)
        channel = FakeChannel(2001, "fresh-app")

        assert bot._group_for_channel(channel) is None
        bot.add_group("fresh-app", "fresh-app")
        assert bot.config.channel_for_group("fresh-app") == "fresh-app"
        assert bot._group_for_channel(channel) is None  # not served yet by this PC
        serve.append("fresh-app")
        assert bot._group_for_channel(channel) == "fresh-app"
        parent = SimpleNamespace(name="fresh-app")
        thread = FakeThread(9100, "coder thread", parent=parent)
        assert bot._group_for_channel(thread) == "fresh-app"

        interaction = FakeInteraction(OWNER, GUILD, channel)
        await bot.cmd_summon(interaction, "coder", "build it")
        assert manager.summons[0][1] == "fresh-app"
        assert manager.summons[0][2] == hub_env / "groups" / "fresh-app"

    asyncio.run(scenario())


def test_ensure_text_channel_creates_or_links(db: Db, hub_env: Path):
    class FakeGuild:
        def __init__(self) -> None:
            self.text_channels = [FakeChannel(3000, "existing")]
            self.created: list[str] = []

        async def create_text_channel(self, name: str, *, reason: str | None = None) -> FakeChannel:
            self.created.append(name)
            channel = FakeChannel(3000 + len(self.created), name)
            self.text_channels.append(channel)
            return channel

    async def scenario():
        _, _, bot = _bot(db)
        guild = FakeGuild()
        bot._client = SimpleNamespace(get_guild=lambda gid: guild)
        existing, made_existing = await bot.ensure_text_channel("existing")
        assert existing.name == "existing" and made_existing is False
        created, made_new = await bot.ensure_text_channel("fresh-app")
        assert created.name == "fresh-app" and made_new is True
        assert guild.created == ["fresh-app"]
        again, made_again = await bot.ensure_text_channel("fresh-app")
        assert again is created and made_again is False

    asyncio.run(scenario())


# ------------------------------------------------------------- gateway events


def test_on_message_routes_only_owner_messages(db: Db, hub_env: Path):
    async def scenario():
        _, manager, bot = _bot(db)
        channel = FakeChannel(1001, "shop")
        coder = db.add_instance("coder", "shop", node="n", harness="opencode", workdir="w")
        db.update_instance(coder.id, thread_id="9001")
        pm = db.add_instance("pm", "shop", node="n", harness="opencode", workdir="w")
        thread = FakeThread(9001, "coder thread")

        await bot.on_message(FakeInbound(OWNER, "work on it", thread))
        assert manager.sends == [(coder.id, "work on it")]

        await bot.on_message(FakeInbound(999, "intruder", thread))
        await bot.on_message(FakeInbound(OWNER, "bot text", thread, bot=True))
        await bot.on_message(FakeInbound(OWNER, "/status", thread))
        await bot.on_message(FakeInbound(OWNER, "wrong guild", thread, guild_id=999))
        await bot.on_message(FakeInbound(OWNER, "   ", thread))
        assert manager.sends == [(coder.id, "work on it")]

        # Group channel: plain message goes to the live PM.
        await bot.on_message(FakeInbound(OWNER, "plan the work", channel))
        assert manager.sends[-1] == (pm.id, "plan the work")
        # The PM has no thread (it answers right here), so no pointer is posted.
        assert not channel.sent

        # A paused PM is not live; only one live instance (the coder) is left in the group.
        db.update_instance(pm.id, state="paused")
        await bot.on_message(FakeInbound(OWNER, "more", thread))
        assert not channel.sent  # a message typed in a thread gets no pointer either
        await bot.on_message(FakeInbound(OWNER, "anyone home?", channel))
        assert manager.sends[-1] == (coder.id, "anyone home?")

        # No live instance in the group and unmapped channel: nothing is routed.
        db.update_instance(coder.id, state="paused")
        await bot.on_message(FakeInbound(OWNER, "silence", channel))
        await bot.on_message(FakeInbound(OWNER, "unmapped", FakeChannel(1003, "general")))
        # The coder answers in its thread, so the channel is told where.
        assert channel.sent and channel.sent[-1][0] == "→ sent to Worker · answering in <#9001>"
        assert len(manager.sends) == 4  # work on it, plan the work, more, anyone home?

    asyncio.run(scenario())


def test_reaction_stop_on_instance_message(db: Db, hub_env: Path):
    async def scenario():
        _, manager, bot = _bot(db)
        inst = db.add_instance("coder", "shop", node="n", harness="opencode", workdir="w")
        db.update_instance(inst.id, thread_id="9001")
        thread = FakeThread(9001, "coder thread")
        thread.messages[77] = FakeMessage(77, webhook_id=555)

        async def get_channel(channel_id: int) -> Any:
            return thread if channel_id == 9001 else None

        bot._channel_by_id = get_channel  # type: ignore[method-assign]

        def payload(**overrides: Any) -> SimpleNamespace:
            values: dict[str, Any] = {
                "user_id": OWNER,
                "emoji": SimpleNamespace(name="🛑"),
                "guild_id": GUILD,
                "channel_id": 9001,
                "message_id": 77,
            }
            values.update(overrides)
            return SimpleNamespace(**values)

        # Non-owner, wrong emoji, wrong guild, non-webhook message: no stop.
        await bot.on_raw_reaction_add(payload(user_id=999))
        await bot.on_raw_reaction_add(payload(emoji="👍"))
        await bot.on_raw_reaction_add(payload(guild_id=999))
        thread.messages[78] = FakeMessage(78, webhook_id=None)
        await bot.on_raw_reaction_add(payload(message_id=78))
        await bot.on_raw_reaction_add(payload(channel_id=1234))
        assert manager.stops == []

        await bot.on_raw_reaction_add(payload(emoji="🛑"))
        assert manager.stops == [inst.id]

    asyncio.run(scenario())


# ------------------------------------------------- cards, answers, approvals and streaming


def test_question_card_buttons_answer_for_owner(db: Db, hub_env: Path):
    async def scenario():
        _, manager, bot = _bot(db)
        inst = db.add_instance("coder", "shop", node="n", harness="opencode", workdir="w")
        need = FakeChannel(2001, "needs-you")

        async def find(name: str | None) -> Any:
            return need if name == "needs-you" else None

        bot._find_text_channel = find  # type: ignore[method-assign]
        msg = messages_mod.Message(
            type="question",
            task="Pick a lane",
            status="input-required",
            frm=inst.id,
            to="you",
            refs=[],
            body={"question": "Which lane?", "options": ["Left", "Right"], "default": "Left"},
        )
        await bot.post_card(msg, inst.id)
        assert len(need.sent) == 1
        content, kwargs = need.sent[0]
        assert f"<@{OWNER}>" in content
        embed = kwargs["embed"].to_dict()
        assert embed["title"] == "question · Pick a lane"
        view = kwargs["view"]
        assert [button.label for button in view.children] == ["Left", "Right"]

        # Non-owner click is refused and delivers nothing.
        denied = FakeInteraction(999, GUILD, need)
        await view.children[0].callback(denied)
        assert denied.response.sent[0][0] == "Not allowed."
        assert manager.sends == []

        # Owner clicks Right: answer goes to the instance and the card is disabled.
        click = FakeInteraction(OWNER, GUILD, need)
        await view.children[1].callback(click)
        assert manager.sends == [(inst.id, "Answer to 'Pick a lane': Right")]
        assert len(click.response.edits) == 1
        edit = click.response.edits[0]
        edited_embed = edit["embed"].to_dict()
        answer_fields = [f for f in edited_embed["fields"] if f["name"] == "answer"]
        assert answer_fields and "Right" in answer_fields[0]["value"]
        assert all(button.disabled for button in edit["view"].children)

    asyncio.run(scenario())


def test_quiet_and_group_cards(db: Db, hub_env: Path):
    async def scenario():
        _, manager, bot = _bot(db)
        inst = db.add_instance("coder", "shop", node="n", harness="opencode", workdir="w")
        shop = FakeChannel(1001, "shop")

        async def find(name: str | None) -> Any:
            return shop if name == "shop" else None

        bot._find_text_channel = find  # type: ignore[method-assign]
        quiet = messages_mod.Message(
            type="info", task="ping", status="working", frm=inst.id, to=inst.id,
            refs=[], body={},
        )
        await bot.post_card(quiet, inst.id)
        assert shop.sent == []
        events = db.events(kind="card.quiet")
        assert len(events) == 1 and events[0].data["task"] == "ping"

        failed = messages_mod.Message(
            type="failed", task="build", status="failed", frm=inst.id, to="pm",
            refs=[], body={"error": "tests red", "tried": ["pytest"]},
        )
        await bot.post_card(failed, inst.id)
        assert len(shop._webhooks) == 1
        webhook = shop._webhooks[0]
        assert len(webhook.sends) == 1
        sent = webhook.sends[0]
        assert sent["username"] == "coder"
        assert sent["embed"].to_dict()["title"] == "failed · build"

        # Posting again reuses the existing channel webhook.
        await bot.post_card(failed, inst.id)
        assert len(shop._webhooks) == 1 and len(webhook.sends) == 2

    asyncio.run(scenario())


def test_approval_buttons_drive_decide(db: Db, hub_env: Path):
    async def scenario():
        _, _, bot = _bot(db, approval_timeout=2.0)
        need = FakeChannel(2001, "needs-you")

        async def find(name: str | None) -> Any:
            return need if name == "needs-you" else None

        bot._find_text_channel = find  # type: ignore[method-assign]
        options = [
            {"optionId": "a1", "name": "Allow once", "kind": "allow_once"},
            {"optionId": "aa", "name": "Always allow", "kind": "allow_always"},
            {"optionId": "r1", "name": "Reject", "kind": "reject_once"},
        ]
        tool = {"toolCall": {"title": "Edit file", "kind": "edit", "content": "SECRET CODE"}}
        task = asyncio.create_task(bot.approvals.decide("sess-1", tool, options))
        await _wait_until(lambda: bool(need.sent))
        content, kwargs = need.sent[0]
        assert "approval needed" in content.lower()
        assert "SECRET" not in str(kwargs["embed"].to_dict())
        view = kwargs["view"]
        assert [button.label for button in view.children] == ["Approve", "Always allow", "Reject"]
        card_message = need.returned_messages[0]

        denied = FakeInteraction(999, GUILD, need)
        await view.children[0].callback(denied)
        assert "Only the owner" in denied.response.sent[0][0]
        assert not task.done()

        approve = FakeInteraction(OWNER, GUILD, need)
        await view.children[0].callback(approve)
        assert approve.response.deferred is not None
        assert await asyncio.wait_for(task, 1.0) == "a1"
        assert len(card_message.edits) == 1
        edited = card_message.edits[0]
        result_fields = [f for f in edited["embed"].to_dict()["fields"] if f["name"] == "result"]
        assert result_fields and result_fields[0]["value"] == "Approved (once)"
        assert all(button.disabled for button in edited["view"].children)

        # Reject button resolves to the reject option id.
        task2 = asyncio.create_task(bot.approvals.decide("sess-2", {"name": "bash"}, options))
        await _wait_until(lambda: len(need.sent) == 2)
        reject_view = need.sent[1][1]["view"]
        reject_click = FakeInteraction(OWNER, GUILD, need)
        await reject_view.children[2].callback(reject_click)
        assert await asyncio.wait_for(task2, 1.0) == "r1"
        reject_fields = [f for f in need.returned_messages[1].edits[0]["embed"].to_dict()["fields"]
                         if f["name"] == "result"]
        assert reject_fields[0]["value"] == "Rejected"

        # Always allow resolves to the allow_always option id.
        task3 = asyncio.create_task(bot.approvals.decide("sess-3", {"name": "bash"}, options))
        await _wait_until(lambda: len(need.sent) == 3)
        await need.sent[2][1]["view"].children[1].callback(FakeInteraction(OWNER, GUILD, need))
        assert await asyncio.wait_for(task3, 1.0) == "aa"

    asyncio.run(scenario())


def test_approval_timeout_updates_card_to_rejected(db: Db, hub_env: Path):
    async def scenario():
        _, _, bot = _bot(db, approval_timeout=0.05)
        need = FakeChannel(2001, "needs-you")

        async def find(name: str | None) -> Any:
            return need if name == "needs-you" else None

        bot._find_text_channel = find  # type: ignore[method-assign]
        options = [
            {"optionId": "a1", "name": "Allow once", "kind": "allow_once"},
            {"optionId": "r1", "name": "Reject", "kind": "reject_once"},
        ]
        result = await bot.approvals.decide("sess-1", {"name": "bash"}, options)
        assert result is None
        assert bot.approvals.pending() == []
        card_message = need.returned_messages[0]
        assert len(card_message.edits) == 1
        edit = card_message.edits[0]
        result_fields = [f for f in edit["embed"].to_dict()["fields"] if f["name"] == "result"]
        assert result_fields and "Timed out" in result_fields[0]["value"]

    asyncio.run(scenario())


def test_streaming_edits_are_batched_and_tool_output_is_not_posted(db: Db, hub_env: Path):
    async def scenario():
        _, _, bot = _bot(db, flush_interval=0.03)
        inst = db.add_instance("coder", "shop", node="n", harness="opencode", workdir="w")
        webhook = FakeWebhook()
        posts: list[tuple[str, str, FakeMessage]] = []

        async def fake_post(instance: Instance, content: str) -> Any:
            message = FakeMessage(100 + len(posts))
            posts.append((instance.id, content, message))
            return webhook, message, None

        bot._post_instance = fake_post  # type: ignore[method-assign]

        await bot.on_agent_event(inst.id, SimpleNamespace(kind="message", text="Hel"))
        await bot.on_agent_event(inst.id, SimpleNamespace(kind="message", text="lo"))
        await bot.on_agent_event(inst.id, SimpleNamespace(kind="tool_call", text="SECRET TOOL OUTPUT"))
        await bot.on_agent_event(inst.id, SimpleNamespace(kind="thought", text="hidden plan"))
        await _wait_until(lambda: bool(webhook.edits))
        assert [(p[0], p[1]) for p in posts] == [(inst.id, "Hel")]
        assert webhook.edits == [(100, "Hello", None)]

        # A late delta before done is flushed immediately on done.
        await bot.on_agent_event(inst.id, SimpleNamespace(kind="message", text="!"))
        await bot.on_agent_event(inst.id, SimpleNamespace(kind="done"))
        assert webhook.edits[-1] == (100, "Hello!", None)
        assert inst.id not in bot._stream_buf and inst.id not in bot._stream_messages

        # Error summaries are posted as one line.
        await bot.on_agent_event(inst.id, SimpleNamespace(kind="error", text="boom\nSECRET"))
        assert posts[-1][1].startswith("⚠️ error: boom")
        assert "\n" not in posts[-1][1]
        await bot._batcher.close()

    asyncio.run(scenario())


def test_streaming_message_over_2000_chars_rolls_to_new_message(db: Db, hub_env: Path):
    async def scenario():
        _, _, bot = _bot(db, flush_interval=10.0)
        inst = db.add_instance("coder", "shop", node="n", harness="opencode", workdir="w")
        webhook = FakeWebhook()
        posts: list[str] = []

        async def fake_post(instance: Instance, content: str) -> Any:
            message = FakeMessage(200 + len(posts))
            posts.append(content)
            return webhook, message, None

        bot._post_instance = fake_post  # type: ignore[method-assign]

        await bot.on_agent_event(inst.id, SimpleNamespace(kind="message", text="a" * 2000))
        await bot.on_agent_event(inst.id, SimpleNamespace(kind="message", text="b" * 5))
        assert [len(p) for p in posts] == [2000, 5]
        await bot.on_agent_event(inst.id, SimpleNamespace(kind="done"))
        await bot._batcher.close()

    asyncio.run(scenario())


def test_on_agent_event_renders_hub_message_card_instead_of_streaming(db: Db, hub_env: Path):
    async def scenario():
        _, _, bot = _bot(db)
        inst = db.add_instance("pm", "shop", node="n", harness="opencode", workdir="w")
        need = FakeChannel(2001, "needs-you")

        async def find(name: str | None) -> Any:
            return need if name == "needs-you" else None

        bot._find_text_channel = find  # type: ignore[method-assign]
        msg = messages_mod.Message(
            type="question",
            task="Approve plan",
            status="input-required",
            frm=inst.id,
            to="you",
            refs=[],
            body={"question": "Go?", "options": ["Yes", "No"], "default": "Yes"},
        )
        await bot.on_agent_event(inst.id, SimpleNamespace(kind="message", text=messages_mod.render(msg)))
        assert len(need.sent) == 1
        kwargs = need.sent[0][1]
        assert kwargs["view"] is not None
        assert kwargs["embed"].to_dict()["title"] == "question · Approve plan"
        assert inst.id not in bot._stream_buf

    asyncio.run(scenario())


def test_approval_cards_go_to_the_groups_needs_you_channel(db: Db, hub_env: Path):
    async def scenario():
        _, _, bot = _bot(db, approval_timeout=2.0)
        shared, shop_need = FakeChannel(2001, "needs-you"), FakeChannel(2002, "shop-needs-you")
        channels = {"needs-you": shared, "shop-needs-you": shop_need}

        async def find(name: str | None) -> Any:
            return channels.get(name or "")

        bot._find_text_channel = find  # type: ignore[method-assign]
        assert bot.needs_you_name("shop") == "shop-needs-you"
        assert bot.needs_you_name("client/shop") == "client-shop-needs-you"
        assert bot.needs_you_name(None) == bot.needs_you_name("unmapped") == "needs-you"
        inst = db.add_instance("coder", "shop", node="n", harness="opencode", workdir="w")
        db.update_instance(inst.id, session_id="sess-shop")
        options = [{"optionId": "a1", "kind": "allow_once"}, {"optionId": "r1", "kind": "reject_once"}]

        async def ask(session: str) -> None:
            task = asyncio.create_task(bot.approvals.decide(session, {"name": "bash"}, options))
            await _wait_until(lambda: len(shop_need.sent) + len(shared.sent) > ask.count)
            ask.count += 1
            task.cancel()
        ask.count = 0

        await ask("sess-shop")  # the shop coder's request: shop's own channel
        assert len(shop_need.sent) == 1 and not shared.sent
        await ask("sess-unknown")  # no instance for this session: the shared channel
        assert len(shared.sent) == 1
        del channels["shop-needs-you"]  # group channel missing: fall back to the shared one
        await ask("sess-shop")
        assert len(shared.sent) == 2 and len(shop_need.sent) == 1

    asyncio.run(scenario())


def test_auto_mode_approves_without_a_card_and_logs_it(db: Db, hub_env: Path):
    async def scenario():
        _, _, bot = _bot(db, approval_timeout=2.0)
        shared, shop_need = FakeChannel(2001, "needs-you"), FakeChannel(2002, "shop-needs-you")
        channels = {"needs-you": shared, "shop-needs-you": shop_need}

        async def find(name: str | None) -> Any:
            return channels.get(name or "")

        bot._find_text_channel = find  # type: ignore[method-assign]
        inst = db.add_instance("coder", "shop", node="n", harness="opencode", workdir="w")
        db.update_instance(inst.id, session_id="sess-shop")
        options = [{"optionId": "a1", "kind": "allow_once"}, {"optionId": "r1", "kind": "reject_once"}]
        answers: list[Any] = [("a1", "command inside the project"), (None, "redirect"), RuntimeError("bug"), None]

        async def decider(approval: Any) -> Any:
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer

        bot.approvals.set_auto(decider)
        tool = {"kind": "execute", "title": "git status", "rawInput": {"command": "git status"}}
        # 1) approved by the rules: no card, one log line in the group's channel
        assert await bot.approvals.decide("sess-shop", tool, options) == "a1"
        assert len(shop_need.sent) == 1 and shop_need.sent[0][0].startswith("✅ auto · Worker")
        assert "command inside the project" in shop_need.sent[0][0] and not bot.approvals.pending()

        # 2) rules say ask: a normal card that says why
        async def ask_and_reject() -> dict:
            task = asyncio.create_task(bot.approvals.decide("sess-shop", tool, options))
            await _wait_until(lambda: bool(bot.approvals.pending()))
            card = shop_need.sent[-1][1]["embed"].to_dict()
            await bot.approvals.resolve(bot.approvals.pending()[0].id, None, user_id=OWNER)
            assert await asyncio.wait_for(task, 1.0) is None
            return card

        card = await ask_and_reject()
        assert {"name": "auto mode asked because", "value": "redirect", "inline": False} in card["fields"]
        # 3) a broken rule never approves: card, with the reason
        card = await ask_and_reject()
        assert any(f["value"] == "auto mode error" for f in card["fields"])
        # 4) auto mode off for this request (None): a plain card, no note
        card = await ask_and_reject()
        assert not any(f["name"] == "auto mode asked because" for f in card["fields"])

    asyncio.run(scenario())


def test_launch_is_logged_in_launch_channel(db: Db, hub_env: Path):
    from hub.discord_bot import NewProjectResult

    async def scenario():
        _, _, bot = _bot(db)
        launch, shop = FakeChannel(3001, "launch"), FakeChannel(3002, "shop")
        channels = {"launch": launch, "shop": shop}

        async def find(name: str | None) -> Any:
            return channels.get(name or "")

        bot._find_text_channel = find  # type: ignore[method-assign]
        bot.add_group("shop", "shop")
        await bot._announce_launch(NewProjectResult(name="shop", path="C:/p/shop", mode="cloned", channel="shop"))
        assert launch.sent[0][0] == "🚀 `shop` (cloned) → <#3002> · `C:/p/shop`"

    asyncio.run(scenario())
    assert dbot.BotConfig(guild_id=1, owner_id=2).launch_channel == "launch"


def test_add_project_on_known_project_remakes_missing_channels(db: Db, hub_env: Path):
    async def scenario():
        _, _, bot = _bot(db)
        bot.add_group("shop", "shop")
        made: list[str] = []
        channels: dict[str, Any] = {"shop-needs-you": FakeChannel(3003, "shop-needs-you")}

        async def ensure(name: str) -> tuple[Any, bool]:
            if name in channels:
                return channels[name], False
            channels[name] = FakeChannel(3010 + len(made), name)
            made.append(name)
            return channels[name], True

        async def find(name: str | None) -> Any:
            return channels.get(name or "")

        bot.ensure_text_channel = ensure  # type: ignore[method-assign]
        bot._find_text_channel = find  # type: ignore[method-assign]
        reply = await bot._reopen_known_project("C:/Users/x/Projects/shop", None)
        assert made == ["shop"] and "made its missing channels again: #shop" in reply and "<#3010>" in reply
        again = await bot._reopen_known_project("C:/Users/x/Projects/shop", None)
        assert again == "`shop` is already in the hub: talk to it in <#3010>."
        assert await bot._reopen_known_project("C:/Users/x/Projects/other", None) is None

    asyncio.run(scenario())
