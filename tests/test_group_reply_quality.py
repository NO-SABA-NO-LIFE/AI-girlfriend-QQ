from __future__ import annotations

import asyncio

from atri_qq_bot.config import BotConfig
from atri_qq_bot.group_chat import GROUP_PROMPT
from atri_qq_bot.persona import AtriReplyEngine
from atri_qq_bot.persona.engine_context import (
    _drop_repeated_reply_parts,
    _is_repeat_request,
    _reply_repeats_recent,
)


OLD_REPLIES = [
    "喂，猫粮再贵也比不上本机高性能的维护费吧。",
    "小鱿鱼主打便宜，我主打高性能。至于性价比，得看你要干什么，"
    "总不能光凭谁伙食费低就颁冠军吧？",
]


def test_concatenated_old_replies_are_detected() -> None:
    reply = (
        "喂，猫粮再贵也比不上本机高性能的维护费吧。"
        "小鱿鱼主打便宜，我主打高性能。"
        "至于性价比，得看你要干什么，总不能光凭谁伙食费低就颁冠军吧？"
        "早安！这都快中午了，才来打招呼呀？哼，今天也要元气满满才行。"
    )

    assert _reply_repeats_recent(reply, OLD_REPLIES) is True


def test_fresh_group_greeting_is_not_flagged() -> None:
    assert _reply_repeats_recent("defsty 早，今天也打起精神来。", OLD_REPLIES) is False


def test_short_shared_greeting_is_not_flagged() -> None:
    assert _reply_repeats_recent("早安，今天也要元气满满。", ["早安。"]) is False


def test_repeated_parts_can_be_removed_without_dropping_new_text() -> None:
    reply = f"{OLD_REPLIES[0]}{OLD_REPLIES[1]}早安！这都快中午了，才来打招呼呀？"
    trimmed = _drop_repeated_reply_parts(reply, OLD_REPLIES)

    assert "猫粮" not in trimmed
    assert "小鱿鱼" not in trimmed
    assert "早安" in trimmed


def test_explicit_repeat_request_is_recognized() -> None:
    assert _is_repeat_request("你刚才说什么，再说一遍")
    assert not _is_repeat_request("defsty 早安")


def test_group_prompt_forbids_answering_old_topics_and_replaying_old_replies() -> None:
    assert "只回应最后一次点名或艾特你的成员当前这句话" in GROUP_PROMPT
    assert "不要把自己的旧回复原样复述、拼接后重发" in GROUP_PROMPT
    assert "系统给出的真实运行时刻" in GROUP_PROMPT


def test_group_reply_gets_real_time_hint_even_without_tools(tmp_path, monkeypatch) -> None:
    config = BotConfig(
        bot_qq=100000001,
        host="127.0.0.1",
        port=8765,
        reply_mode="smart",
        openai_api_key="test-key",
        openai_base_url="https://example.test/v1",
        openai_model="test-model",
        temperature=0.4,
        max_tokens=350,
        memory_path=tmp_path / "memory.json",
        llm_tools_enabled=False,
    )
    engine = AtriReplyEngine(config)
    captured: dict[str, object] = {}

    async def fake_post(client, headers, payload):
        captured.update(payload)
        return {"choices": [{"message": {"content": "下午好，今天也打起精神来。"}}]}

    monkeypatch.setattr(engine, "_post_chat_completion", fake_post)
    asyncio.run(
        engine._reply_with_api(
            "group:20001",
            "defsty: 早安",
            "defsty",
            allow_reply_voice=False,
        )
    )

    system_text = "\n".join(
        str(message.get("content") or "")
        for message in captured["messages"]
        if message.get("role") == "system"
    )
    assert "系统运行时刻" in system_text
    assert "Asia/Shanghai" in system_text


def test_human_pipeline_rewrites_concatenated_old_replies(tmp_path, monkeypatch) -> None:
    config = BotConfig(
        bot_qq=100000001,
        host="127.0.0.1",
        port=8765,
        reply_mode="smart",
        openai_api_key="test-key",
        openai_base_url="https://example.test/v1",
        openai_model="test-model",
        temperature=0.4,
        max_tokens=350,
        memory_path=tmp_path / "memory.json",
        llm_tools_enabled=False,
        human_reply_pipeline_enabled=True,
    )
    engine = AtriReplyEngine(config)
    engine._remember(
        "group:1",
        "小鱿鱼说话",
        OLD_REPLIES[0],
        nickname="小鱿鱼",
        actor_id=1,
    )
    engine._remember("group:1", "D说话", OLD_REPLIES[1], nickname="D", actor_id=2)

    bad_reply = (
        f"{OLD_REPLIES[0]}{OLD_REPLIES[1]}"
        "早安！这都快中午了，才来打招呼呀？哼，今天也要元气满满才行。"
    )
    calls: list[dict[str, object]] = []

    async def fake_guarded_api(*args, **kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            return bad_reply
        return "defsty 早，今天也打起精神来。"

    monkeypatch.setattr(engine, "_reply_with_guarded_api", fake_guarded_api)
    reply = asyncio.run(
        engine.reply("group:1", "@亚托莉 @defsty 早安", nickname="defsty")
    )

    assert len(calls) == 2
    assert "猫粮" not in reply
    assert "小鱿鱼" not in reply
    assert "不要重复旧回复" in str(calls[1].get("extra_system") or "")

