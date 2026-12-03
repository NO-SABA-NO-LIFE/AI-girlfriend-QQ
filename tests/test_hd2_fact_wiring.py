"""B 线（HD2_TEXT_FACT_ENABLED）接线测试。

覆盖两处执行路径：
- 情报图回执 ``_hd2_arsenal_fact_block``；
- 静默内部查证 ``_hd2_internal_fact``（hd2data / warfront）。

开关关闭时必须完全保持原有模糊文本路径，线上行为不变。
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

from atri_qq_bot.helldivers.core.fact_query import (
    FactResult,
    FactSourceSnapshot,
    FactStatus,
)
from atri_qq_bot.onebot.server_parts import server_connection as sc


def _config(**overrides):
    values = {
        "hd2_text_fact_enabled": True,
        "hd2_natural_language_enabled": True,
        "llm_tools_enabled": True,
    }
    return SimpleNamespace(**(values | overrides))


class _Service:
    def __init__(
        self,
        *,
        entity_id: str | None = "sg-225sp-breaker-spray-pray",
        arsenal_fact: FactResult | None = None,
        legacy_text: str = "旧版模糊文本",
        warfront_fact: FactResult | None = None,
    ) -> None:
        self.entity_id = entity_id
        self.arsenal_fact = arsenal_fact
        self.legacy_text = legacy_text
        self.warfront_fact = warfront_fact
        self.resolved: list[str] = []
        self.fact_calls: list[str] = []
        self.legacy_calls = 0
        self.warfront_calls: list[str] = []

    async def resolve_arsenal_entity_id(self, query: str) -> str | None:
        self.resolved.append(query)
        return self.entity_id

    async def get_arsenal_fact(self, entity_id: str) -> FactResult:
        self.fact_calls.append(entity_id)
        assert self.arsenal_fact is not None
        return self.arsenal_fact

    async def get_arsenal_fact_text(self, query: str) -> str:
        self.legacy_calls += 1
        return self.legacy_text

    async def get_cached_warfront_fact(self, faction: str) -> FactResult:
        self.warfront_calls.append(faction)
        assert self.warfront_fact is not None
        return self.warfront_fact


def _owner(config, service: _Service) -> SimpleNamespace:
    return SimpleNamespace(
        config=config,
        helldivers=SimpleNamespace(service=service),
    )


def _arsenal_ok() -> FactResult:
    return FactResult(
        FactStatus.OK,
        "伤害 250，穿甲等级 2，射速 800",
        source="军需簿",
        source_snapshots=(
            FactSourceSnapshot("HD2Tool", "2026.08.14", 1767225600.0),
        ),
    )


def _run(coro):
    return asyncio.run(coro)


def test_arsenal_fact_block_uses_verified_text_when_enabled() -> None:
    service = _Service(arsenal_fact=_arsenal_ok())
    owner = _owner(_config(), service)

    block = _run(sc._hd2_arsenal_fact_block(owner, "hd2data", "鸟喷"))

    assert "伤害 250" in block
    assert "资料来源" in block
    assert "HD2Tool" in block and "2026.08.14" in block
    assert service.fact_calls == ["sg-225sp-breaker-spray-pray"]
    assert service.legacy_calls == 0


def test_arsenal_fact_block_falls_back_when_unresolved() -> None:
    service = _Service(entity_id=None, legacy_text="模糊检索命中列表")
    owner = _owner(_config(), service)

    block = _run(sc._hd2_arsenal_fact_block(owner, "hd2data", "某个不存在的东西"))

    assert "模糊检索命中列表" in block
    assert service.fact_calls == []
    assert service.legacy_calls == 1


def test_arsenal_fact_block_keeps_legacy_when_switch_off() -> None:
    service = _Service(arsenal_fact=_arsenal_ok())
    owner = _owner(_config(hd2_text_fact_enabled=False), service)

    block = _run(sc._hd2_arsenal_fact_block(owner, "hd2data", "鸟喷"))

    assert "旧版模糊文本" in block
    # 开关关闭时连解析都不该发起。
    assert service.resolved == []
    assert service.legacy_calls == 1


def test_internal_fact_uses_verified_text() -> None:
    service = _Service(arsenal_fact=_arsenal_ok())
    owner = _owner(_config(), service)

    reply = _run(sc._hd2_internal_fact(owner, "hd2data", "鸟喷"))

    assert "静默查证" in reply
    assert "伤害 250" in reply
    assert "资料来源" in reply


def test_internal_warfront_reads_cache() -> None:
    fact = FactResult(
        FactStatus.OK,
        "终结族战线：解放度 58%，2 个星球告急",
        source="HD2 战役缓存",
        fetched_at=1767225600.0,
    )
    service = _Service(warfront_fact=fact)
    owner = _owner(_config(), service)

    reply = _run(sc._hd2_internal_fact(owner, "warfront", "终结族"))

    assert "解放度 58%" in reply
    assert "抓取于" in reply
    # verify_text_fact 会先把中文阵营归一成规范名再读缓存。
    assert service.warfront_calls == ["Terminids"]


def test_internal_warfront_stale_is_refused() -> None:
    fact = FactResult(
        FactStatus.STALE, "战线缓存已过期或时间异常。", source="HD2 战役缓存"
    )
    service = _Service(warfront_fact=fact)
    owner = _owner(_config(), service)

    reply = _run(sc._hd2_internal_fact(owner, "warfront", "终结族"))

    assert "暂不可用或已过期" in reply
    assert "不要报具体" in reply
    assert "解放度" not in reply


def test_internal_warfront_needs_switch() -> None:
    service = _Service(warfront_fact=_arsenal_ok())
    owner = _owner(_config(hd2_text_fact_enabled=False), service)

    reply = _run(sc._hd2_internal_fact(owner, "warfront", "终结族"))

    assert "仅支持 hd2data" in reply
    assert service.warfront_calls == []


def test_arsenal_fact_block_falls_back_when_verifier_fails() -> None:
    class _Boom(_Service):
        async def get_arsenal_fact(self, entity_id: str) -> FactResult:
            raise ValueError("boom")

    service = _Boom(legacy_text="回退用的模糊文本")
    owner = _owner(_config(), service)

    block = _run(sc._hd2_arsenal_fact_block(owner, "hd2data", "鸟喷"))

    assert "回退用的模糊文本" in block
    assert service.legacy_calls == 1


def test_resolve_arsenal_entity_id_falls_back_to_exact_name() -> None:
    from atri_qq_bot.helldivers.services import HelldiversService

    class _Client:
        async def ensure_loaded(self) -> None:
            return None

        def resolve_entity_id(self, query: str):
            return None

        def resolve_exact_name(self, query: str):
            if query == "鸟喷":
                return {"id": "sg-225sp-breaker-spray-pray"}
            return None

    service = object.__new__(HelldiversService)
    service.arsenal_client = _Client()

    assert (
        _run(service.resolve_arsenal_entity_id("鸟喷"))
        == "sg-225sp-breaker-spray-pray"
    )
    assert _run(service.resolve_arsenal_entity_id("查无此物")) is None
