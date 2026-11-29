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
