from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta, timezone

from atri_qq_bot.config import BotConfig
from atri_qq_bot.group_chat import GROUP_PROMPT
from atri_qq_bot.persona import AtriReplyEngine
from atri_qq_bot.persona import reply_rules
from atri_qq_bot.toolbox import ToolAnalysisResult
from atri_qq_bot.persona.engine_context import (
    _drop_repeated_reply_parts,
    _is_repeat_request,
    _reply_echoes_old_messages,
    _reply_repeats_recent,
)
from atri_qq_bot.persona.reply_rules import (
    _looks_like_history_dump,
    _reply_degeneration_reason,
    _strip_time_conflict_parts,
    _time_conflict_terms,
    _time_guard_prompt,
    _time_period_fallback,
)


CST = timezone(timedelta(hours=8))
AFTERNOON = datetime(2026, 12, 4, 13, 36, tzinfo=CST)


OLD_REPLIES = [
    "喂，猫粮再贵也比不上本机高性能的维护费吧。",
    "小蓝主打便宜，我主打高性能。至于性价比，得看你要干什么，"
    "总不能光凭谁伙食费低就颁冠军吧？",
]


def test_concatenated_old_replies_are_detected() -> None:
    reply = (
        "喂，猫粮再贵也比不上本机高性能的维护费吧。"
        "小蓝主打便宜，我主打高性能。"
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
    assert "小蓝" not in trimmed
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
        "小蓝说话",
        OLD_REPLIES[0],
        nickname="小蓝",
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
    assert "小蓝" not in reply
    assert "不要重复旧回复" in str(calls[1].get("extra_system") or "")


def test_afternoon_morning_phrases_are_flagged(monkeypatch) -> None:
    monkeypatch.setattr(reply_rules, "_local_now", lambda: AFTERNOON)

    bad = "早安。今天也来得挺早嘛，先把早餐解决了再折腾本机。"
    assert set(_time_conflict_terms(bad)) == {"早餐", "来得挺早"}
    assert _time_conflict_terms("下午好，今天也打起精神来。") == []


def test_time_conflict_parts_are_stripped_and_fallback_matches_period(monkeypatch) -> None:
    monkeypatch.setattr(reply_rules, "_local_now", lambda: AFTERNOON)

    bad = "早安。今天也来得挺早嘛，先把早餐解决了再折腾本机。"
    assert _strip_time_conflict_parts(bad) == "早安。"
    assert _time_period_fallback() == "下午好，今天也打起精神来。"
    prompt = _time_guard_prompt()
    assert "13:36" in prompt
    assert "下午" in prompt
    # 提示词里不能出现早间措辞或否定式列举：小模型会把列举词当候选词，
    # 这正是“改完反而更分不清”的回归来源。
    for banned in ("早餐", "早饭", "一大早", "来得挺早", "起得早", "早安", "不要说", "禁止"):
        assert banned not in prompt


def test_engine_replaces_morning_assumption_after_noon(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(reply_rules, "_local_now", lambda: AFTERNOON)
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
        human_reply_pipeline_enabled=False,
    )
    engine = AtriReplyEngine(config)
    monkeypatch.setattr(engine, "_needs_rewrite", lambda *args, **kwargs: False)

    async def fake_guarded_api(*args, **kwargs):
        return "早安。今天也来得挺早嘛，先把早餐解决了再折腾本机。"

    monkeypatch.setattr(engine, "_reply_with_guarded_api", fake_guarded_api)
    reply = asyncio.run(
        engine.reply("group:1", "@亚托莉 早安", nickname="NO SABA NO LIFE")
    )

    assert reply == "下午好，今天也打起精神来。"


def test_normal_schedule_talk_after_noon_is_not_flagged(monkeypatch) -> None:
    monkeypatch.setattr(reply_rules, "_local_now", lambda: AFTERNOON)

    assert _time_conflict_terms("我一向起得早，六点就醒了。") == []
    assert _time_conflict_terms("你明天不是要起得早吗，早点睡。") == []


def test_night_small_talk_with_early_is_not_flagged(monkeypatch) -> None:
    night = datetime(2026, 12, 4, 22, 10, tzinfo=CST)
    monkeypatch.setattr(reply_rules, "_local_now", lambda: night)

    assert _time_conflict_terms("这么早就睡？再打一把嘛。") == []


def test_identical_short_greeting_is_not_a_repeat() -> None:
    # 群里两个人先后说早安，回两次“早安。”是正常接话，不是复读。
    assert _reply_repeats_recent("早安。", ["早安。"]) is False
    assert _reply_repeats_recent(
        "下午好，今天也打起精神来。", ["下午好，今天也打起精神来。"]
    ) is False


def test_long_identical_reply_is_still_a_repeat() -> None:
    long_reply = (
        "配装别乱抄，先把甲穿够了再说。爆裂铳打虫族要带够弹药，"
        "别拿它去怼机器人的重甲，效率低得离谱。"
    )
    assert _reply_repeats_recent(long_reply, [long_reply]) is True


def test_old_reply_outside_repeat_window_is_ignored(tmp_path) -> None:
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
    long_reply = (
        "配装别乱抄，先把甲穿够了再说。爆裂铳打虫族要带够弹药，"
        "别拿它去怼机器人的重甲，效率低得离谱。"
    )
    # 三天前说过同样的话，不算复读；一分钟前说过才算。
    engine.memory.observe_bot("group:1", long_reply, now=time.time() - 3 * 86400)
    assert engine._repeats_recent_reply("group:1", "在吗", long_reply) is False

    engine.memory.observe_bot("group:1", long_reply, now=time.time() - 60)
    assert engine._repeats_recent_reply("group:1", "在吗", long_reply) is True


def test_morning_breakfast_is_not_a_conflict(monkeypatch) -> None:
    morning = datetime(2026, 12, 4, 9, 20, tzinfo=CST)
    monkeypatch.setattr(reply_rules, "_local_now", lambda: morning)

    assert _time_conflict_terms("早餐吃过了，今天来得挺早。") == []


def test_breakfast_as_topic_after_noon_is_not_forced_out(monkeypatch) -> None:
    monkeypatch.setattr(reply_rules, "_local_now", lambda: AFTERNOON)

    assert _time_conflict_terms("你问早餐啊，我早上吃了面包。") == []


def test_private_chat_also_replaces_morning_assumption(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(reply_rules, "_local_now", lambda: AFTERNOON)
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
        human_reply_pipeline_enabled=False,
    )
    engine = AtriReplyEngine(config)
    monkeypatch.setattr(engine, "_needs_rewrite", lambda *args, **kwargs: False)

    async def fake_guarded_api(*args, **kwargs):
        return "早安。今天也来得挺早嘛，先把早餐解决了再折腾本机。"

    monkeypatch.setattr(engine, "_reply_with_guarded_api", fake_guarded_api)
    reply = asyncio.run(
        engine.reply("private:10001", "早安", nickname="NO SABA NO LIFE")
    )

    assert reply == "下午好，今天也打起精神来。"


def test_repetition_detection_uses_persisted_history_after_restart(tmp_path) -> None:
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
    for old in OLD_REPLIES:
        engine.record_bot_reply("group:1", old)
    # 模拟服务重启：内存里的 recent_replies 清空，落盘历史仍在。
    engine._recent_replies.clear()

    dump = f"{OLD_REPLIES[0]}{OLD_REPLIES[1]}早啊，今天终于舍得冒泡啦？"
    assert engine._repeats_recent_reply("group:1", "哎呀，是我睡糊涂了", dump) is True


def test_failed_rewrite_keeps_a_sendable_reply(tmp_path, monkeypatch) -> None:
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
    for old in OLD_REPLIES:
        engine.record_bot_reply("group:1", old)
    monkeypatch.setattr(engine, "_needs_rewrite", lambda *args, **kwargs: False)
    dump = f"{OLD_REPLIES[0]}{OLD_REPLIES[1]}早啊，今天终于舍得冒泡啦？"
    calls = {"count": 0}

    async def flaky_guarded_api(*args, **kwargs):
        calls["count"] += 1
        if calls["count"] == 1:
            return dump
        # 第二次（重写）失败：不能让已经拿到的内容整条丢掉。
        raise RuntimeError("重写失败")

    monkeypatch.setattr(engine, "_reply_with_guarded_api", flaky_guarded_api)
    reply = asyncio.run(
        engine.reply("group:1", "@亚托莉 哎呀，是我睡糊涂了", nickname="群友")
    )

    assert reply
    assert "猫粮" not in reply
    assert "小蓝" not in reply


def test_group_history_is_injected_as_transcript_not_assistant_turns(tmp_path) -> None:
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
    engine.record_bot_reply("group:1", "旧回复：电喷是中型穿甲，穿甲三级。")
    captured: dict[str, object] = {}

    async def fake_post(client, headers, payload):
        captured.update(payload)
        return {"choices": [{"message": {"content": "在。"}}]}

    engine._post_chat_completion = fake_post
    asyncio.run(
        engine._reply_with_api(
            "group:1",
            "@亚托莉 在吗",
            "群友",
            profile_id="group:1:user:10002",
            allow_reply_voice=False,
        )
    )

    messages = captured["messages"]
    assert all(message.get("role") != "assistant" for message in messages)
    assert any(
        "旧回复：电喷是中型穿甲" in str(message.get("content") or "")
        for message in messages
    )
    # 记录里的“亚托莉: …”必须被说明成机器人自己，否则小模型会把她当第三个群友。
    assert any(
        "“亚托莉”就是你自己" in str(message.get("content") or "")
        for message in messages
    )


def test_engine_strips_persisted_history_dump_after_restart(tmp_path, monkeypatch) -> None:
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
    for old in OLD_REPLIES:
        engine.record_bot_reply("group:1", old)
    engine._recent_replies.clear()

    dump = f"{OLD_REPLIES[0]}{OLD_REPLIES[1]}早啊，今天终于舍得冒泡啦？"

    async def fake_guarded_api(*args, **kwargs):
        return dump

    monkeypatch.setattr(engine, "_reply_with_guarded_api", fake_guarded_api)
    reply = asyncio.run(
        engine.reply("group:1", "哎呀，是我睡糊涂了", nickname="群友")
    )

    assert "猫粮再贵" not in reply
    assert "小蓝主打便宜" not in reply
    assert reply.strip()


def test_history_dump_is_detected_by_structure() -> None:
    dump = (
        "早啊。今天终于舍得冒泡啦？昨晚不会又熬到很晚吧。"
        "现在是晚上 11 点 11 分，星期四。你还没睡呀？"
        "电喷 ARC-12“雷霆”是中型穿甲，也就是穿甲 3 级。"
        "早上好？都下午两点了，你这“早上”也太长了吧。"
        "笨蛋，睡糊涂也不是什么大罪过啦。"
    )
    assert _looks_like_history_dump(dump) is True


def test_normal_long_hd2_reply_is_not_a_history_dump() -> None:
    reply = (
        "鸟喷“破裂者（SG-225）”是轻型穿甲，也就是穿甲 2 级，高燃版也一样。"
        "打虫群和轻甲目标够用；要说更稳的，电喷 ARC-12“雷霆”是中型穿甲，"
        "穿甲 3 级，打带甲单位更合适。数据图已经给你调出来了，自己看。"
    )
    assert _looks_like_history_dump(reply) is False


def test_group_visual_turn_keeps_real_roles(tmp_path) -> None:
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
    engine.record_bot_reply("group:1", "这张图是鸟喷的数据。")
    captured: dict[str, object] = {}

    async def fake_post(client, headers, payload):
        captured.update(payload)
        return {"choices": [{"message": {"content": "这是鸟喷。"}}]}

    engine._post_chat_completion = fake_post
    visual = ToolAnalysisResult(
        category="游戏",
        style="自然",
        findings=["图片内容分析：鸟喷数据图"],
        read_level="full_content",
        visual_data=b"image",
        visual_source="current.jpg",
        visual_kind="image",
    )
    asyncio.run(
        engine._reply_with_api(
            "group:1",
            "这张是啥",
            "群友",
            profile_id="group:1:user:10002",
            tool_context=visual,
            allow_reply_voice=False,
        )
    )

    messages = captured["messages"]
    assert any(message.get("role") == "assistant" for message in messages)
    assert any(
        "这张图是鸟喷的数据" in str(message.get("content") or "")
        for message in messages
    )


def test_degenerate_repetition_and_citation_markup_are_flagged() -> None:
    garbage = (
        "我我查到一些相关案例了！ 绝地潜兵2的 Mod 确实存在 查到一些相关案例了！ "
        "绝地潜兵2的 Mod 确实存在 「房主生效、客机不生效」 的情况，而且不一定是安装错误。"
        "关键在于 Mod 的运行逻辑： 有些只在房主端执行，有些只修改本地客户端，"
        "还有些需要专门实现主客机同步。例如，2026 年的几个 Mod 已经明确区分了 Host 和 Client 模式。"
        " <Cite refs=[\"turn546932search3\",\"turn546932search9\"]/>"
        "我我把原因归成四类： 1、房主 把原因归成四类： 1、房主权威逻辑： "
        "修改敌人生成、任务状态、主权威逻辑： 修改敌人生成、任务状态、全局机制的 Mod，"
        "可能只读取房主的游戏状态。 2、客户端没有安装： 有些 Mod 必须每个玩家单独"
        "全局机制的 Mod，可能只读取房主的游戏状态。 2、客户端没有安装： 有些 Mod 必须每个玩家单独安装，"
        "才能在自己的客户端生效。 3、没有主客机同步： Mod 修改了本地数据，却没有处理网络同步，"
        "导致房主看得到，客机看不到。 4、加载器或版本不兼容： 尤其要检查 Bingus Shared Loader、MDL3 等前置。"
    )
    assert "引用标记" in _reply_degeneration_reason(garbage)


def test_normal_long_hd2_reply_is_not_degenerate() -> None:
    reply = (
        "绝地潜兵2的 Mod 分房主端和客户端很正常。先看是不是只有房主执行了逻辑，"
        "再看客机有没有装同一个 Mod，最后检查双方版本和加载器是否一致。"
        "如果 Mod 改了敌人刷新或任务状态，本来就得由房主同步给客机；"
        "只改本地界面或音效的 Mod，反而每个玩家各装各的就行。"
    )
    assert _reply_degeneration_reason(reply) == ""


def test_reply_echoing_old_assistant_messages_is_flagged() -> None:
    old = "去吧去吧，可别再跟昨天一样修到彻底没电。要是又被那烂代码气到，随时回来找高性能的我吐槽，听到没？"
    reply = old + "房主和客机都要装同一个 Mod，再看版本和加载器是否一致。"
    assert _reply_echoes_old_messages(reply, [old]) is True
    assert _reply_echoes_old_messages("房主和客机都要装同一个 Mod，再看版本和加载器是否一致。", [old]) is False


def test_guarded_api_retries_degenerate_output(tmp_path, monkeypatch) -> None:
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
        chat_quality_retries=1,
    )
    engine = AtriReplyEngine(config)
    garbage = (
        "我我查到一些相关案例了！ 绝地潜兵2的 Mod 确实存在 查到一些相关案例了！ "
        "绝地潜兵2的 Mod 确实存在 「房主生效、客机不生效」 的情况，而且不一定是安装错误。"
        "关键在于 Mod 的运行逻辑： 有些只在房主端执行，有些只修改本地客户端，"
        "还有些需要专门实现主客机同步。例如，2026 年的几个 Mod 已经明确区分了 Host 和 Client 模式。"
        " <Cite refs=[\"turn546932search3\",\"turn546932search9\"]/>"
        "我我把原因归成四类： 1、房主 把原因归成四类： 1、房主权威逻辑： "
        "修改敌人生成、任务状态、主权威逻辑： 修改敌人生成、任务状态、全局机制的 Mod，"
        "可能只读取房主的游戏状态。 2、客户端没有安装： 有些 Mod 必须每个玩家单独"
        "全局机制的 Mod，可能只读取房主的游戏状态。 2、客户端没有安装： 有些 Mod 必须每个玩家单独安装，"
        "才能在自己的客户端生效。 3、没有主客机同步： Mod 修改了本地数据，却没有处理网络同步，"
        "导致房主看得到，客机看不到。 4、加载器或版本不兼容： 尤其要检查 Bingus Shared Loader、MDL3 等前置。"
    )
    calls = {"count": 0}

    async def flaky_api(*args, **kwargs):
        calls["count"] += 1
        if calls["count"] == 1:
            return garbage
        return "房主和客机都要装同一个 Mod，再检查版本和加载器是否一致。"

    monkeypatch.setattr(engine, "_reply_with_api", flaky_api)
    reply = asyncio.run(
        engine._reply_with_guarded_api("private:1", "帮我搜一下绝地潜兵2 mod", "主人")
    )
    assert calls["count"] == 2
    assert "<Cite" not in reply
    assert "房主和客机都要装" in reply


def test_plain_html_cite_explanation_is_not_flagged() -> None:
    reply = "HTML 里的引用标签写成 <cite>书名</cite> 就行，一般放在引文后面。"
    assert _reply_degeneration_reason(reply) == ""
