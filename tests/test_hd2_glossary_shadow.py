from __future__ import annotations

import logging
import time
from types import SimpleNamespace

from atri_qq_bot.onebot.server_parts.glossary_topics import GlossaryTopics
from atri_qq_bot.onebot.server_parts.server_glossary import (
    _topic_cache,
    glossary_prompt,
)


def _server(mode, memory=True):
    return SimpleNamespace(config=SimpleNamespace(
        bot_qq=1, hd2_chat_glossary_mode=mode, hd2_chat_topic_memory=memory,
    ))


def _event(sender=2, group=3):
    return {"message_type": "group", "user_id": sender, "group_id": group}


def test_shadow_reports_safe_metadata_without_injecting(caplog):
    server = _server("shadow", False)
    caplog.set_level(logging.INFO, logger="atri.onebot.glossary")
    assert not glossary_prompt(server, "shadow", _event(), "HD2 鸟喷 专属原话", "")
    assert "context_confirmed" in caplog.text
    assert "sg-225sp-breaker-spray-pray" in caplog.text
    assert "专属原话" not in caplog.text
    assert server._hd2_chat_glossary_topics is None


def test_mode_change_detaches_inflight_topic_writes():
    server = _server("shadow")
    old_cache = _topic_cache(server, "shadow")
    assert not glossary_prompt(server, "shadow", _event(), "HD2 鸟喷", "")
    server.config = SimpleNamespace(bot_qq=1, hd2_chat_glossary_mode="on", hd2_chat_topic_memory=True)
    assert not glossary_prompt(server, "on", _event(), "那把呢？", "")
    old_cache.remember((1, "group:3", 2), ("sg-225sp-breaker-spray-pray",), time.monotonic())
    assert not glossary_prompt(server, "on", _event(), "那把呢？", "")
    assert glossary_prompt(server, "on", _event(), "HD2 鸟喷", "")
    assert not glossary_prompt(server, "on", _event(sender=22), "那把呢？", "")
    assert not glossary_prompt(server, "on", _event(group=33), "那把呢？", "")
    assert "破裂者" in glossary_prompt(server, "on", _event(), "那把呢？", "")
    assert not glossary_prompt(server, "on", _event(), "换游戏了，那鸟喷呢？", "")
    assert not glossary_prompt(server, "on", _event(), "那把呢？", "")
    server.config = SimpleNamespace(bot_qq=1, hd2_chat_glossary_mode="shadow", hd2_chat_topic_memory=True)
    assert _topic_cache(server, "shadow") is not old_cache
    assert not glossary_prompt(server, "shadow", _event(), "那把呢？", "")


def test_topic_cache_ttl_reads_do_not_renew_and_limit_is_per_conversation():
    cache = GlossaryTopics()
    key = (1, "group:2", 1)
    cache.remember(key, ("one",), 0)
    assert cache.get(key, 299) == ("one",)
    assert cache.get(key, 300) == ()
    for person in range(1, 65):
        cache.remember((1, "group:2", person), ("one",), 10)
    assert cache.get(key, 11) == ("one",)
    cache.remember((1, "group:3", 1), ("other",), 20)
    cache.remember((1, "group:2", 65), ("new",), 20)
    assert cache.get(key, 20) == ("one",)
    assert cache.get((1, "group:2", 2), 20) == ()
    assert cache.get((1, "group:3", 1), 20) == ("other",)


def test_topic_global_limit_evicts_oldest():
    cache = GlossaryTopics()
    for group in range(2049):
        cache.remember((1, f"group:{group}", 1), ("one",), 1)
    assert cache.get((1, "group:0", 1), 2) == ()
    assert cache.get((1, "group:2048", 1), 2) == ("one",)


def test_unknown_or_disabled_mode_does_not_construct_runtime():
    for mode in ("off", "typo"):
        server = _server(mode)
        assert not glossary_prompt(server, mode, _event(), "HD2 鸟喷", "")
        assert not hasattr(server, "_hd2_chat_glossary_runtime")
        assert not hasattr(server, "_hd2_chat_glossary_topics")


def test_topic_cache_recreated_after_opt_out_and_reenable():
    server = _server("on")
    assert glossary_prompt(server, "on", _event(), "HD2 鸟喷", "")
    server.config = SimpleNamespace(bot_qq=1, hd2_chat_topic_memory=False)
    assert not glossary_prompt(server, "on", _event(), "那把呢？", "")
    assert server._hd2_chat_glossary_topics is None
    server.config = SimpleNamespace(bot_qq=1, hd2_chat_topic_memory=True)
    assert not glossary_prompt(server, "on", _event(), "那把呢？", "")


def test_webui_reload_keeps_old_shadow_writes_detached(tmp_path, monkeypatch):
    import asyncio
    from dataclasses import replace

    from atri_qq_bot.config import load_config
    from atri_webui import server as webui

    config_file = tmp_path / ".env"
    config_file.write_text("", encoding="utf-8")
    config = load_config(config_file, overrides={
        "BOT_QQ": "1",
        "MEMORY_PATH": str(tmp_path / "memory.json"),
        "HD2_CHAT_GLOSSARY_MODE": "shadow",
        "HD2_CHAT_TOPIC_MEMORY": "on",
    })
    enabled = replace(config, hd2_chat_glossary_mode="on")
    monkeypatch.setattr(webui, "load_config", lambda: enabled)
    monkeypatch.setattr(webui, "memory_admin_for_config", lambda _cfg: None)
    server = SimpleNamespace(config=config, reply_engine=SimpleNamespace(), tools=SimpleNamespace())
    state = object.__new__(webui.WebUIState)
    state.server = server

    async def check():
        state.lock = asyncio.Lock()
        assert not glossary_prompt(server, "shadow", _event(), "HD2 鸟喷", "")
        shadow_cache = _topic_cache(server, "shadow")
        assert await state.reload_config() is enabled
        assert server.config is server.reply_engine.config is enabled
        shadow_cache.remember((1, "group:3", 2), ("sg-225sp-breaker-spray-pray",), time.monotonic())
        assert not glossary_prompt(server, "on", _event(), "那把呢？", "")
        assert _topic_cache(server, "on") is not shadow_cache
        assert glossary_prompt(server, "on", _event(), "HD2 鸟喷", "")
        assert glossary_prompt(server, "on", _event(), "那把呢？", "")

    asyncio.run(check())
