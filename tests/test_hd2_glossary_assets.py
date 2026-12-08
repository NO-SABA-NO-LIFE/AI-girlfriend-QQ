from __future__ import annotations

import json
import socket
from importlib.resources import files
from pathlib import Path

import pytest

from atri_qq_bot.helldivers.core.glossary_assets import (
    CHAT_ASSET,
    LEGACY_ASSET,
    NAMES_ASSET,
    GlossaryAssetError,
    load_glossary_assets,
    normalize_alias_key,
)


@pytest.fixture
def bundle_dir(tmp_path: Path) -> Path:
    packaged = files("atri_qq_bot").joinpath("helldivers", "assets")
    for name in (CHAT_ASSET, LEGACY_ASSET, NAMES_ASSET):
        (tmp_path / name).write_bytes(packaged.joinpath(name).read_bytes())
    return tmp_path


def edit_json(path, change):
    content = json.loads(path.read_bytes())
    change(content)
    path.write_text(json.dumps(content, ensure_ascii=False), encoding="utf-8")


def test_pilot_asset_is_offline_and_full(monkeypatch):
    def deny_network(*_args, **_kwargs):
        pytest.fail("unexpected network access loading chat glossary assets")

    monkeypatch.setattr(socket, "create_connection", deny_network)
    monkeypatch.setattr(socket.socket, "connect", deny_network)
    monkeypatch.setattr(socket.socket, "connect_ex", deny_network)
    monkeypatch.setattr(socket, "getaddrinfo", deny_network)
    bundle = load_glossary_assets()
    names = {item.entity_id: item.display_name for item in bundle.display_names}
    keys = {(row.entity_id, row.alias_key): row for row in bundle.candidates}

    assert len(names) == 42
    # 2026-12-08 把 91 条官方名/型号补进俗称表后，pilot 词表随之多了 20 个别名键。
    assert len(keys) == len(bundle.candidates) == 126
    assert len(bundle.legacy_missing_names) == 156
    assert "sg-225sp-breaker-spray-pray" not in bundle.legacy_missing_names
    # 补表后新增的 77 个装备 id 不在 pilot 词表里，legacy 待覆盖数由 154 增至 231。
    assert len(bundle.deferred_legacy_ids) == 231
    assert all(row.display_name == names[row.entity_id] for row in bundle.candidates)
    assert names["sg-225sp-breaker-spray-pray"] == "SG-225SP 千发百中“破裂者”"
    assert names["arc-12-blitzer"] == "ARC-12 雷霆"
    assert keys["arc-12-blitzer", "电喷"].strength == "strong"
    assert keys["sg-225sp-breaker-spray-pray", "鸟喷"].strength == "strong"
    assert keys["front:terminids", "东线"].strength == "weak"
    assert keys["rl-77-airburst-rocket-launcher", "空爆"].strength == "weak"
    assert keys["rl-77-airburst-rocket-launcher", "rl77"].strength == "strong"
    assert keys["rl-77-airburst-rocket-launcher", "rl-77"].strength == "strong"
    assert keys["sg-225ie-breaker-incendiary", "火喷"].strength == "strong"
    assert keys["b-1-supply-pack", "补包"].strength == "strong"
    assert "高铁" in keys["m-103-supply-frv", "餐车"].exclusion_clues
    assert "天文" in keys["las-99-quasar-cannon", "类星体"].exclusion_clues
    assert keys["enemy:bile titan", "泰坦"].strength == "strong"
    assert ("hd2", "sg-225ie-breaker-incendiary", "火连喷") in bundle.removed
    assert all(row.alias != "火连喷" for row in bundle.candidates)


def test_normalization_retains_model_and_segment_boundaries():
    assert normalize_alias_key("　ＲＬ－７７，ＥＸ　") == "rl-77,ex"
    assert normalize_alias_key("RL77") == "rl77"
    assert normalize_alias_key("SG 225SP") == "sg 225sp"


def test_enabled_missing_name_fails_instead_of_dropping_candidate(bundle_dir):
    def remove_name(data):
        data["entries"] = [row for row in data["entries"] if row["entity_id"] != "arc-12-blitzer"]

    edit_json(bundle_dir / NAMES_ASSET, remove_name)
    with pytest.raises(GlossaryAssetError, match="enabled entities missing local display names: arc-12-blitzer"):
        load_glossary_assets(bundle_dir)


@pytest.mark.parametrize(("key", "value", "message"), [
    ("strength", "medium", "invalid evidence strength"),
    ("context_clues", "AP3", "expected a bounded array"),
    ("context_clues", ["ＡＰ３", "AP3"], "duplicate normalized text"),
    ("context_clues", ["  "], "expected nonempty"),
    ("context_clues", ["喷漆"], "conflicting context and exclusion"),
    ("examples", {"positive": [], "negative": ["柴油机电喷故障"]}, "expected positive and negative"),
])
def test_bad_alias_schema_is_rejected(bundle_dir, key, value, message):
    edit_json(bundle_dir / CHAT_ASSET, lambda data: data["entries"][0]["aliases"][0].update({key: value}))
    with pytest.raises(GlossaryAssetError, match=message):
        load_glossary_assets(bundle_dir)


def test_entity_scoped_removal_applies_after_equivalence_and_overlays(bundle_dir):
    withdrawn = "sg-225ie-breaker-incendiary"

    def add_equipment_equivalence(data):
        # A reviewed overlay must never revive the explicitly withdrawn alias.
        data["entries"][0]["aliases"].append({
            "text": "火连喷", "strength": "weak", "context_clues": [], "exclusion_clues": [],
        })
        overlay_alias = {
            "text": "火连喷", "strength": "weak", "context_clues": [], "exclusion_clues": [],
        }
        equivalent_ids = [{
            "entity_id": f"dionatha:{withdrawn}",
            "source": "https://example.test/catalog",
            "source_version": "fixture-v1",
        }]
        existing = next(
            (row for row in data["entries"] if row["entity_id"] == withdrawn),
            None,
        )
        if existing is not None:
            existing["equivalent_ids"] = equivalent_ids
            existing["aliases"] = [*existing.get("aliases", []), overlay_alias]
            return
        data["entries"].append({
            "game_id": "hd2", "kind": "equipment", "entity_id": withdrawn,
            "review_state": "approved", "display_name": "SG-225IE 高燃“破裂者”",
            "source": "https://example.test/catalog",
            "equivalent_ids": equivalent_ids,
            "aliases": [overlay_alias],
        })

    edit_json(bundle_dir / CHAT_ASSET, add_equipment_equivalence)

    def add_legacy_alternate(data):
        canonical = next(row for row in data["entries"] if row["equipmentId"] == withdrawn)
        canonical.pop("removedAliases")
        data["entries"].append({
            "equipmentId": f"dionatha:{withdrawn}",
            "aliases": [],
            "removedAliases": ["火连喷"],
        })

    edit_json(bundle_dir / LEGACY_ASSET, add_legacy_alternate)
    matches = {
        row.entity_id for row in load_glossary_assets(bundle_dir).candidates if row.alias_key == "火连喷"
    }
    assert matches == {"arc-12-blitzer"}


def test_shared_alias_remains_multi_entity():
    rows = [row for row in load_glossary_assets().candidates if row.alias_key == "坦克"]
    assert len(rows) == len({row.entity_id for row in rows}) == 5
    assert {row.kind for row in rows} == {"enemy", "vehicle"}
