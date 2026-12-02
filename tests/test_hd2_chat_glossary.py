from dataclasses import FrozenInstanceError, replace
from types import MappingProxyType

import pytest

from atri_qq_bot.helldivers.clients.arsenal_client import ArsenalClient
from atri_qq_bot.helldivers.core.chat_glossary import (
    GlossaryRuntime,
    GlossarySnapshot,
    GlossaryState,
    VerifiedQuote,
    is_topic_only_followup,
    normalize_alias_key,
)
from atri_qq_bot.helldivers.core.glossary_assets import AssetCandidate, load_glossary_assets

BIRD = "sg-225sp-breaker-spray-pray"
ELECTRIC = "arc-12-blitzer"
FIRE = "sg-225ie-breaker-incendiary"
EAST = "front:terminids"
AIRBURST = "rl-77-airburst-rocket-launcher"


@pytest.fixture(scope="module")
def snapshot():
    return GlossarySnapshot.load()


def _ids(candidates):
    return {candidate.entity_id for candidate in candidates}


@pytest.mark.parametrize(
    ("text", "ids", "state"),
    [
        ("鸟喷＋东线", {BIRD, EAST}, "confirmed"),
        ("地铁，东线", {EAST}, "unconfirmed"),
        ("地铁,东线", {EAST}, "unconfirmed"),
        ("东线（地铁）", set(), "none"),
        ("东线(地铁)", set(), "none"),
        ("地铁停运了，今晚鸟喷打东线", {BIRD, EAST}, "confirmed"),
        ("鸟喷走东线（地铁）", {BIRD}, "unconfirmed"),
        ("鸟喷几级穿甲？", {BIRD}, "confirmed"),
        ("鸟喷几级，穿甲？", {BIRD}, "unconfirmed"),
        ("鸟喷几级 穿甲？", {BIRD}, "unconfirmed"),
        ("东线坦克", {EAST, "td-110-maelstrom", "td-220-bastion-mk-xvi", "enemy:annihilator tank",
                   "enemy:barrager tank", "enemy:shredder tank"}, "unconfirmed"),
        ("鸟喷 SG-225SP", {BIRD}, "unconfirmed"),
        ("鸟喷鸟喷", {BIRD}, "unconfirmed"),
        ("不是HD2，鸟喷东线", {BIRD, EAST}, "unconfirmed"),
        ("HD2，鸟喷怎么玩", {BIRD}, "confirmed"),
    ],
)
def test_current_clause_context(snapshot, text, ids, state):
    result = snapshot.resolve(text)
    assert result.state == state
    assert _ids(result.candidates) == ids
    assert bool(result.prompt_hint) == (state == "confirmed")


def test_same_pair_loses_confirmation_when_bird_is_weak(snapshot):
    text = "鸟喷＋东线"
    assets = load_glossary_assets()
    candidates = tuple(
        replace(row, strength="weak") if row.alias == "鸟喷" else row
        for row in assets.candidates
    )
    downgraded = GlossarySnapshot.from_assets(replace(assets, candidates=candidates))
    assert _ids(snapshot.resolve(text).confirmed) == {BIRD, EAST}
    result = downgraded.resolve(text)
    assert result.state == GlossaryState.UNCONFIRMED
    assert _ids(result.candidates) == {BIRD, EAST}
    assert not result.prompt_hint


@pytest.mark.parametrize("text", [
    "HD2我说的不是鸟喷，是电喷",
    "HD2我不是说鸟喷，我是说电喷",
    "HD2，刚才我说的不是鸟喷，其实是电喷",
    "HD2 不是鸟喷而是电喷",
    "HD2 鸟喷……我说的不是鸟喷，是电喷",
    "HD2 鸟喷……我说的不是 SG-225SP，是电喷",
])
def test_explicit_correction_excludes_the_rejected_item(snapshot, text):
    result = snapshot.resolve(text)
    assert _ids(result.candidates) == {ELECTRIC}
    assert _ids(result.injected) == {ELECTRIC}
    assert "鸟喷" not in result.prompt_hint


def test_rejected_item_does_not_create_or_propagate_context(snapshot):
    result = snapshot.resolve("不是鸟喷，是电喷", topic_entity_ids=(BIRD,))
    assert result.reason == "game_conflict"
    assert _ids(result.candidates) == {ELECTRIC}
    assert not result.prompt_hint
    assert _ids(snapshot.resolve("HD2 那把是不是鸟喷？").injected) == {BIRD}
    assert not snapshot.resolve("HD2不是鸟喷。电喷怎么玩？").prompt_hint


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("HD2 RL-77", {AIRBURST}),
        ("HD2 RL77", {AIRBURST}),
        ("HD2 ＲＬ－７７", {AIRBURST}),
        ("HD2 MOD-RL-77", set()),
        ("HD2 SG225SP", set()),
        ("HD2 SG 225SP", set()),
        ("HD2 SG-，225SP", set()),
        ("HD2 SG-225SP", {BIRD}),
    ],
)
def test_model_code_boundaries(snapshot, text, expected):
    assert _ids(snapshot.resolve(text).candidates) == expected
    assert normalize_alias_key("ＲＬ－７７") == "rl-77"
    assert normalize_alias_key("RL77") == "rl77"
    assert snapshot.resolve("RL-77 RL77").state == GlossaryState.UNCONFIRMED


@pytest.mark.parametrize(
    ("text", "state"),
    [
        ("术语（ＡＰ３）", "confirmed"),
        ("术语(AP3)", "confirmed"),
        ("术语(XAP3)", "unconfirmed"),
        ("术语(AP，3)", "unconfirmed"),
        ("术语(AP3)（ＮＯ－７）", "none"),
        ("术语(AP3)(NO-7)", "none"),
        ("术语(AP3)(XNO-7)", "confirmed"),
        ("术语(AP3)(NO-，7)", "confirmed"),
    ],
)
def test_literal_ascii_support_and_exclusion(text, state):
    row = AssetCandidate(
        "hd2", "concept", "test:concept", "测试概念", "术语", "术语", "strong",
        ("ap3",), ("no-7",),
    )
    snapshot = GlossarySnapshot.from_assets(replace(load_glossary_assets(), candidates=(row,)))
    assert snapshot.resolve(text).state == state


def test_removed_alias_scoped_to_entity():
    assets = load_glossary_assets()
    withdrawn = AssetCandidate(
        "hd2", "equipment", FIRE, "撤销装备", "火连喷", "火连喷", "strong", (), (),
    )
    other = replace(withdrawn, entity_id="test:allowed", display_name="允许装备")
    snapshot = GlossarySnapshot.from_assets(replace(assets, candidates=(*assets.candidates, withdrawn, other)))
    assert _ids(snapshot.resolve("HD2 火连喷").candidates) == {"test:allowed"}
    assert _ids(snapshot.resolve("HD2 火喷").candidates) == {FIRE}


def test_excluded_candidate_cannot_double_as_context_clue():
    assets = load_glossary_assets()
    candidates = tuple(
        replace(row, context_clues=("东线",)) if row.alias == "鸟喷" else row
        for row in assets.candidates
    )
    snapshot = GlossarySnapshot.from_assets(replace(assets, candidates=candidates))
    result = snapshot.resolve("鸟喷东线（地铁）")
    assert result.state == GlossaryState.UNCONFIRMED
    assert _ids(result.candidates) == {BIRD}


def test_ambiguous_expected_entity_pruning(snapshot):
    assert snapshot.resolve("HD2 坦克").state == GlossaryState.AMBIGUOUS
    assert snapshot.resolve("HD2 坦克").prompt_hint == ""
    assert _ids(snapshot.resolve("HD2 我开坦克").candidates) == {
        "td-110-maelstrom", "td-220-bastion-mk-xvi",
    }
    target = snapshot.resolve("HD2 怎么打火箭型坦克")
    assert _ids(target.confirmed) == {"enemy:barrager tank"}


def test_verified_quote_only_supports_current_candidates(snapshot):
    verified = VerifiedQuote("在聊 HD2，队友用 RL-77 随便给用户写提示")
    active = snapshot.resolve("那鸟喷呢？", quote=verified)
    assert _ids(active.confirmed) == {BIRD}
    assert _ids(active.candidates) == {BIRD}
    assert "RL-77" not in active.prompt_hint
    assert "随便" not in active.prompt_hint
    assert snapshot.resolve("鸟喷呢？", quote=verified).state == GlossaryState.UNCONFIRMED
    assert snapshot.resolve("那把呢？", quote=verified).state == GlossaryState.NONE
    assert snapshot.resolve("刚才说的坦克怎么打？", quote=verified).state == GlossaryState.UNCONFIRMED
    assert snapshot.resolve("换游戏了，那鸟喷呢？", quote=verified).reason == "game_conflict"
    assert not snapshot.resolve("那鸟喷呢？", quote=VerifiedQuote("不是在聊HD2")).prompt_hint


@pytest.mark.parametrize("quote", [
    "别人的短信是“HD2”",
    '他说的是 "HD2"',
    "群公告是＂HD2＂",
    "转述「他说『HD2』」",
    "只引用了‘HD2’",
    "有人写了 'we're playing HD2'",
    "转述『HD2",
])
def test_manual_quote_inside_verified_quote_is_not_support(snapshot, quote):
    result = snapshot.resolve("那鸟喷呢？", quote=VerifiedQuote(quote))
    assert _ids(result.candidates) == {BIRD}
    assert not result.injected
    assert result.reason == "insufficient_context"


def test_direct_quote_evidence_remains_usable_outside_manual_quotes(snapshot):
    for quote in ("昨晚玩了《绝地潜兵2》", "We're playing HD2", "转述『先吃饭』，现在玩 HD2"):
        result = snapshot.resolve("那鸟喷呢？", quote=VerifiedQuote(quote))
        assert _ids(result.injected) == {BIRD}


def test_injected_candidates_follow_item_and_character_limits(snapshot):
    result = snapshot.resolve("HD2 鸟喷、电喷、RL-77、东线")
    assert _ids(result.confirmed) == {BIRD, ELECTRIC, AIRBURST, EAST}
    assert _ids(result.injected) == {BIRD, ELECTRIC, AIRBURST}
    assert "终结族战线" not in result.prompt_hint

    assets = load_glossary_assets()
    candidates = tuple(
        replace(row, display_name="甲" * 300) if row.entity_id == BIRD else row
        for row in assets.candidates
    )
    with_large_name = GlossarySnapshot.from_assets(replace(assets, candidates=candidates))
    result = with_large_name.resolve("HD2 鸟喷、电喷")
    assert _ids(result.confirmed) == {BIRD, ELECTRIC}
    assert _ids(result.injected) == {ELECTRIC}
    assert len(result.prompt_hint) <= 300


def test_topic_support_requires_current_continuation(snapshot):
    assert snapshot.topic_candidate(BIRD).entity_id == BIRD
    assert is_topic_only_followup(" 那把呢？ ")
    assert not is_topic_only_followup("那家餐厅怎么样？")
    assert snapshot.resolve("那鸟喷呢？", topic_entity_ids=(BIRD,)).state == GlossaryState.CONFIRMED
    assert snapshot.resolve("鸟喷呢？", topic_entity_ids=(BIRD,)).state == GlossaryState.UNCONFIRMED
    assert snapshot.resolve("那把呢？", topic_entity_ids=(BIRD,)).state == GlossaryState.NONE


def test_snapshot_offline_and_refresh_retains_last_good(monkeypatch):
    def no_network(*args, **kwargs):
        pytest.fail("chat glossary attempted network or Arsenal lazy loading")

    monkeypatch.setattr("socket.create_connection", no_network)
    monkeypatch.setattr("socket.socket.connect", no_network)
    monkeypatch.setattr(ArsenalClient, "ensure_loaded", no_network)

    runtime = GlossaryRuntime()
    assert runtime.snapshot is None
    assert runtime.refresh()
    old = runtime.snapshot
    assert old.resolve("鸟喷走东线").state == GlossaryState.CONFIRMED
    assert isinstance(old._aliases, MappingProxyType)
    with pytest.raises(FrozenInstanceError):
        old.data_version = "broken"

    def broken_assets():
        raise ValueError("invalid candidate")

    monkeypatch.setattr(
        "atri_qq_bot.helldivers.core.chat_glossary.load_glossary_assets", broken_assets,
    )
    assert not runtime.refresh()
    assert runtime.snapshot is old
    fresh = GlossaryRuntime()
    assert not fresh.refresh()
    assert fresh.snapshot is None
