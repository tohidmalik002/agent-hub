"""Tests for head routing and guards."""
from __future__ import annotations

import pytest

from hub.db import Db
from hub.head import Guards, Inbound, Route, route


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setenv("HUB_HOME", str(tmp_path))
    database = Db(tmp_path / "hub.db")
    yield database
    database.close()


def _instance(db: Db, persona: str, group: str, **fields) -> str:
    inst = db.add_instance(
        persona, group, node="n1", harness="opencode", workdir="C:/proj"
    )
    if fields:
        db.update_instance(inst.id, **fields)
    return inst.id


# -- routing ---------------------------------------------------------------


def test_non_owner_is_rejected(db):
    msg = Inbound("/status", "intruder", "ops", None, ["coder"])
    result = route(msg, db, owner_id="owner-1")
    assert result.target == "reject"
    assert result.reason


def test_slash_command_goes_to_head(db):
    inst = _instance(db, "coder", "ops", thread_id="t1")
    msg = Inbound("/status", "owner-1", "ops", "t1", ["coder"])
    assert route(msg, db, owner_id="owner-1").target == "head"


def test_thread_owner_wins(db):
    owner = _instance(db, "coder", "ops", thread_id="thread-42")
    other = _instance(db, "pm", "ops")
    assert other != owner
    msg = Inbound("hello", "owner-1", "ops", "thread-42", ["pm"])
    result = route(msg, db, owner_id="owner-1")
    assert result.target == owner
    assert owner in result.reason


def test_unknown_thread_falls_through(db):
    msg = Inbound("hello", "owner-1", "ops", "thread-unknown", [])
    assert route(msg, db, owner_id="owner-1").target == "summon:pm"


def test_mention_routes_to_live_instance_in_channel_group(db):
    live = _instance(db, "coder", "ops", state="working")
    _instance(db, "coder", "other-group", state="idle")
    msg = Inbound("do it", "owner-1", "ops", None, ["coder"])
    result = route(msg, db, owner_id="owner-1")
    assert result.target == live
    assert "coder" in result.reason


def test_mention_skips_dead_instances(db):
    for state in ("done", "failed", "paused"):
        _instance(db, "coder", "ops", state=state)
    msg = Inbound("do it", "owner-1", "ops", None, ["coder"])
    assert route(msg, db, owner_id="owner-1").target == "summon:coder"


def test_mention_without_any_instance_summons(db):
    msg = Inbound("do it", "owner-1", "ops", None, ["reviewer"])
    result = route(msg, db, owner_id="owner-1")
    assert result.target == "summon:reviewer"
    assert result.reason


def test_mention_normalizes_at_prefix_and_case(db):
    live = _instance(db, "Tester", "ops")
    msg = Inbound("check", "owner-1", "ops", None, ["@tester"])
    assert route(msg, db, owner_id="owner-1").target == live
    msg2 = Inbound("check", "owner-1", "ops", None, ["Tester"])
    assert route(msg2, db, owner_id="owner-1").target == live


def test_two_mentions_go_to_chief(db):
    _instance(db, "coder", "ops")
    _instance(db, "tester", "ops")
    msg = Inbound("both of you", "owner-1", "ops", None, ["coder", "tester"])
    assert route(msg, db, owner_id="owner-1").target == "summon:pm"


def test_no_mention_goes_to_chief(db):
    _instance(db, "coder", "ops")
    _instance(db, "operator", "ops", state="working")
    msg = Inbound("hi", "owner-1", "ops", None, [])
    assert route(msg, db, owner_id="owner-1").target == "summon:pm"
    chief = _instance(db, "pm", "ops", state="idle")
    assert route(msg, db, owner_id="owner-1").target == chief
    assert route(Inbound("hi", "owner-1", "ops", None, ["guide"]), db, owner_id="owner-1").target != chief


def test_route_dataclass_fields():
    r = Route("operator", "triage")
    assert r.target == "operator" and r.reason == "triage"
    m = Inbound("x", "a", "c")
    assert m.thread_id is None and m.mentions == []


# -- guards ----------------------------------------------------------------


def test_hop_cap_counts_recorded_hops(db):
    guards = Guards(db, hop_cap=5)
    assert guards.check_hop("c1") is True
    for n in range(4):
        guards.record_hop("c1", "a", "b", None)
        assert guards.check_hop("c1") is True, n
    guards.record_hop("c1", "b", "c", None)
    assert guards.check_hop("c1") is False


def test_hop_cap_is_per_chain(db):
    guards = Guards(db, hop_cap=2)
    guards.record_hop("c1", "a", "b", None)
    guards.record_hop("c1", "b", "c", None)
    guards.record_hop("c2", "x", "y", None)
    assert guards.check_hop("c1") is False
    assert guards.check_hop("c2") is True
    assert guards.check_hop("c3") is True


def test_hop_cap_zero_and_invalid():
    with pytest.raises(ValueError):
        Guards(None, hop_cap=-1)  # type: ignore[arg-type]


def test_record_hop_logs_event_data(db):
    guards = Guards(db)
    guards.record_hop("chain-9", "coder-1", "tester-1", "PR-1")
    events = db.events(kind="hop")
    assert len(events) == 1
    assert events[0].data == {
        "chain": "chain-9",
        "frm": "coder-1",
        "to": "tester-1",
        "artifact": "PR-1",
    }


def test_guards_persist_across_restart(tmp_path, monkeypatch):
    monkeypatch.setenv("HUB_HOME", str(tmp_path))
    path = tmp_path / "hub.db"
    first = Db(path)
    guards = Guards(first, hop_cap=3)
    guards.record_hop("c1", "a", "b", None)
    guards.record_hop("c1", "b", "a", None)
    guards.record_hop("c1", "a", "b", None)
    first.close()

    second = Db(path)
    try:
        again = Guards(second, hop_cap=3)
        assert again.check_hop("c1") is False
        assert again.loop_detected("c1") is True
    finally:
        second.close()


def test_loop_detected_after_three_bounces_no_artifact(db):
    guards = Guards(db)
    guards.record_hop("c1", "a", "b", None)
    guards.record_hop("c1", "b", "a", None)
    assert guards.loop_detected("c1") is False
    guards.record_hop("c1", "a", "b", None)
    assert guards.loop_detected("c1") is True


def test_loop_detected_same_direction_counts_as_pair(db):
    guards = Guards(db)
    for _ in range(3):
        guards.record_hop("c1", "a", "b", None)
    assert guards.loop_detected("c1") is True


def test_different_pairs_are_not_a_loop(db):
    guards = Guards(db)
    guards.record_hop("c1", "a", "b", None)
    guards.record_hop("c1", "b", "c", None)
    guards.record_hop("c1", "c", "a", None)
    assert guards.loop_detected("c1") is False


def test_new_artifact_resets_bounce(db):
    guards = Guards(db)
    guards.record_hop("c1", "a", "b", None)
    guards.record_hop("c1", "b", "a", "PR-1")
    guards.record_hop("c1", "a", "b", None)
    guards.record_hop("c1", "b", "a", None)
    assert guards.loop_detected("c1") is False
    guards.record_hop("c1", "a", "b", None)
    assert guards.loop_detected("c1") is True


def test_repeated_artifact_is_not_new(db):
    guards = Guards(db)
    for frm, to in (("a", "b"), ("b", "a"), ("a", "b")):
        guards.record_hop("c1", frm, to, "PR-1")
    assert guards.loop_detected("c1") is False
    guards.record_hop("c1", "b", "a", "PR-1")
    assert guards.loop_detected("c1") is True


def test_new_artifact_at_tail_clears_previous_loop(db):
    guards = Guards(db)
    guards.record_hop("c1", "a", "b", None)
    guards.record_hop("c1", "b", "a", None)
    guards.record_hop("c1", "a", "b", None)
    assert guards.loop_detected("c1") is True
    guards.record_hop("c1", "b", "a", "PR-2")
    assert guards.loop_detected("c1") is False


def test_loops_are_per_chain_and_ignore_other_kinds(db):
    guards = Guards(db)
    for _ in range(3):
        guards.record_hop("c1", "a", "b", None)
    guards.record_hop("c2", "a", "b", None)
    db.log("hop", chain="c3", frm="a", to="b", artifact=None)
    db.log("message", chain="c2", frm="a", to="b", artifact=None)
    assert guards.loop_detected("c1") is True
    assert guards.loop_detected("c2") is False


def test_events_beyond_first_page_are_seen(db):
    guards = Guards(db)
    # Other chains fill more than one page (200) of hop events.
    for n in range(210):
        guards.record_hop(f"noise-{n}", "a", "b", None)
    guards.record_hop("c1", "a", "b", None)
    guards.record_hop("c1", "b", "a", None)
    guards.record_hop("c1", "a", "b", None)
    assert guards.loop_detected("c1") is True
    assert Guards(db, hop_cap=3).check_hop("c1") is False


def test_hop_cap_counts_only_since_pm_stepped_in(tmp_path):
    from hub.db import Db
    from hub.head.guards import Guards
    g = Guards(Db(tmp_path / "hub.db"), hop_cap=2)
    g.record_hop("c", "coder", "tester", None)
    g.record_hop("c", "tester", "coder", None)
    assert not g.check_hop("c") and not g.check_hop("c", reset_by="pm")
    g.record_hop("c", "coder", "pm", "branch:x")  # the PM is involved: fresh budget after this hop
    assert not g.check_hop("c") and g.check_hop("c", reset_by="pm")
    g.record_hop("c", "pm", "tester", None)
    g.record_hop("c", "tester", "reviewer", None)
    g.record_hop("c", "reviewer", "coder", None)
    assert not g.check_hop("c", reset_by="pm")
