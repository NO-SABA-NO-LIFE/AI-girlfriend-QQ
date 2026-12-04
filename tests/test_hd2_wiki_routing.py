"""get_wiki_message 中文优先 / 英文兜底路由的单元测试。

不发真实网络请求：用 FakeWiki 替身模拟 WikiClient 的 direct/search/pick，
并通过 object.__new__ 跳过 HelldiversService 的重构造，只装配 wiki 相关属性。
异步用例统一用 asyncio.run 包裹（本项目无 pytest-asyncio）。
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from typing import Any

import pytest

from atri_qq_bot.helldivers import services
from atri_qq_bot.helldivers.bridge import HelldiversBridge
from atri_qq_bot.helldivers.clients.arsenal_client import ArsenalClient
from atri_qq_bot.helldivers.config import HelldiversConfig
from atri_qq_bot.helldivers.services import HelldiversService


class FakeWiki:
    """WikiClient 替身：按预设脚本返回 direct 页 / 搜索结果 / 最佳标题。"""

    def __init__(
        self,
        *,
        base: str = "https://helldivers.wiki.gg",
        direct: dict[str, Any] | None = None,
        results: list[dict[str, Any]] | None = None,
        best: str | None = None,
        raise_on: str | None = None,
    ) -> None:
        self.base = base.rstrip("/")
        self._direct = direct
        self._results = results or []
        self._best = best
        self._raise_on = raise_on
        self.page_calls: list[str] = []
        self.search_calls: list[str] = []

    def page_url(self, title: str) -> str:
        return f"{self.base}/wiki/{title.replace(' ', '_')}"

    def search_url(self, query: str) -> str:
        return f"{self.base}/index.php?search={query}"

    async def get_page_summary(
        self, title: str, *, full: bool = False
    ) -> dict[str, Any] | None:
        self.page_calls.append(title)
        if self._raise_on == "page":
            raise OSError("boom page")
        if self._direct is not None and title == self._direct.get("title"):
            return self._direct
        return None

    async def search(
        self, query: str, limit: int | None = None
    ) -> list[dict[str, Any]]:
        self.search_calls.append(query)
        if self._raise_on == "search":
            raise OSError("boom search")
        return self._results

    def pick_best_title(
        self, query: str, results: list[dict[str, Any]]
    ) -> str | None:
        if self._raise_on == "pick":
            raise OSError("boom pick")
        return self._best


class FakeArsenal:
    """ArsenalClient 替身：只返回一个已解析的官方中文名。"""

    available = True

    def __init__(
        self,
        canonical: str = "RL-77 空爆火箭弹发射器",
        name_en: str = "RL-77 Airburst Rocket Launcher",
        item_id: str = "rl-77-airburst-rocket-launcher",
    ) -> None:
        self.canonical = canonical
        self.name_en = name_en
        self.item_id = item_id

    def has_local_alias(self, query: str) -> bool:
        return True

    def resolve_alias(self, query: str) -> dict[str, Any] | None:
        return {
            "id": self.item_id,
            "nameZh": self.canonical,
            "nameEn": self.name_en,
        }


def _page(title: str, extract: str, url: str | None = None) -> dict[str, Any]:
    return {"title": title, "extract": extract, "url": url, "pageid": 1}


def _make_service(
    *,
    wiki_client: Any,
    wiki_zh_client: Any,
    arsenal_client: Any = None,
) -> HelldiversService:
    # translate_wiki=False：英文流程也不触发真实机翻，聚焦路由而非翻译。
    svc = object.__new__(HelldiversService)
    svc.enable_wiki = True
    svc.translate_wiki = False
    svc.wiki_client = wiki_client
    svc.wiki_zh_client = wiki_zh_client
    svc.arsenal_client = arsenal_client
    return svc


def _run(coro: Any) -> str:
    return asyncio.run(coro)


def _merged_alias_arsenal(
    tmp_path: Path, *additional_items: dict[str, Any], name: str = "高燃破裂者",
) -> ArsenalClient:
    arsenal = ArsenalClient(tmp_path)
    arsenal._items = [
        {
            "id": "primary-breaker",
            "slug": "incendiary-breaker",
            "productKind": "weapons",
            "nameZh": name,
            "alternateNames": ["火连喷"],
        },
        *additional_items,
    ]
    arsenal._dionatha_items = [{
        "id": "dionatha:sg-225ie-breaker-incendiary",
        "slug": "incendiary-breaker",
        "productKind": "weapons",
    }]
    arsenal._aliases = {}
    arsenal._build_index()
    return arsenal


# ---------------------------------------------------------------------------
# 本地俗称解析
# ---------------------------------------------------------------------------


def test_alias_resolves_to_official_title_before_zh_lookup() -> None:
    zh = FakeWiki(
        base="https://helldivers.wiki.gg/zh",
        direct=_page("RL-77 空爆火箭弹发射器", "空爆火箭弹发射器正文。"),
    )
    en = FakeWiki()
    svc = _make_service(
        wiki_client=en,
        wiki_zh_client=zh,
        arsenal_client=FakeArsenal("RL-77 空爆火箭弹发射器"),
    )

    msg = _run(svc.get_wiki_message("RL77"))

    assert "空爆火箭弹发射器正文" in msg
    assert "已按俗称解析为" in msg
    # 只查官方标题，不再拿 RL77 去撞搜索
    assert zh.page_calls == ["RL-77 空爆火箭弹发射器"]
    assert zh.search_calls == []
    assert en.page_calls == []


def test_alias_falls_back_to_raw_query_when_official_title_misses() -> None:
    # 官方标题查不到时，保留用户原词继续查，避免俗称支持反而降低命中率。
    zh = FakeWiki(
        base="https://helldivers.wiki.gg/zh",
        direct=_page("空爆", "原名命中的正文。"),
    )
    en = FakeWiki()
    svc = _make_service(
        wiki_client=en,
        wiki_zh_client=zh,
        arsenal_client=FakeArsenal("RL-77 空爆火箭弹发射器"),
    )

    msg = _run(svc.get_wiki_message("空爆"))

    assert "原名命中的正文" in msg
    assert zh.page_calls == [
        "RL-77 空爆火箭弹发射器",
        "RL-77 Airburst Rocket Launcher",
        "空爆",
    ]


# ---------------------------------------------------------------------------
# 中文优先
# ---------------------------------------------------------------------------


def test_zh_direct_hit_uses_chinese_client_only() -> None:
    zh = FakeWiki(
        base="https://helldivers.wiki.gg/zh",
        direct=_page(
            "磁轨炮",
            "磁轨炮是一种充能式支援武器。",
            "https://helldivers.wiki.gg/zh/wiki/RS-422_磁轨炮",
        ),
    )
    en = FakeWiki()
    svc = _make_service(wiki_client=en, wiki_zh_client=zh)

    msg = _run(svc.get_wiki_message("磁轨炮"))

    assert "📖 Wiki | 磁轨炮" in msg
    assert "磁轨炮是一种充能式支援武器" in msg
    assert "/zh/" in msg
    # 中文 direct 命中后，英文站完全不被触碰
    assert en.page_calls == []
    assert en.search_calls == []


def test_zh_search_pick_returns_summary_without_english() -> None:
    zh = FakeWiki(
        base="https://helldivers.wiki.gg/zh",
        results=[{"title": "RS-422 磁轨炮", "snippet": "充能武器", "pageid": 1}],
        best="RS-422 磁轨炮",
        direct=_page("RS-422 磁轨炮", "磁轨炮正文。"),
    )
    en = FakeWiki()
    svc = _make_service(wiki_client=en, wiki_zh_client=zh)

    msg = _run(svc.get_wiki_message("磁轨炮"))

    assert "RS-422 磁轨炮" in msg
    assert "磁轨炮正文" in msg
    assert en.search_calls == []
    assert en.page_calls == []


def test_zh_candidate_list_does_not_fall_back() -> None:
    # 有候选但低置信（best=None）：展示中文列表，不回退英文站
    zh = FakeWiki(
        results=[{"title": "某个中文词条", "snippet": "摘要片段", "pageid": 1}]
    )
    en = FakeWiki()
    svc = _make_service(wiki_client=en, wiki_zh_client=zh)

    msg = _run(svc.get_wiki_message("某个词"))

    assert "Wiki 搜索" in msg
    assert "某个中文词条" in msg
    assert en.search_calls == []


# ---------------------------------------------------------------------------
# 英文兜底
# ---------------------------------------------------------------------------


def test_zh_empty_falls_back_to_english_client() -> None:
    # 中文站无 direct、无结果 → empty
    zh = FakeWiki(base="https://helldivers.wiki.gg/zh")
    en = FakeWiki(
        direct=_page(
            "rs-422 railgun",
            "english body",
            "https://helldivers.wiki.gg/wiki/RS-422_Railgun",
        )
    )
    svc = _make_service(wiki_client=en, wiki_zh_client=zh)

    msg = _run(svc.get_wiki_message("磁轨炮"))

    # 中文站确实被检索过
    assert zh.search_calls == ["磁轨炮"]
    # 英文流程：词表把“磁轨炮”转成 rs-422 railgun 并命中
    assert "rs-422 railgun" in msg
    assert "english body" in msg
    assert en.page_calls  # 英文站被调用


def test_zh_client_exception_falls_back_to_english() -> None:
    zh = FakeWiki(raise_on="page")
    en = FakeWiki(direct=_page("rs-422 railgun", "english body"))
    svc = _make_service(wiki_client=en, wiki_zh_client=zh)

    msg = _run(svc.get_wiki_message("磁轨炮"))

    assert "rs-422 railgun" in msg
    assert "english body" in msg


def test_zh_empty_and_glossary_miss_returns_hint() -> None:
    # 中文站无命中，且词表也没有“胆汁泰坦”，提示改用英文
    zh = FakeWiki()
    en = FakeWiki()
    svc = _make_service(wiki_client=en, wiki_zh_client=zh)

    msg = _run(svc.get_wiki_message("胆汁泰坦"))

    assert "未在官方译名词表中找到" in msg
    assert "胆汁泰坦" in msg


def test_zh_query_without_zh_client_uses_english_directly() -> None:
    en = FakeWiki(direct=_page("rs-422 railgun", "english body"))
    svc = _make_service(wiki_client=en, wiki_zh_client=None)

    msg = _run(svc.get_wiki_message("磁轨炮"))

    assert "rs-422 railgun" in msg
    assert "english body" in msg


# ---------------------------------------------------------------------------
# 英文查询与开关
# ---------------------------------------------------------------------------


def test_english_query_skips_chinese_client() -> None:
    zh = FakeWiki()
    en = FakeWiki(direct=_page("railgun", "english body"))
    svc = _make_service(wiki_client=en, wiki_zh_client=zh)

    msg = _run(svc.get_wiki_message("railgun"))

    assert "railgun" in msg
    assert "english body" in msg
    # 非 CJK 查询不碰中文站
    assert zh.page_calls == []
    assert zh.search_calls == []


def test_disabled_wiki_and_missing_client_are_guarded() -> None:
    svc = _make_service(wiki_client=FakeWiki(), wiki_zh_client=FakeWiki())
    svc.enable_wiki = False
    assert "关闭" in _run(svc.get_wiki_message("磁轨炮"))

    svc2 = _make_service(wiki_client=None, wiki_zh_client=None)
    assert "未初始化" in _run(svc2.get_wiki_message("磁轨炮"))


def test_blank_query_returns_usage() -> None:
    svc = _make_service(wiki_client=FakeWiki(), wiki_zh_client=FakeWiki())
    assert "Wiki 查询用法" in _run(svc.get_wiki_message("   "))


def test_removed_wiki_alias_guard_defaults_off(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("HD2_WIKI_SKIP_REMOVED_ALIASES", raising=False)
    assert HelldiversConfig.from_env(tmp_path).get("skip_removed_wiki_aliases") is False
    monkeypatch.setenv("HD2_WIKI_SKIP_REMOVED_ALIASES", "true")
    assert HelldiversConfig.from_env(tmp_path).get("skip_removed_wiki_aliases") is True


@pytest.mark.parametrize("args", [[" 火连喷　"], ["火连喷", "-f"], ["火连喷", "--full"]])
@pytest.mark.parametrize("merged_catalog", [False, True])
def test_removed_bare_alias_avoids_catalog_wiki_and_screenshot(
    args: list[str], merged_catalog: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    en = FakeWiki()
    zh = FakeWiki(results=[{"title": "无关结果"}])
    en.find_page = AsyncMock(return_value=None)
    zh.find_page = AsyncMock(return_value=None)
    if merged_catalog:
        arsenal = _merged_alias_arsenal(tmp_path)
        arsenal.ensure_loaded = AsyncMock()
        # Alternate source ID and an explicit entry keyed by its primary ID
        # cannot restore the withdrawn nickname on the merged entity.
        monkeypatch.setattr(services, "load_local_aliases", lambda: {"primary-breaker": ["火连喷"]})
    else:
        arsenal = SimpleNamespace(available=False, ensure_loaded=AsyncMock())
    svc = _make_service(wiki_client=en, wiki_zh_client=zh, arsenal_client=arsenal)
    svc.skip_removed_wiki_aliases = True
    bridge = object.__new__(HelldiversBridge)
    bridge.service = svc
    capture = AsyncMock()
    bridge.companion_playwright = SimpleNamespace(
        output_dir=tmp_path, capture_wiki_html=capture,
    )

    result = asyncio.run(bridge._cmd_wiki(args, ""))

    assert len(result) == 1
    assert result[0].kind == "text"
    assert "未找到相关词条" in result[0].content
    assert "无关结果" not in result[0].content
    assert "网页" not in result[0].content
    assert en.page_calls == en.search_calls == zh.page_calls == zh.search_calls == []
    en.find_page.assert_not_awaited()
    zh.find_page.assert_not_awaited()
    arsenal.ensure_loaded.assert_not_awaited()
    capture.assert_not_awaited()


@pytest.mark.parametrize("enabled, query", [
    (False, "火连喷"),
    (True, "火喷"),
    (True, "高燃破裂者 火连喷"),
    (True, "完全不认识的词"),
])
def test_guard_preserves_ordinary_lookup(enabled: bool, query: str) -> None:
    zh = FakeWiki(results=[{"title": "Wiki 结果"}])
    svc = _make_service(wiki_client=FakeWiki(), wiki_zh_client=zh)
    svc.skip_removed_wiki_aliases = enabled

    assert "Wiki 结果" in _run(svc.get_wiki_message(query))
    assert zh.page_calls == [query]
    assert zh.search_calls == [query]


@pytest.mark.parametrize("merged_catalog", [False, True])
def test_guard_preserves_same_alias_on_another_cached_item(
    tmp_path: Path, merged_catalog: bool,
) -> None:
    zh = FakeWiki(direct=_page("另一装备", "正确的装备正文"))
    svc = _make_service(wiki_client=FakeWiki(), wiki_zh_client=zh)
    svc.skip_removed_wiki_aliases = True
    replacement = {"id": "new-item", "nameZh": "另一装备", "alternateNames": ["火连喷"]}
    if merged_catalog:
        arsenal = _merged_alias_arsenal(tmp_path, replacement)
    else:
        arsenal = ArsenalClient(tmp_path)
        old = {"id": "dionatha:sg-225ie-breaker-incendiary", "nameZh": "高燃破裂者"}
        arsenal._index = {"火连喷": [old, replacement]}
        arsenal._items = [old, replacement]
    svc.arsenal_client = arsenal

    assert "正确的装备正文" in _run(svc.get_wiki_message("火连喷"))
    assert zh.page_calls == ["另一装备"]
    assert zh.search_calls == []


def test_guard_preserves_active_local_alias_before_catalog_is_loaded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(services, "load_local_aliases", lambda: {"new-item": ["火连喷"]})
    zh = FakeWiki(direct=_page("火连喷", "匹配的新词条"))
    svc = _make_service(wiki_client=FakeWiki(), wiki_zh_client=zh)
    svc.skip_removed_wiki_aliases = True

    assert "匹配的新词条" in _run(svc.get_wiki_message("火连喷"))
    assert zh.page_calls == ["火连喷"]


def test_guard_preserves_known_canonical_name(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        services, "load_local_names", lambda: {"sg-225ie-breaker-incendiary": "火连喷"},
    )
    zh = FakeWiki(direct=_page("火连喷", "同名正式词条"))
    svc = _make_service(wiki_client=FakeWiki(), wiki_zh_client=zh)
    svc.skip_removed_wiki_aliases = True

    assert "同名正式词条" in _run(svc.get_wiki_message("火连喷"))
    assert zh.page_calls == ["火连喷"]


def test_guard_preserves_exact_formal_name_on_the_merged_entity(tmp_path: Path) -> None:
    zh = FakeWiki(direct=_page("火连喷", "同名正式词条"))
    svc = _make_service(
        wiki_client=FakeWiki(), wiki_zh_client=zh,
        arsenal_client=_merged_alias_arsenal(tmp_path, name="火连喷"),
    )
    svc.skip_removed_wiki_aliases = True

    assert "同名正式词条" in _run(svc.get_wiki_message("火连喷"))
    assert zh.page_calls == ["火连喷"]


@pytest.mark.parametrize("screenshot", [False, True])
@pytest.mark.parametrize("canonical_name", ["火连喷", "高燃破裂者"])
def test_guard_checks_cold_disk_catalog_without_catalog_download(
    tmp_path: Path, screenshot: bool, canonical_name: str,
) -> None:
    (tmp_path / "primary_snapshot.json").write_text(json.dumps({
        "catalog": {"items": [{
            "id": "sg-225ie-breaker-incendiary",
            "nameZh": canonical_name,
            "alternateNames": ["火连喷"],
        }]},
        "aliases": {"entries": []},
    }), encoding="utf-8")
    arsenal = ArsenalClient(tmp_path)
    arsenal.ensure_loaded = AsyncMock(side_effect=AssertionError("unexpected catalog download"))
    arsenal.ensure_enemies = AsyncMock(side_effect=AssertionError("unexpected enemy download"))
    zh = FakeWiki(direct=_page("火连喷", "同名正式词条"))
    zh.base_url = zh.base
    zh.find_page = AsyncMock(return_value={"title": "火连喷"})
    zh.get_page_markup = AsyncMock(return_value={"text": "<p>同名正式词条</p>"})
    svc = _make_service(wiki_client=FakeWiki(), wiki_zh_client=zh, arsenal_client=arsenal)
    svc.skip_removed_wiki_aliases = True
    assert not arsenal.available

    if screenshot:
        html = _run(svc.build_wiki_page_html("火连喷"))
        if canonical_name == "火连喷":
            assert html and "同名正式词条" in html
            zh.find_page.assert_awaited_once_with("火连喷")
        else:
            assert html is None
            zh.find_page.assert_not_awaited()
    else:
        message = _run(svc.get_wiki_message("火连喷"))
        if canonical_name == "火连喷":
            assert "同名正式词条" in message
            assert zh.page_calls == ["火连喷"]
        else:
            assert "未找到相关词条" in message
            assert zh.page_calls == []
        assert zh.search_calls == []
    arsenal.ensure_loaded.assert_not_awaited()
    arsenal.ensure_enemies.assert_not_awaited()


def test_guard_respects_removal_table_updates(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(services, "load_local_alias_removals", dict)
    zh = FakeWiki(direct=_page("火连喷", "恢复的词条"))
    svc = _make_service(wiki_client=FakeWiki(), wiki_zh_client=zh)
    svc.skip_removed_wiki_aliases = True

    assert "恢复的词条" in _run(svc.get_wiki_message("火连喷"))
    assert zh.page_calls == ["火连喷"]


def test_alias_falls_back_to_english_title_when_zh_title_misses() -> None:
    # 中文名不是 Wiki 标题时（鸟喷这类俗称），继续用英文名找页面，
    # 不能直接拿俗称去撞搜索，最后吐一堆无关条目。
    zh = FakeWiki(base="https://helldivers.wiki.gg/zh")
    en = FakeWiki(
        direct=_page(
            "SG-225SP Breaker Spray&Pray",
            "Breaker Spray&Pray is a shotgun.",
        )
    )
    svc = _make_service(
        wiki_client=en,
        wiki_zh_client=zh,
        arsenal_client=FakeArsenal(
            "SG-225SP 千发百中“破裂者”",
            "SG-225SP Breaker Spray&Pray",
        ),
    )

    msg = _run(svc.get_wiki_message("鸟喷"))

    assert "shotgun" in msg
    assert zh.page_calls == [
        "SG-225SP 千发百中“破裂者”",
        "SG-225SP Breaker Spray&Pray",
    ]
    assert en.page_calls == ["SG-225SP Breaker Spray&Pray"]


def test_alias_prefers_reviewed_local_name_over_catalog_name(monkeypatch) -> None:
    # 目录 nameZh 是机器译名“弥漫与祷告的‘破裂者’”，Wiki 没有这个标题；
    # 审核过的本地名“SG-225SP 千发百中‘破裂者’”才对应中文页面。
    monkeypatch.setattr(
        services,
        "load_local_names",
        lambda: {"sg-225sp-breaker-spray-pray": "SG-225SP 千发百中“破裂者”"},
    )
    svc = _make_service(
        wiki_client=FakeWiki(),
        wiki_zh_client=FakeWiki(base="https://helldivers.wiki.gg/zh"),
        arsenal_client=FakeArsenal(
            canonical="弥漫与祷告的“破裂者”",
            name_en="SG-225SP Breaker Spray&Pray",
            item_id="sg-225sp-breaker-spray-pray",
        ),
    )

    candidates = asyncio.run(svc._wiki_alias_candidates("鸟喷"))

    assert candidates[0] == "SG-225SP 千发百中“破裂者”"
    assert "弥漫与祷告的“破裂者”" in candidates
    assert "SG-225SP Breaker Spray&Pray" in candidates


def test_latin_title_still_uses_chinese_wiki_when_alias_resolved() -> None:
    # 中文 Wiki 的页面标题可以是拉丁字母（AX/ARC-3 K-9），但正文是中文；
    # 不能因为标题没有汉字就直接去英文站。
    zh = FakeWiki(
        base="https://helldivers.wiki.gg/zh",
        direct=_page("AX/ARC-3 K-9", "AX/ARC-3 K-9是一种背包战略配备。"),
    )
    en = FakeWiki(
        direct=_page("AX/ARC-3 K-9", "AX/ARC-3 K-9 is a backpack stratagem.")
    )
    svc = _make_service(
        wiki_client=en,
        wiki_zh_client=zh,
        arsenal_client=FakeArsenal("“护卫犬”K-9", "AX/ARC-3 K-9"),
    )

    msg = _run(svc.get_wiki_message("AX/ARC-3 K-9"))

    assert "背包战略配备" in msg
    assert en.page_calls == []
