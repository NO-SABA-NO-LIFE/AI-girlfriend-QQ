from __future__ import annotations

import asyncio
from pathlib import Path

from PIL import Image

from atri_qq_bot.helldivers.core.wiki_render import (
    compose_wiki_html,
    plan_wiki_columns,
    stitch_wiki_columns,
)
from atri_qq_bot.helldivers.services import HelldiversService


def test_compose_wiki_html_keeps_styles_and_strips_scripts() -> None:
    head = (
        '<!DOCTYPE html><html><head><title>x</title>'
        '<script>RLCONF={"a":1};</script>'
        '<link rel="stylesheet" href="/zh/load.php?modules=site.styles">'
        '</head></html>'
    )

    html = compose_wiki_html(
        head,
        '<div class="mw-parser-output"><p>武斗虫正文</p></div>',
        title="武斗虫",
        base_url="https://helldivers.wiki.gg/zh",
    )

    assert "武斗虫正文" in html
    assert "RLCONF" not in html
    assert "load.php?modules=site.styles" in html
    assert '<base href="https://helldivers.wiki.gg/zh/">' in html
    assert "<h1>武斗虫</h1>" in html


def test_plan_wiki_columns_by_page_ratio() -> None:
    assert plan_wiki_columns(1600, 1000) == 1
    assert plan_wiki_columns(1600, 3400) == 2
    assert plan_wiki_columns(1600, 5000) == 3


def test_stitch_wiki_columns_lays_slices_side_by_side(tmp_path: Path) -> None:
    parts = []
    for index, color in enumerate(((255, 0, 0), (0, 255, 0), (0, 0, 255))):
        path = tmp_path / f"part{index}.png"
        Image.new("RGB", (100, 300), color).save(path)
        parts.append(path)

    output = stitch_wiki_columns(parts, tmp_path / "out.png", gap=20)

    image = Image.open(output)
    assert image.size == (340, 300)


class _FakeWikiPage:
    base_url = "https://helldivers.wiki.gg/zh"

    def __init__(self) -> None:
        self.page_calls: list[str] = []

    async def find_page(self, query: str) -> dict[str, str]:
        return {"title": "武斗虫", "extract": "正文", "url": "https://example/武斗虫"}

    async def get_page_markup(self, title: str) -> dict[str, str]:
        self.page_calls.append(title)
        return {
            "title": title,
            "text": '<div class="mw-parser-output"><p>武斗虫正文</p></div>',
            "headhtml": "<html><head></head></html>",
            "url": "https://example/武斗虫",
        }


class _AliasWikiPage:
    base_url = "https://helldivers.wiki.gg/zh"

    def __init__(self) -> None:
        self.find_calls: list[str] = []

    async def find_page(self, query: str) -> dict[str, str]:
        self.find_calls.append(query)
        return {
            "title": "RL-77 空爆火箭弹发射器",
            "extract": "正文",
            "url": "https://example/RL-77",
        }

    async def get_page_markup(self, title: str) -> dict[str, str]:
        return {
            "title": title,
            "text": '<div class="mw-parser-output"><p>空爆火箭弹发射器正文</p></div>',
            "headhtml": "<html><head></head></html>",
            "url": "https://example/RL-77",
        }


class _AliasArsenal:
    available = True

    def resolve_alias(self, query: str) -> dict[str, str]:
        return {
            "nameZh": "RL-77 空爆火箭弹发射器",
            "nameEn": "RL-77 Airburst Rocket Launcher",
        }


def test_build_wiki_page_html_uses_chinese_client_for_cjk() -> None:
    zh = _FakeWikiPage()
    svc = object.__new__(HelldiversService)
    svc.enable_wiki = True
    svc.wiki_client = None
    svc.wiki_zh_client = zh
    svc.arsenal_client = None

    html = asyncio.run(svc.build_wiki_page_html("武斗虫"))

    assert html is not None
    assert "武斗虫正文" in html
    assert zh.page_calls == ["武斗虫"]


def test_build_wiki_page_html_resolves_local_alias_first() -> None:
    zh = _AliasWikiPage()
    svc = object.__new__(HelldiversService)
    svc.enable_wiki = True
    svc.wiki_client = None
    svc.wiki_zh_client = zh
    svc.arsenal_client = _AliasArsenal()

    html = asyncio.run(svc.build_wiki_page_html("RL77"))

    assert html is not None
    assert "空爆火箭弹发射器正文" in html
    assert zh.find_calls == ["RL-77 空爆火箭弹发射器"]


def test_cmd_wiki_returns_image_when_screenshot_succeeds(tmp_path: Path) -> None:
    from atri_qq_bot.helldivers.bridge import HelldiversBridge

    class _Service:
        async def build_wiki_page_html(self, query: str) -> str:
            return "<html>武斗虫</html>"

    class _Capture:
        output_dir = tmp_path

        async def capture_wiki_html(self, html: str, output: Path) -> Path:
            output.write_bytes(b"fake-image")
            return output

    bridge = object.__new__(HelldiversBridge)
    bridge.service = _Service()
    bridge.companion_playwright = _Capture()

    messages = asyncio.run(bridge._cmd_wiki(["武斗虫"], ""))

    assert len(messages) == 1
    assert messages[0].kind == "image"
    assert messages[0].content.endswith(".png")


def test_plan_wiki_boundaries_avoids_tables() -> None:
    from atri_qq_bot.helldivers.core.wiki_render import plan_wiki_boundaries

    boundaries = plan_wiki_boundaries(
        3000,
        3,
        [(900, 1100), (1900, 2050)],
    )

    assert boundaries[0] == 0
    assert boundaries[-1] == 3000
    assert not (900 < boundaries[1] < 1100)
    assert not (1900 < boundaries[2] < 2050)
