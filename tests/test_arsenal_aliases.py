from __future__ import annotations

from atri_qq_bot.helldivers.clients.arsenal_client import (
    ArsenalClient,
    _merge_alias_maps,
    load_local_alias_preferred_kinds,
    load_local_alias_preferences,
    load_local_alias_removals,
    load_local_aliases,
    load_local_descriptions,
)


def test_local_aliases_cover_common_hd2_nicknames() -> None:
    aliases = load_local_aliases()

    assert "空爆" in aliases["rl-77-airburst-rocket-launcher"]
    assert "空爆火箭筒" in aliases["rl-77-airburst-rocket-launcher"]
    assert "飞鹰空爆" in aliases["eagle-cluster-bomb"]
    assert "飞鹰集束" in aliases["eagle-cluster-bomb"]
    assert "飞鹰500" in aliases["eagle-500kg-bomb"]
    assert "补包" in aliases["b-1-supply-pack"]
    assert "传包" in aliases["lift-182-warp-pack"]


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


def test_empty_local_alias_entry_clears_upstream_name() -> None:
    merged = _merge_alias_maps(
        {"cqc-20-breaching-hammer": ["大锤"]},
        {"cqc-20-breaching-hammer": []},
    )

    assert merged["cqc-20-breaching-hammer"] == []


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


def test_new_dionatha_item_gets_local_chinese_name_and_alias() -> None:
    client = object.__new__(ArsenalClient)
    client._dionatha_items = [
        {
            "id": "dionatha:ar-11-arbitrator",
            "nameZh": "",
            "nameEn": "AR-11 Arbitrator",
            "productKind": "primary-weapon",
            "_collection": "weapons",
            "slug": "ar-11-arbitrator",
        }
    ]
    client._enemies = []
    catalog = {"meta": {"dataVersion": "test"}, "items": []}
    upstream = {"entries": []}

    candidate = client._primary_candidate(catalog, upstream)

    result = candidate.search("仲裁者")[0]
    assert result["id"] == "dionatha:ar-11-arbitrator"
    assert result["nameZh"] == "AR-11 仲裁者"
    assert "仲裁者" in candidate.aliases_for(result["id"])
    assert candidate.search("AR11")[0]["id"] == "dionatha:ar-11-arbitrator"


def test_new_scope_and_event_aliases_are_reviewed() -> None:
    aliases = load_local_aliases()

    assert "尖峰" in aliases["amw-20-apex"]
    assert "Apex" in aliases["amw-20-apex"]
    assert "制导手枪" in aliases["p-33-missile-pistol"]
    assert "风暴漩涡" in aliases["td-110-maelstrom"]
    assert "装甲飞鹰坦克" not in aliases["td-110-maelstrom"]
    assert "炮手FRV" in aliases["m-102-gunner-frv"]
    assert "飞鹰毒气" in aliases["eagle-gas-airstrike"]
    assert "解放者传承" in aliases["ar-23l-liberator-legacy"]


def test_wiki_strategem_gaps_are_covered() -> None:
    aliases = load_local_aliases()

    assert "实弹狗" in aliases["ax-ar-23-guard-dog"]
    assert "电狗" in aliases["ax-arc-3-k-9"]
    assert "毒狗" in aliases["ax-tx-13-dog-breath"]
    assert "磁小轨" in aliases["rs-422-railgun"]
    assert "彩纸秀" in aliases["orbital-confetti"]
    assert "定向护盾" in aliases["sh-51-directional-shield"]


def test_reviewed_fire_rate_and_diligence_aliases() -> None:
    aliases = load_local_aliases()

    assert "电喷" in aliases["arc-12-blitzer"]
    assert "小勤勉" in aliases["r-63-diligence"]
    assert "大勤勉" in aliases["r-63cs-diligence-counter-sniper"]
    assert "副手喷" in aliases["sg-22-bushwhacker"]
    assert "三眼喷" in aliases["sg-22-bushwhacker"]
    assert "火喷" in aliases["sg-225ie-breaker-incendiary"]
    assert "火连喷" not in aliases["sg-225ie-breaker-incendiary"]
    assert "鸟喷" in aliases["sg-225sp-breaker-spray-pray"]
    assert "离子喷" in aliases["sg-8p-punisher-plasma"]


def test_local_alias_removals_clear_upstream_only() -> None:
    removals = load_local_alias_removals()

    assert removals["sg-225ie-breaker-incendiary"] == ["火连喷"]

    client = object.__new__(ArsenalClient)
    client._dionatha_items = []
    client._enemies = []
    catalog = {
        "meta": {"dataVersion": "test"},
        "items": [
            {
                "id": "sg-225ie-breaker-incendiary",
                "nameZh": "高燃“破裂者”",
                "nameEn": "SG-225IE Breaker Incendiary",
                "productKind": "primary-weapon",
            }
        ],
    }
    upstream = {
        "entries": [
            {
                "equipmentId": "sg-225ie-breaker-incendiary",
                "aliases": ["火喷", "火连喷"],
            }
        ]
    }

    candidate = client._primary_candidate(catalog, upstream)

    # 2026-12-08 起该条目还收有官方名与型号（wiki 核对），排除项只负责清掉上游名。
    assert candidate._aliases["sg-225ie-breaker-incendiary"] == [
        "火喷",
        "高燃“破裂者”",
        "SG-225IE 高燃“破裂者”",
        "SG-225IE",
    ]
    assert candidate.search("火连喷") == []


def test_turret_and_vehicle_player_slang_is_indexed() -> None:
    aliases = load_local_aliases()

    assert "机枪炮塔" in aliases["a-mg-43-machine-gun-sentry"]
    assert "加特林炮塔" in aliases["a-g-16-gatling-sentry"]
    assert "机炮炮塔" in aliases["a-ac-8-autocannon-sentry"]
    assert "喷火炮塔" in aliases["a-flam-40-flame-sentry"]
    assert "火炮塔" in aliases["a-flam-40-flame-sentry"]
    assert "激光炮塔" in aliases["a-las-98-laser-sentry"]
    assert "餐车" in aliases["m-103-supply-frv"]
    assert "喷火车" in aliases["m-104-incinerator-frv"]
    assert "背包加特林" in aliases["m-1000-maxigun"]
    assert "重装加特林" in aliases["m-1000-maxigun"]
    assert "次抛机枪" in aliases["mgx-42-bullet-storm"]
    assert "抹茶吹风机" in aliases["tx-41-sterilizer"]
    assert "抹茶发射器" in aliases["tx-41-sterilizer"]


def test_ultimatum_and_leveller_slang_is_indexed() -> None:
    aliases = load_local_aliases()

    assert "核手" in aliases["gp-20-ultimatum"]
    assert "通牒" in aliases["gp-20-ultimatum"]
    assert "核次抛" in aliases["eat-411-leveller"]
    assert "大通牒" in aliases["eat-411-leveller"]
    assert "火车" not in aliases["m-104-incinerator-frv"]
    assert "喷火车" in aliases["m-104-incinerator-frv"]


def test_defoliation_tool_chainsaw_slang_is_indexed() -> None:
    aliases = load_local_aliases()

    assert "电锯" in aliases["cqc-9-defoliation-tool"]
    assert "链锯剑" in aliases["cqc-9-defoliation-tool"]


def test_ambiguous_aliases_are_removed_and_requested_ones_added() -> None:
    aliases = load_local_aliases()

    assert "飞鹰" not in aliases["eagle-airstrike"]
    assert "轨爆" not in aliases["orbital-airburst-strike"]
    assert "激光炮" not in aliases["orbital-laser"]
    assert "轨道火墙" not in aliases["orbital-napalm-barrage"]
    assert "轨道步行" not in aliases["orbital-walking-barrage"]
    assert "筒子" not in aliases["eat-17-expendable-anti-tank"]
    assert "火筒" not in aliases["flam-40-flamethrower"]
    assert "大机枪" not in aliases["m-105-stalwart"]

    assert "emp" in aliases["orbital-ems-strike"]
    assert "火次抛" in aliases["eat-700-expendable-napalm"]
    assert "中国湖" in aliases["gl-15-evictor"]
    assert "飞鹰毒" in aliases["eagle-gas-airstrike"]


def test_new_equipment_has_local_chinese_card_descriptions() -> None:
    descriptions = load_local_descriptions()

    assert "下挂霰弹枪" in descriptions["ar-11-arbitrator"]
    assert "燃烧区域" in descriptions["g-8-immolation"]
    assert "履带" in descriptions["td-110-maelstrom"]
    assert "20 毫米" in descriptions["amw-20-apex"]


def test_dionatha_card_type_and_acquisition_are_localized() -> None:
    weapon = ArsenalClient._dionatha_to_item(
        "weapons",
        {
            "name": "AR-11 Arbitrator",
            "slug": "ar-11-arbitrator",
            "category": "primary",
            "subcategory": "assault_rifle",
            "source": {
                "type": "warbond",
                "page": 1,
                "warbondId": "ironclad-democracy",
                "cost": {"currency": "medals", "amount": 35},
            },
        },
        "test",
        {},
    )
    assert weapon is not None
    assert weapon["productKind"] == "primary-weapon"
    assert weapon["weaponType"] == "突击步枪"
    assert weapon["acquisition"] == {
        "kind": "warbond",
        "page": 1,
        "itemMedals": 35,
        "warbondId": "ironclad-democracy",
    }

    vehicle = ArsenalClient._dionatha_to_item(
        "stratagems",
        {
            "name": "TD-110 Maelstrom",
            "slug": "td-110-maelstrom",
            "kind": "vehicle",
            "source": {"type": "event"},
        },
        "test",
        {},
    )
    assert vehicle is not None
    assert vehicle["productKind"] == "vehicle"
    assert vehicle["weaponType"] == "载具"
    assert vehicle["acquisition"]["kind"] == "event"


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


def test_enemy_alias_ids_are_scoped_and_populated() -> None:
    aliases = load_local_aliases()

    enemy_aliases = {
        key: value for key, value in aliases.items() if key.startswith("enemy:")
    }

    assert len(enemy_aliases) >= 60
    for key, values in enemy_aliases.items():
        assert key.count(":") == 1
        assert values
        assert all(value.strip() for value in values)
        assert len(values) == len(set(values))


def test_enemy_alias_covers_common_callouts() -> None:
    aliases = load_local_aliases()

    assert "泰坦" in aliases["enemy:bile titan"]
    assert "黑牛" in aliases["enemy:charger"]
    assert "白牛" in aliases["enemy:charger behemoth"]
    assert "跳虫" in aliases["enemy:hunter"]
    assert "炮艇" in aliases["enemy:gunship"]
    assert "AT-AT" in aliases["enemy:factory strider"]
    assert "电锯人" in aliases["enemy:berserker"]
    assert "僵尸" in aliases["enemy:voteless"]
    assert "探机" in aliases["enemy:watcher"]


def test_enemy_alias_multi_target_nicknames_are_reviewed() -> None:
    aliases = load_local_aliases()
    owners: dict[str, set[str]] = {}
    for key, values in aliases.items():
        if not key.startswith("enemy:"):
            continue
        for value in values:
            owners.setdefault(value, set()).add(key)

    shared = {value for value, keys in owners.items() if len(keys) > 1}

    assert shared == {
        "指挥官",
        "牛牛",
        "坦克",
        "无畏",
        "双足",
        "小兵",
        "探机",
        "小探机",
        "妙脆角",
    }


def test_enemy_alias_overlap_with_equipment_is_resolved() -> None:
    aliases = load_local_aliases()

    assert "大锤" not in aliases["cqc-20-breaching-hammer"]
    assert "大锤" in aliases["enemy:crusher"]


def test_bare_tank_alias_belongs_to_player_vehicles() -> None:
    aliases = load_local_aliases()

    assert "坦克" in aliases["td-110-maelstrom"]
    assert "坦克" in aliases["td-220-bastion-mk-xvi"]
    assert load_local_alias_preferred_kinds()["坦克"] == "equipment"


def test_bare_tank_query_returns_player_vehicles_only() -> None:
    client = object.__new__(ArsenalClient)
    client._preferred = {}
    client._preferred_kinds = load_local_alias_preferred_kinds()

    enemies = [
        {"id": "enemy:annihilator tank", "productKind": "enemy"},
        {"id": "enemy:barrager tank", "productKind": "enemy"},
        {"id": "enemy:shredder tank", "productKind": "enemy"},
    ]
    vehicles = [
        {"id": "td-110-maelstrom", "productKind": "stratagem"},
        {"id": "td-220-bastion-mk-xvi", "productKind": "stratagem"},
    ]
    client._index = {"坦克": enemies + vehicles}

    found = client.search("坦克")

    assert [item["id"] for item in found] == [
        "td-110-maelstrom",
        "td-220-bastion-mk-xvi",
    ]


def test_alias_preferences_cover_shared_enemy_nicknames() -> None:
    preferred = load_local_alias_preferences()

    assert preferred["指挥官"] == "enemy:alpha commander"
    assert preferred["牛牛"] == "enemy:charger behemoth"
    assert preferred["双足"] == "enemy:reinforced scout strider"


def test_shared_enemy_nickname_prefers_reviewed_unit() -> None:
    client = object.__new__(ArsenalClient)
    client._preferred = load_local_alias_preferences()

    brood = {"id": "enemy:brood commander", "nameZh": "虫族指挥官"}
    alpha = {"id": "enemy:alpha commander", "nameZh": "阿尔法指挥官"}
    charger = {"id": "enemy:charger", "nameZh": "强袭虫"}
    behemoth = {"id": "enemy:charger behemoth", "nameZh": "巨兽级强袭虫"}
    scout = {"id": "enemy:scout strider", "nameZh": "侦察纵步者"}
    reinforced = {"id": "enemy:reinforced scout strider", "nameZh": "强化侦察纵步者"}
    client._index = {
        "指挥官": [brood, alpha],
        "牛牛": [charger, behemoth],
        "双足": [scout, reinforced],
    }

    assert client.search("指挥官")[0]["id"] == "enemy:alpha commander"
    assert client.search("牛牛")[0]["id"] == "enemy:charger behemoth"
    assert client.search("双足")[0]["id"] == "enemy:reinforced scout strider"


def test_resolve_exact_name_accepts_names_but_rejects_ambiguity() -> None:
    from atri_qq_bot.helldivers.clients.arsenal_client import normalize_query

    client = object.__new__(ArsenalClient)
    item = {
        "id": "sg-225sp-breaker-spray-pray",
        "nameZh": "SG-225SP 千发百中“破裂者”",
        "nameEn": "SG-225SP Breaker Spray&Pray",
        "alternateNames": ["Breaker Spray&Pray"],
    }
    other = {"id": "sg-225ie-breaker-incendiary", "nameZh": "SG-225IE 高燃破裂者"}
    client._aliases = {"sg-225sp-breaker-spray-pray": ["鸟喷"]}
    client._index = {
        normalize_query("SG-225SP 千发百中“破裂者”"): [item],
        normalize_query("Breaker Spray&Pray"): [item],
        normalize_query("鸟喷"): [item],
        normalize_query("破裂者"): [item, other],
    }

    assert client.resolve_exact_name("鸟喷") is item
    assert client.resolve_exact_name("SG-225SP 千发百中“破裂者”") is item
    assert client.resolve_exact_name("breaker spray&pray") is item
    assert client.resolve_exact_name("破裂者") is None
    assert client.resolve_exact_name("鸟喷走东线") is None
