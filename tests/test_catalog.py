import pytest

from hub.catalog import Catalog, NoRoute

DS = "opencode/opencode-go/deepseek-v4.1-flash"
HAIKU = "claude/anthropic-plan/claude-haiku-5-5"
SONNET = "claude/anthropic-plan/claude-sonnet-5-5"
OPUS = "claude/anthropic-plan/claude-opus-5-5"


@pytest.fixture(scope="module")
def cat():
    return Catalog.load()


def test_real_config_loads(cat):
    assert len(cat.routes) == 4
    assert cat.preference[:2] == [DS, HAIKU]
    assert cat.routing["fallback"] == "queue_and_ping"


@pytest.mark.parametrize("needs,expected", [
    (["code"], DS), (["plan"], SONNET), (["deep"], OPUS), (["review", "strong"], SONNET),
])
def test_needs_pick_first_preferred(cat, needs, expected):
    assert cat.select(needs).id == expected


def test_reviewer_diversity(cat):
    assert cat.select(["code"], exclude_families=["deepseek"]).id == SONNET


def test_over_limit_by_provider_and_route(cat):
    assert cat.select(["code"], over_limit=["opencode-go"]).id == SONNET
    assert cat.select(["cheap"], over_limit=[DS]).id == HAIKU


def test_available_restricts(cat):
    assert cat.select(["code"], available=[OPUS]).id == OPUS


def test_explicit_harness_and_model(cat):
    assert cat.select(["code"], harness="claude").id == SONNET
    assert cat.select([], model="claude-opus-5-5").id == OPUS
    assert cat.select([], model=OPUS).id == OPUS


def test_no_route(cat):
    with pytest.raises(NoRoute):
        cat.select(["deep"], harness="opencode")


def _write(tmp_path, body):
    p = tmp_path / "models.yml"
    p.write_text(body, encoding="utf-8")
    return Catalog.load(p, tmp_path / "missing.yml")


ROUTE = "  - {{id: {id}, harness: h, provider: p, model: {id}, family: f, tags: [x]}}\n"


def test_duplicate_route_id(tmp_path):
    with pytest.raises(ValueError, match="duplicate"):
        _write(tmp_path, "routes:\n" + ROUTE.format(id="a") + ROUTE.format(id="a"))


def test_unknown_preference(tmp_path):
    with pytest.raises(ValueError, match="unknown"):
        _write(tmp_path, "routes:\n" + ROUTE.format(id="a") + "preference: [b]\n")


def test_unpreferred_route_still_selectable(tmp_path):
    cat = _write(tmp_path, "routes:\n" + ROUTE.format(id="a") + ROUTE.format(id="b") + "preference: [b]\n")
    assert cat.preference == ["b", "a"]
    assert cat.select(["x"], over_limit=["b"]).id == "a"
    assert cat.routing == {}
