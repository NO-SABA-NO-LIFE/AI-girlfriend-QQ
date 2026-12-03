from __future__ import annotations

import json
import logging
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from atri_qq_bot.helldivers.core import chat_glossary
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


@pytest.mark.parametrize("mode", ["shadow", "on"])
def test_topic_cache_keeps_only_entities_that_fit_the_hint(mode):
    server = _server(mode)
    hint = glossary_prompt(server, mode, _event(), "HD2 鸟喷、电喷、RL-77、东线", "")

    assert bool(hint) is (mode == "on")
    assert _topic_cache(server, mode).get((1, "group:3", 2), time.monotonic()) == (
        "sg-225sp-breaker-spray-pray", "arc-12-blitzer", "rl-77-airburst-rocket-launcher",
    )


def test_confirmed_turn_without_a_rendered_hint_does_not_replace_topic(monkeypatch):
    server = _server("on")
    assert glossary_prompt(server, "on", _event(), "HD2 鸟喷", "")
    monkeypatch.setattr(chat_glossary, "_MAX_HINT_CHARS", 1)

    assert not glossary_prompt(server, "on", _event(), "HD2 电喷", "")
    assert _topic_cache(server, "on").get((1, "group:3", 2), time.monotonic()) == (
        "sg-225sp-breaker-spray-pray",
    )


def test_prompt_retries_failed_initial_load_after_cooldown(monkeypatch, caplog):
    snapshot = chat_glossary.GlossarySnapshot.load()
    load = Mock(side_effect=[OSError("temporary read failure"), snapshot])
    clock = Mock(return_value=100.0)
    monkeypatch.setattr(chat_glossary.GlossarySnapshot, "load", load)
    monkeypatch.setattr(chat_glossary, "time", SimpleNamespace(monotonic=clock))
    server = _server("on", False)

    assert not glossary_prompt(server, "on", _event(), "HD2 鸟喷", "")
    clock.return_value += chat_glossary._LOAD_RETRY_SECONDS - 1
    assert not glossary_prompt(server, "on", _event(), "HD2 鸟喷", "")
    assert load.call_count == 1
    assert caplog.text.count("hd2_glossary_load_failed error_type=OSError") == 1

    clock.return_value += 1
    assert glossary_prompt(server, "on", _event(), "HD2 鸟喷", "")
    assert glossary_prompt(server, "on", _event(), "HD2 鸟喷", "")
    assert load.call_count == 2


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
    from atri_qq_bot.onebot.server import OneBotServer
    from atri_webui import server as webui

    config_file = tmp_path / ".env"
    config_file.write_text("", encoding="utf-8")
    config = load_config(config_file, overrides={
        "BOT_QQ": "1",
        "MEMORY_PATH": str(tmp_path / "memory.json"),
        "HD2_CHAT_GLOSSARY_MODE": "shadow",
        "HD2_CHAT_TOPIC_MEMORY": "on",
        "HD2_CHAT_GLOSSARY_GROUP_IDS": "3",
    })
    enabled = replace(config, hd2_chat_glossary_mode="on")
    next_config = [enabled]
    monkeypatch.setattr(webui, "load_config", lambda: next_config[0])
    monkeypatch.setattr(webui, "memory_admin_for_config", lambda _cfg: None)
    server = object.__new__(OneBotServer)
    server.config = config
    server.reply_engine = SimpleNamespace()
    server.tools = SimpleNamespace()
    state = object.__new__(webui.WebUIState)
    state.server = server

    async def check():
        state.lock = asyncio.Lock()
        assert not glossary_prompt(server, "shadow", _event(), "HD2 鸟喷", "")
        shadow_cache = _topic_cache(server, "shadow")
        assert await state.reload_config() is enabled
        assert server.config is server.reply_engine.config is enabled
        assert server._hd2_chat_glossary_topics is None
        shadow_cache.remember((1, "group:3", 2), ("sg-225sp-breaker-spray-pray",), time.monotonic())
        assert not glossary_prompt(server, "on", _event(), "那把呢？", "")
        assert _topic_cache(server, "on") is not shadow_cache
        assert glossary_prompt(server, "on", _event(), "HD2 鸟喷", "")
        assert glossary_prompt(server, "on", _event(), "那把呢？", "")

        removed_scope = replace(enabled, hd2_chat_glossary_group_ids=())
        next_config[0] = removed_scope
        assert await state.reload_config() is removed_scope
        assert server._hd2_chat_glossary_topics is None
        next_config[0] = enabled
        assert await state.reload_config() is enabled
        assert not glossary_prompt(server, "on", _event(), "那把呢？", "")
        assert glossary_prompt(server, "on", _event(), "HD2 鸟喷", "")
        disabled = replace(enabled, hd2_chat_glossary_mode="off")
        next_config[0] = disabled
        assert await state.reload_config() is disabled
        assert server._hd2_chat_glossary_topics is None

    asyncio.run(check())


def test_replay_scores_the_rendered_hint_not_all_confirmed_entities(tmp_path):
    from tools.replay_hd2_chat_glossary import replay

    text = "HD2 鸟喷、电喷、RL-77、东线"
    first_three = [
        "sg-225sp-breaker-spray-pray", "arc-12-blitzer", "rl-77-airburst-rocket-launcher",
    ]
    fixtures = tmp_path / "fixtures.jsonl"
    fixtures.write_text(
        json.dumps({"text": text, "expected_entity_ids": first_three}, ensure_ascii=False)
        + "\n"
        + json.dumps(
            {"text": text, "expected_entity_ids": [*first_three, "front:terminids"]},
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    result = replay(fixtures)
    assert result["positive_entity_recall"]["count"] == 1
    assert result["positive_entity_recall"]["total"] == 2
    assert result["error_fixture_rows"] == [2]
