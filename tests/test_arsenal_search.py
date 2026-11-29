from __future__ import annotations

from atri_qq_bot.helldivers.clients.arsenal_client import ArsenalClient


def _client_with(names: list[str]) -> ArsenalClient:
    client = object.__new__(ArsenalClient)
    client._index = {}
    for index, name in enumerate(names):
        item = {"id": str(index), "nameZh": name}
        client._index[name] = [item]
    return client


def test_arsenal_search_accepts_two_character_middle_shortening() -> None:
    client = _client_with(["单兵导弹发射井"])

    results = client.search("单兵导弹井")

    assert [item["nameZh"] for item in results] == ["单兵导弹发射井"]


def test_arsenal_search_accepts_missing_name_head_or_tail() -> None:
    client = _client_with(["单兵导弹发射井"])

    assert [item["nameZh"] for item in client.search("导弹发射井")] == [
        "单兵导弹发射井"
    ]
    assert [item["nameZh"] for item in client.search("单兵导弹")] == [
        "单兵导弹发射井"
    ]


def test_arsenal_search_does_not_fuzzy_match_unrelated_names() -> None:
    client = _client_with(["单兵导弹发射井"])

    assert client.search("单兵火箭井") == []


def test_resolve_alias_only_accepts_unambiguous_exact_match() -> None:
    client = _client_with(["RL-77 空爆火箭弹发射器"])
    alias_item = {"id": "rl-77", "nameZh": "RL-77 空爆火箭弹发射器"}
    client._index["rl77"] = [alias_item]

    assert client.resolve_alias("RL-77") == alias_item
    assert client.resolve_alias("空爆火箭") is None


def test_resolve_alias_rejects_ambiguous_names() -> None:
    client = _client_with([])
    client._index["武斗"] = [
        {"id": "enemy:warrior", "nameZh": "武斗虫"},
        {"id": "enemy:alpha", "nameZh": "武斗虫 Alpha"},
    ]

    assert client.resolve_alias("武斗") is None


def test_has_local_alias_checks_reviewed_overlay() -> None:
    client = _client_with([])

    assert client.has_local_alias("RL77") is True
    assert client.has_local_alias("完全不存在的词") is False
