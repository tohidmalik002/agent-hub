"""Tests for hub.messages: envelope parse/render, Discord card and visibility."""

from __future__ import annotations

import pytest

from hub.messages import (
    STATUSES,
    TYPES,
    Message,
    MessageError,
    card,
    parse,
    render,
    visibility,
)


@pytest.fixture(autouse=True)
def hub_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HUB_HOME", str(tmp_path))
    return tmp_path


def make_raw(yaml_body: str, text: str = "") -> str:
    raw = "```hub\n" + yaml_body.rstrip("\n") + "\n```"
    if text:
        raw += "\n\n" + text
    return raw


VALID_BODIES = {
    "handoff": "needs: tester runs the suite\nacceptance: all tests green\n",
    "question": "question: use option A or B?\noptions:\n  - A\n  - B\ndefault: A\n",
    "done": "evidence: 12 passed in 0.4s\n",
    "failed": "error: import error\ntried: reinstalling pytest\n",
    "pr": "branch: feat/x\nsummary: adds parser\ntests: 12 passed\n",
    "info": "note: nothing to do\n",
}


def base_envelope(msg_type: str) -> str:
    return (
        f"type: {msg_type}\n"
        "task: T-1\n"
        "status: submitted\n"
        "from: coder-1\n"
        "to: tester-1\n"
        "refs: [docs/ARCHITECTURE.md]\n"
    )


def sample_message(msg_type: str = "handoff", text: str = "") -> Message:
    return Message(
        type=msg_type,
        task="T-1",
        status="submitted",
        frm="coder-1",
        to="tester-1",
        refs=["docs/ARCHITECTURE.md", "PR#4"],
        body={"needs": "tester runs the suite", "acceptance": "all tests green"},
        text=text,
    )


def test_constants():
    assert TYPES == ("handoff", "question", "done", "failed", "info", "pr")
    assert STATUSES == ("submitted", "working", "input-required", "completed", "failed")


@pytest.mark.parametrize("msg_type", TYPES)
def test_parse_valid_types(msg_type):
    raw = make_raw(base_envelope(msg_type) + VALID_BODIES[msg_type], "Free English line.")
    msg = parse(raw)
    assert msg.type == msg_type
    assert msg.task == "T-1"
    assert msg.status == "submitted"
    assert msg.frm == "coder-1"
    assert msg.to == "tester-1"
    assert msg.refs == ["docs/ARCHITECTURE.md"]
    assert msg.text == "Free English line."
    assert "needs" not in msg.body or msg_type == "handoff"
    assert "type" not in msg.body and "from" not in msg.body


def test_parse_defaults_refs_and_no_text():
    raw = make_raw(
        "type: info\ntask: T-2\nstatus: working\nfrom: a\nto: b\nmessage: hello\n"
    )
    msg = parse(raw)
    assert msg.refs == []
    assert msg.text == ""
    assert msg.body == {"message": "hello"}


def test_parse_ignores_whitespace_around_block_and_text():
    raw = "\n\n" + make_raw("type: info\ntask: T-2\nstatus: working\nfrom: a\nto: b\n", "hi\n\n\n")
    msg = parse(raw + "\n\n")
    assert msg.text == "hi"


def test_parse_allows_exactly_ten_text_lines():
    text = "\n".join(f"line {i}" for i in range(10))
    msg = parse(make_raw("type: info\ntask: T\nstatus: completed\nfrom: a\nto: b\n", text))
    assert msg.text == text


def test_parse_rejects_eleven_text_lines():
    text = "\n".join(f"line {i}" for i in range(11))
    with pytest.raises(MessageError):
        parse(make_raw("type: info\ntask: T\nstatus: completed\nfrom: a\nto: b\n", text))


@pytest.mark.parametrize(
    "raw",
    [
        "no fence here",
        "```hub\ntype: info\ntask: T\nstatus: working\nfrom: a\nto: b\n",
        "```yaml\ntype: info\n```",
        "text before\n```hub\ntype: info\ntask: T\nstatus: working\nfrom: a\nto: b\n```",
        make_raw("type: info\ntask: T\nstatus: working\nfrom: a\nto: b\n") + "\n```hub\ntype: info\n```",
        make_raw("not: [valid"),
        make_raw("- a list"),
        make_raw(""),
    ],
)
def test_parse_rejects_malformed_raw(raw):
    with pytest.raises(MessageError):
        parse(raw)


@pytest.mark.parametrize("bad_type", ["", "weird", "HANDOFF"])
def test_parse_rejects_unknown_type(bad_type):
    raw = make_raw(f"type: {bad_type!r}\ntask: T\nstatus: working\nfrom: a\nto: b\n")
    with pytest.raises(MessageError):
        parse(raw)


@pytest.mark.parametrize("bad_status", ["", "open", "COMPLETED"])
def test_parse_rejects_unknown_status(bad_status):
    raw = make_raw(f"type: info\ntask: T\nstatus: {bad_status!r}\nfrom: a\nto: b\n")
    with pytest.raises(MessageError):
        parse(raw)


@pytest.mark.parametrize("missing", ["type", "task", "status", "from", "to"])
def test_parse_rejects_missing_envelope_field(missing):
    fields = {
        "type": "info",
        "task": "T-1",
        "status": "working",
        "from": "a",
        "to": "b",
    }
    del fields[missing]
    yaml_body = "\n".join(f"{k}: {v}" for k, v in fields.items()) + "\n"
    with pytest.raises(MessageError):
        parse(make_raw(yaml_body))


@pytest.mark.parametrize("field_name", ["task", "from", "to"])
def test_parse_rejects_empty_envelope_strings(field_name):
    fields = {
        "type": "info",
        "task": "T-1",
        "status": "working",
        "from": "a",
        "to": "b",
    }
    fields[field_name] = "''"
    yaml_body = "\n".join(f"{k}: {v}" for k, v in fields.items()) + "\n"
    with pytest.raises(MessageError):
        parse(make_raw(yaml_body))


def test_parse_rejects_bad_refs():
    raw = make_raw(
        "type: info\ntask: T\nstatus: working\nfrom: a\nto: b\nrefs: not-a-list\n"
    )
    with pytest.raises(MessageError):
        parse(raw)
    raw = make_raw(
        "type: info\ntask: T\nstatus: working\nfrom: a\nto: b\nrefs: [1, 2]\n"
    )
    with pytest.raises(MessageError):
        parse(raw)


@pytest.mark.parametrize(
    "msg_type,body",
    [
        ("handoff", "needs: x\n"),
        ("handoff", "acceptance: y\n"),
        ("handoff", "needs: ''\nacceptance: y\n"),
        ("question", "options: [A, B]\ndefault: A\n"),
        ("question", "question: q?\ndefault: A\n"),
        ("question", "question: q?\noptions: [A]\ndefault: A\n"),
        ("question", "question: q?\noptions: [A, B]\ndefault: C\n"),
        ("question", "question: q?\noptions: [A, '']\ndefault: A\n"),
        ("question", "question: q?\noptions: [A, B]\n"),
        ("done", "other: x\n"),
        ("done", "evidence: ''\n"),
        ("failed", "error: boom\n"),
        ("failed", "tried: retry\n"),
        ("pr", "branch: b\nsummary: s\n"),
        ("pr", "branch: b\ntests: ok\n"),
        ("pr", "summary: s\ntests: ok\n"),
    ],
)
def test_parse_rejects_missing_type_fields(msg_type, body):
    with pytest.raises(MessageError):
        parse(make_raw(base_envelope(msg_type) + body))


def test_parse_accepts_question_default_by_value():
    raw = make_raw(
        base_envelope("question")
        + "question: pick one?\noptions:\n  - alpha\n  - beta\ndefault: beta\n"
    )
    msg = parse(raw)
    assert msg.body["default"] == "beta"
    assert msg.body["options"] == ["alpha", "beta"]


@pytest.mark.parametrize("msg_type", TYPES)
def test_render_round_trip(msg_type):
    raw = make_raw(base_envelope(msg_type) + VALID_BODIES[msg_type], "Two lines.\nSecond line.")
    msg = parse(raw)
    again = parse(render(msg))
    assert again == msg
    assert render(again) == render(msg)


def test_render_preserves_unicode_and_multiline_values():
    msg = Message(
        type="handoff",
        task="Tâche-ü",
        status="working",
        frm="coder-1",
        to="tester-1",
        refs=["réf/1"],
        body={
            "needs": "ligne 1\nligne 2",
            "acceptance": ["critère A", "critère B"],
        },
        text="Une ligne.\nDeuxième ligne.",
    )
    rendered = render(msg)
    assert "```hub" in rendered and rendered.rstrip().endswith("Deuxième ligne.")
    assert parse(rendered) == msg


def test_render_without_text_has_no_trailing_english():
    msg = sample_message()
    rendered = render(msg)
    assert rendered.startswith("```hub\n")
    assert rendered.endswith("```")


def test_render_validates_message():
    bad = sample_message("handoff")
    bad.body = {"needs": "only needs"}
    with pytest.raises(MessageError):
        render(bad)
    bad_type = sample_message()
    bad_type.type = "bogus"
    with pytest.raises(MessageError):
        render(bad_type)
    bad_status = sample_message()
    bad_status.status = "bogus"
    with pytest.raises(MessageError):
        render(bad_status)
    reserved = sample_message()
    reserved.body = {"needs": "n", "acceptance": "a", "status": "x"}
    with pytest.raises(MessageError):
        render(reserved)
    too_long = sample_message(text="\n".join(str(i) for i in range(11)))
    with pytest.raises(MessageError):
        render(too_long)


def test_card_basic_shape():
    msg = sample_message(text="Please pick this up.")
    embed = card(msg)
    assert embed["title"] == "handoff · T-1"
    assert embed["description"] == "Please pick this up."
    fields = {f["name"]: f["value"] for f in embed["fields"]}
    assert fields["status"] == "submitted"
    assert "coder-1" in fields["from → to"] and "tester-1" in fields["from → to"]
    assert fields["refs"] == "docs/ARCHITECTURE.md, PR#4"
    assert fields["needs"] == "tester runs the suite"
    assert fields["acceptance"] == "all tests green"
    for item in embed["fields"]:
        assert isinstance(item["name"], str) and item["name"]
        assert isinstance(item["value"], str) and item["value"]


def test_card_without_text_has_no_description():
    embed = card(sample_message())
    assert "description" not in embed


def card_size(embed: dict) -> int:
    total = len(embed.get("title", ""))
    total += len(embed.get("description", ""))
    for item in embed.get("fields", []):
        total += len(item["name"]) + len(item["value"])
    return total


def test_card_formats_list_and_dict_body_values():
    msg = Message(
        type="done",
        task="T-9",
        status="completed",
        frm="coder-1",
        to="pm-1",
        refs=[],
        body={"evidence": ["pytest: 5 passed", "lint: clean"], "meta": {"a": 1}},
    )
    embed = card(msg)
    fields = {f["name"]: f["value"] for f in embed["fields"]}
    assert "pytest: 5 passed" in fields["evidence"]
    assert "lint: clean" in fields["evidence"]
    assert "a: 1" in fields["meta"]


def test_card_is_bounded_to_6000_chars():
    msg = sample_message("handoff", text="T" * 20_000)
    msg.body = {
        "needs": "N" * 20_000,
        "acceptance": "A" * 20_000,
        "extra": "E" * 20_000,
    }
    embed = card(msg)
    assert card_size(embed) <= 6000
    assert embed["title"]


def test_card_bounds_many_fields():
    msg = sample_message("info")
    msg.body = {f"field-{i}": "x" * 2000 for i in range(60)}
    embed = card(msg)
    assert len(embed["fields"]) <= 25
    assert card_size(embed) <= 6000


def test_card_rejects_unknown_type():
    bad = sample_message()
    bad.type = "bogus"
    with pytest.raises(MessageError):
        card(bad)


def question(to: str) -> Message:
    return Message(
        type="question",
        task="T-1",
        status="input-required",
        frm="coder-1",
        to=to,
        refs=[],
        body={"question": "A or B?", "options": ["A", "B"], "default": "A"},
    )


@pytest.mark.parametrize(
    "msg_type,expected",
    [
        ("handoff", "thread"),
        ("done", "thread"),
        ("pr", "thread"),
        ("failed", "group"),
        ("info", "quiet"),
    ],
)
def test_visibility_by_type(msg_type, expected):
    msg = sample_message(msg_type)
    assert visibility(msg) == expected


def test_visibility_question_to_you_is_needs_you():
    assert visibility(question("you")) == "needs-you"
    assert visibility(question("You")) == "needs-you"
    assert visibility(question(" you ")) == "needs-you"


def test_visibility_question_to_others_is_group():
    assert visibility(question("pm-1")) == "group"
    assert visibility(question("tech-lead")) == "group"


def test_visibility_rejects_unknown_type():
    bad = sample_message()
    bad.type = "bogus"
    with pytest.raises(MessageError):
        visibility(bad)
