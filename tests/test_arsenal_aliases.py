from __future__ import annotations

from atri_qq_bot.helldivers.clients.arsenal_client import (
    ArsenalClient,
    _merge_alias_maps,
    load_local_aliases,
)


def test_local_aliases_cover_common_hd2_nicknames() -> None:
    aliases = load_local_aliases()

    assert "空爆" in aliases["rl-77-airburst-rocket-launcher"]
    assert "空爆火箭筒" in aliases["rl-77-airburst-rocket-launcher"]
    assert "飞鹰空爆" in aliases["eagle-cluster-bomb"]
    assert "飞鹰集束" in aliases["eagle-cluster-bomb"]
    assert "飞鹰500" in aliases["eagle-500kg-bomb"]


def test_poison_mine_and_gas_grenade_aliases_are_split() -> None:
    aliases = load_local_aliases()

    assert "毒雷" in aliases["g-4-gas"]
    assert "毒雷" not in aliases["md-8-gas-mines"]


def test_local_aliases_merge_without_losing_upstream_names() -> None:
    merged = _merge_alias_maps(
        {"rl-77-airburst-rocket-launcher": ["上游别名"]},
        {"rl-77-airburst-rocket-launcher": ["空爆", "空爆火箭筒"]},
    )

    assert merged["rl-77-airburst-rocket-launcher"] == [
        "上游别名",
        "空爆",
        "空爆火箭筒",
    ]


def test_primary_candidate_merges_upstream_and_local_aliases() -> None:
    client = object.__new__(ArsenalClient)
    client._dionatha_items = []
    client._enemies = []
    catalog = {
        "meta": {"dataVersion": "test"},
        "items": [
            {
                "id": "rl-77-airburst-rocket-launcher",
                "nameZh": "空爆火箭弹发射器",
                "nameEn": "RL-77 Airburst Rocket Launcher",
                "productKind": "support-weapon",
            }
        ],
    }
    upstream = {
        "entries": [
            {
                "equipmentId": "rl-77-airburst-rocket-launcher",
                "aliases": ["上游别名"],
            }
        ]
    }

    candidate = client._primary_candidate(catalog, upstream)

    assert candidate._aliases["rl-77-airburst-rocket-launcher"] == [
        "上游别名",
        "空爆",
        "空爆火箭筒",
        "空爆筒",
        "空爆筒子",
        "空爆火箭弹",
        "空爆枪",
        "RL77",
    ]
    assert candidate.search("空爆火箭筒")[0]["id"] == "rl-77-airburst-rocket-launcher"


def test_alias_search_returns_the_weapon_and_not_the_eagle() -> None:
    client = object.__new__(ArsenalClient)
    client._index = {}
    items = {
        "rl-77-airburst-rocket-launcher": "空爆火箭弹发射器",
        "eagle-cluster-bomb": "“飞鹰”集束炸弹",
        "eagle-airstrike": "“飞鹰”空袭",
    }
    aliases = load_local_aliases()
    for item_id, name in items.items():
        item = {"id": item_id, "nameZh": name}
        for alias in aliases[item_id]:
            client._index.setdefault(alias, []).append(item)

    assert client.search("空爆火箭筒")[0]["id"] == "rl-77-airburst-rocket-launcher"
    assert client.search("飞鹰空爆")[0]["id"] == "eagle-cluster-bomb"
    assert client.search("飞鹰空袭")[0]["id"] == "eagle-airstrike"
