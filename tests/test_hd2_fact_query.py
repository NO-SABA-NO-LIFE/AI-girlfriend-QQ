from __future__ import annotations

import asyncio
import json
import os
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from atri_qq_bot.config.loader import load_config
from atri_qq_bot.helldivers.clients.arsenal_client import ArsenalClient
from atri_qq_bot.helldivers.core.cache import CacheEntry, CacheService
from atri_qq_bot.helldivers.core.fact_query import (
    FactKind,
    FactRequest,
    FactResult,
    FactSourceSnapshot,
    FactStatus,
    RecognitionState,
    TurnIntent,
    verify_text_fact,
)
from atri_qq_bot.helldivers.services import HelldiversService


ARSENAL = FactRequest(
    TurnIntent.FACT,
    RecognitionState.CONFIRMED,
    FactKind.ARSENAL,
    "sg-225sp-breaker-spray-pray",
)


def _config(**overrides):
    values = {
        "hd2_text_fact_enabled": True,
        "hd2_natural_language_enabled": True,
        "llm_tools_enabled": True,
    }
    return SimpleNamespace(**(values | overrides))


def _verify(config, service, request=ARSENAL, *, allowed=True, seconds=1.0):
    async def run():
        return await verify_text_fact(
            config,
            service,
            request,
            hd2_nl_allowed=allowed,
            deadline=asyncio.get_running_loop().time() + seconds,
        )

    return asyncio.run(run())


@pytest.mark.parametrize(
    ("env_value", "enabled"),
    [(None, False), ("false", False), ("true", True)],
)
def test_fact_switch_is_off_by_default(monkeypatch, tmp_path, env_value, enabled):
    monkeypatch.delenv("HD2_TEXT_FACT_ENABLED", raising=False)
    env = tmp_path / ".env"
    env.write_text("", encoding="utf-8")
    overrides = {"HD2_TEXT_FACT_ENABLED": env_value} if env_value else None
    assert load_config(env, overrides=overrides).hd2_text_fact_enabled is enabled


@pytest.mark.parametrize(
    ("config", "allowed", "intent", "recognition", "expected"),
    [
        (_config(hd2_text_fact_enabled=False), True, TurnIntent.FACT, RecognitionState.CONFIRMED, FactStatus.DISABLED),
        (_config(hd2_natural_language_enabled=False), True, TurnIntent.FACT, RecognitionState.CONFIRMED, FactStatus.DENIED),
        (_config(llm_tools_enabled=False), True, TurnIntent.FACT, RecognitionState.CONFIRMED, FactStatus.DENIED),
        (_config(), False, TurnIntent.FACT, RecognitionState.CONFIRMED, FactStatus.DENIED),
        (_config(), True, TurnIntent.IMAGE, RecognitionState.CONFIRMED, FactStatus.NOT_REQUESTED),
        (_config(), True, TurnIntent.CHAT, RecognitionState.UNKNOWN, FactStatus.NOT_REQUESTED),
        (_config(), True, TurnIntent.FACT, RecognitionState.UNKNOWN, FactStatus.UNRESOLVED),
        (_config(), True, TurnIntent.FACT, RecognitionState.AMBIGUOUS, FactStatus.UNRESOLVED),
    ],
)
def test_denials_and_non_fact_intents_do_not_call_a_backend(config, allowed, intent, recognition, expected):
    service = SimpleNamespace(get_arsenal_fact=AsyncMock(), get_cached_warfront_fact=AsyncMock())
    item = replace(ARSENAL, intent=intent, recognition=recognition)
    assert _verify(config, service, item, allowed=allowed).status is expected
    service.get_arsenal_fact.assert_not_awaited()
    service.get_cached_warfront_fact.assert_not_awaited()


@pytest.mark.parametrize("status", [FactStatus.OK, FactStatus.UNAVAILABLE])
def test_typed_arsenal_fact_preserves_backend_result(status):
    expected = FactResult(status, "资料", source="军需簿")
    facts = AsyncMock(return_value=expected)
    service = SimpleNamespace(get_arsenal_fact=facts, get_cached_warfront_fact=AsyncMock())
    assert _verify(_config(), service) == expected
    facts.assert_awaited_once_with(ARSENAL.target)
    service.get_cached_warfront_fact.assert_not_awaited()


def test_deadline_is_enforced_and_cancellation_is_preserved():
    async def verify_slow():
        cancelled = asyncio.Event()

        async def slow(*args, **kwargs):
            try:
                await asyncio.Future()
            finally:
                cancelled.set()

        service = SimpleNamespace(get_arsenal_fact=AsyncMock(side_effect=slow))
        config = _config()
        loop = asyncio.get_running_loop()
        result = await verify_text_fact(
            config, service, ARSENAL, hd2_nl_allowed=True, deadline=loop.time() - 1
        )
        assert result.status is FactStatus.TIMEOUT
        service.get_arsenal_fact.assert_not_awaited()

        result = await verify_text_fact(
            config, service, ARSENAL, hd2_nl_allowed=True, deadline=loop.time() + 0.01
        )
        assert result.status is FactStatus.TIMEOUT
        assert cancelled.is_set()

        task = asyncio.create_task(
            verify_text_fact(config, service, ARSENAL, hd2_nl_allowed=True, deadline=loop.time() + 9)
        )
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(verify_slow())


@pytest.mark.parametrize(("exception", "status"), [
    (OSError("offline"), FactStatus.UNAVAILABLE),
    (httpx.ConnectError("offline"), FactStatus.UNAVAILABLE),
    (httpx.ReadTimeout("slow read"), FactStatus.TIMEOUT),
])
def test_backend_exception_returns_a_typed_fallback(exception, status):
    service = SimpleNamespace(get_arsenal_fact=AsyncMock(side_effect=exception))
    assert _verify(_config(), service).status is status


def test_resolve_entity_id_rejects_alias_and_partial_or_ambiguous_id():
    client = ArsenalClient.__new__(ArsenalClient)
    weapon = {"id": ARSENAL.target, "_search_ids": ["dionatha:canonical"]}
    other = {"id": "other", "_search_ids": ["dionatha:canonical"]}
    client._index = {
        ARSENAL.target: [weapon],
        "bird": [weapon],
        "dionatha:canonical": [weapon],
    }
    assert client.resolve_entity_id(ARSENAL.target) is weapon
    assert client.resolve_entity_id("dionatha:canonical") is weapon
    assert client.resolve_entity_id("bird") is None
    assert client.resolve_entity_id("sg-225sp") is None
    client._index["dionatha:canonical"].append(other)
    assert client.resolve_entity_id("dionatha:canonical") is None


def test_strict_text_facts_cannot_return_the_fuzzy_arsenal_hit():
    client = SimpleNamespace(
        available=True,
        _dionatha_task=None,
        ensure_loaded=AsyncMock(),
        ensure_enemies=AsyncMock(),
        wait_for_supplement=AsyncMock(),
        resolve_entity_id=lambda key: None,
        search=lambda key: pytest.fail("strict queries cannot read the fuzzy search"),
    )
    service = HelldiversService.__new__(HelldiversService)
    service.arsenal_client = client
    result = asyncio.run(service.get_arsenal_fact(ARSENAL.target))
    assert result.status is FactStatus.UNAVAILABLE
    assert asyncio.run(service.get_arsenal_fact_text(ARSENAL.target, exact_id=True)).startswith("❌")


@pytest.mark.parametrize(
    ("rows", "fetched_at", "status"),
    [
        (None, 55.0, FactStatus.UNAVAILABLE),
        ([{"planet": 1}], 55.0, FactStatus.UNAVAILABLE),
        ([], 0.0, FactStatus.UNAVAILABLE),
        ([], 10.0, FactStatus.STALE),
        ([], 100.0, FactStatus.STALE),
        ([], 55.0, FactStatus.OK),
        ([{"planet": {"name": "Test", "currentOwner": "Terminids"}}], 55.0, FactStatus.OK),
    ],
)
def test_read_only_warfront_uses_cache_and_labels_its_freshness(tmp_path, monkeypatch, rows, fetched_at, status):
    monkeypatch.setattr("atri_qq_bot.helldivers.services.time.time", lambda: 60.0)
    cache = CacheService(tmp_path, soft_ttl=30)
    fetcher = AsyncMock(side_effect=AssertionError("read-only facts must not fetch"))
    cache.register(HelldiversService.CACHE_CAMPAIGNS, fetcher)
    if rows is not None:
        cache._entries[HelldiversService.CACHE_CAMPAIGNS] = CacheEntry(rows, fetched_at, "campaigns")
    service = HelldiversService.__new__(HelldiversService)
    service.cache = cache
    request = replace(ARSENAL, kind=FactKind.WARFRONT, target="终结族")
    result = _verify(_config(), service, request)
    assert result.status is status
    assert result.data_at is None
    if status in {FactStatus.OK, FactStatus.STALE}:
        assert result.fetched_at == fetched_at
    if status is FactStatus.OK and rows:
        assert "Test" in result.text
    fetcher.assert_not_awaited()
    assert not list(cache.cache_dir.iterdir())


def test_fact_uses_provenance_from_the_selected_merged_entry(tmp_path, monkeypatch):
    client = ArsenalClient(tmp_path)
    snapshot = tmp_path / "primary_snapshot.json"
    snapshot.write_text(json.dumps({
        "catalog": {
            "meta": {"dataVersion": "2026-10-20"},
            "items": [{"id": ARSENAL.target, "nameEn": "Breaker", "productKind": "weapons"}],
        },
        "aliases": {"entries": []},
    }), encoding="utf-8")
    os.utime(snapshot, (100, 100))
    client._dionatha_items = [
        {
            "id": f"dionatha:{ARSENAL.target}",
            "productKind": "weapons",
            "_data_version": "2026-10-23",
            "_updated_at": 200.0,
        }
    ]
    assert client._load_from(tmp_path / "catalog.json", tmp_path / "aliases.json")
    monkeypatch.setattr(client, "ensure_loaded", AsyncMock())
    monkeypatch.setattr(client, "ensure_enemies", AsyncMock())
    service = HelldiversService.__new__(HelldiversService)
    service.arsenal_client = client

    fact = _verify(_config(), service)
    assert fact.status is FactStatus.OK
    assert fact.text == asyncio.run(service.get_arsenal_fact_text(ARSENAL.target, exact_id=True))
    assert fact.source_snapshots == (
        FactSourceSnapshot("HD2Tool", "2026-10-20", 100.0),
        FactSourceSnapshot("dionatha", "2026-10-23", 200.0),
    )
    assert fact.game_version is None
    assert fact.data_at is None
    assert fact.fetched_at is None


def test_unknown_versions_and_timestamps_are_not_invented():
    item = {
        "id": ARSENAL.target,
        "nameEn": "Breaker",
        "productKind": "weapons",
        "_source_versions": {"dionatha": "未知"},
        "_updated_at": float("nan"),
    }
    service = HelldiversService.__new__(HelldiversService)
    service.arsenal_client = SimpleNamespace(
        ensure_loaded=AsyncMock(),
        ensure_enemies=AsyncMock(),
        resolve_entity_id=lambda key: item if key == ARSENAL.target else None,
        aliases_for=lambda _key: [],
    )
    fact = _verify(_config(), service)
    assert fact.status is FactStatus.OK
    assert fact.source_snapshots == (FactSourceSnapshot("dionatha"),)
    assert not fact.game_version and fact.data_at is None and fact.fetched_at is None
