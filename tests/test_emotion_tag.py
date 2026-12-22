"""模型同轮自报情绪标签驱动表情的单元测试。

覆盖：
- 内部情绪标签的提取与剥离（含非法/缺失/neutral/大小写容错）；
- StickerManager.choose 优先使用标签，标签缺失或 neutral 时回退关键词检测；
- build_outgoing_messages 透传情绪标签；
- _finalize_reply 剥离标签并暂存，OneBot 层经 consume_emotion_label 取出。

本地无 .env、不直连中转站，不发起真实模型调用。
"""
from __future__ import annotations

from types import SimpleNamespace

from atri_qq_bot.config import BotConfig
from atri_qq_bot.message_plan import build_outgoing_messages
from atri_qq_bot.persona import AtriReplyEngine
from atri_qq_bot.persona.reply_rules import _extract_emotion_tag
from atri_qq_bot.sticker_parts.core import DEFAULT_EMOTION_KEYWORDS
from atri_qq_bot.stickers import StickerManager


# --- 纯函数：标签提取与剥离 ---


def test_extract_emotion_tag_returns_label_and_strips_marker() -> None:
    label, cleaned = _extract_emotion_tag("哼，谁笨了。\n[[emotion:pout]]")

    assert label == "pout"
    assert "[[emotion:" not in cleaned
    assert "pout" not in cleaned
    assert cleaned.strip() == "哼，谁笨了。"


def test_extract_emotion_tag_without_marker_returns_empty_label() -> None:
    label, cleaned = _extract_emotion_tag("普通一句话")

    assert label == ""
    assert cleaned == "普通一句话"


def test_extract_emotion_tag_ignores_unknown_label_but_still_strips() -> None:
    label, cleaned = _extract_emotion_tag("正文内容\n[[emotion:zzz]]")

    assert label == ""
    assert "[[emotion:" not in cleaned
    assert cleaned.strip() == "正文内容"


def test_extract_emotion_tag_accepts_neutral() -> None:
    label, cleaned = _extract_emotion_tag("平淡一句\n[[emotion:neutral]]")

    assert label == "neutral"
    assert "[[emotion:" not in cleaned


def test_extract_emotion_tag_tolerates_case_and_spaces() -> None:
    label, cleaned = _extract_emotion_tag("正文\n[[ EMOTION : Happy ]]")

    assert label == "happy"
    assert "[[emotion:" not in cleaned


def test_extract_emotion_tag_normalizes_leet_label() -> None:
    label, cleaned = _extract_emotion_tag("正文内容\n[[emotion:t34s1ng]]")

    assert label == "teasing"
    assert "[[emotion:" not in cleaned
    assert cleaned.strip() == "正文内容"


def test_extract_emotion_tag_normalizes_padded_punctuated_label() -> None:
    label, cleaned = _extract_emotion_tag("正文\n[[ emotion : T34S1NG! ]]")

    assert label == "teasing"
    assert "[[emotion:" not in cleaned


def test_extract_emotion_tag_keeps_unknown_normalized_label_stripped() -> None:
    label, cleaned = _extract_emotion_tag("正文\n[[emotion:t34s9ng]]")

    assert label == ""
    assert "[[emotion:" not in cleaned
    assert cleaned.strip() == "正文"


def test_extract_emotion_tag_uses_last_valid_when_later_token_invalid() -> None:
    label, cleaned = _extract_emotion_tag(
        "正文\n[[emotion:t34s1ng]]\n[[emotion:zzz]]"
    )

    assert label == "teasing"
    assert "[[emotion:" not in cleaned
    assert cleaned.strip() == "正文"


def test_extract_emotion_tag_strips_dangling_truncated_marker() -> None:
    label, cleaned = _extract_emotion_tag("正文\n[[emotion:teas")

    assert label == ""
    assert "[[emotion" not in cleaned
    assert cleaned.strip() == "正文"


# --- choose：标签优先于关键词 ---


def _manager(tmp_path) -> StickerManager:
    return StickerManager(tmp_path / "stickers")


def test_choose_suppresses_tag_contradicted_by_words(tmp_path) -> None:
    manager = _manager(tmp_path)

    # The reply itself carries strong happy evidence ("哈哈") while the tag
    # says pout: the tag is contradicted and the expression is suppressed
    # instead of sending a mismatched face.
    choice = manager.choose(
        "哈哈你好笨",
        "哈哈，谁笨了",
        chance=1.0,
        cooldown_seconds=0,
        emotion_override="pout",
    )

    assert choice is None


def test_choose_accepts_evidence_backed_tag(tmp_path) -> None:
    manager = _manager(tmp_path)

    choice = manager.choose(
        "哈哈你好笨",
        "哼哒，谁笨了",
        chance=1.0,
        cooldown_seconds=0,
        emotion_override="pout",
    )

    assert choice is not None
    # The reply itself contains the pout keyword "哼哒": the tag is supported
    # and wins over the user-side happy evidence.
    assert choice.emotion == "pout"


def test_choose_without_override_uses_reply_emotion(tmp_path) -> None:
    manager = _manager(tmp_path)

    # 用户说“哈哈你好笨”不代表亚托莉也在开心；她回“哼哒”才是这轮
    # 真正要配的表情，无标签兜底不能镜像用户情绪。
    choice = manager.choose(
        "哈哈你好笨",
        "哼哒，谁笨了",
        chance=1.0,
        cooldown_seconds=0,
    )

    assert choice is not None
    assert choice.emotion == "pout"


def test_choose_without_override_does_not_mirror_user_anger(tmp_path) -> None:
    manager = _manager(tmp_path)

    # 用户生气，但亚托莉在安抚和接活：这轮应配 comfort，而不是 angry。
    choice = manager.choose(
        "气死我了",
        "别急，我帮你看看怎么回事。",
        chance=1.0,
        cooldown_seconds=0,
    )

    assert choice is not None
    assert choice.emotion == "comfort"


def test_choose_neutral_override_falls_back_to_reply_emotion(tmp_path) -> None:
    manager = _manager(tmp_path)

    choice = manager.choose(
        "哈哈你好笨",
        "哼哒，谁笨了",
        chance=1.0,
        cooldown_seconds=0,
        emotion_override="neutral",
    )

    assert choice is not None
    assert choice.emotion == "pout"


def test_choose_invalid_override_falls_back_to_reply_emotion(tmp_path) -> None:
    manager = _manager(tmp_path)

    choice = manager.choose(
        "他们又欺负你了？",
        "气死我了，我站你这边",
        chance=1.0,
        cooldown_seconds=0,
        emotion_override="not-a-real-emotion",
    )

    assert choice is not None
    assert choice.emotion == "angry"


def test_choose_rejects_angry_tag_for_neutral_reply(tmp_path) -> None:
    manager = _manager(tmp_path)

    # 分享网站、确认需求时，回复本身没有任何生气证据；模型即使误报 angry
    # 也不能直接拿去 angry 目录随机抽图。
    choice = manager.choose(
        "https://example.com 这个网站你可以看看",
        "这个网站我认得，你发这个是打算让我帮你查点什么？",
        chance=1.0,
        cooldown_seconds=0,
        emotion_override="angry",
    )

    assert choice is None
    assert manager.validate_emotion_tag(
        "angry",
        "这个网站你可以看看",
        "这个网站我认得，你发这个是打算让我帮你查点什么？",
    ) == "neutral"


def test_choose_does_not_mirror_user_anger(tmp_path) -> None:
    manager = _manager(tmp_path)

    # 用户生气不代表亚托莉也在生气；她这句是在安抚和接活。
    choice = manager.choose(
        "气死我了",
        "别急，我帮你看看怎么回事。",
        chance=1.0,
        cooldown_seconds=0,
        emotion_override="angry",
    )

    assert choice is None


def test_choose_accepts_angry_tag_with_reply_evidence(tmp_path) -> None:
    manager = _manager(tmp_path)

    choice = manager.choose(
        "他们又欺负你了？",
        "气死我了，我帮你骂回去。",
        chance=1.0,
        cooldown_seconds=0,
        emotion_override="angry",
    )

    assert choice is not None
    assert choice.emotion == "angry"


def test_validate_strong_tag_uses_reply_text_not_user_text(tmp_path) -> None:
    manager = _manager(tmp_path)

    assert manager.validate_emotion_tag(
        "angry", "气死我了", "我帮你看看怎么回事。"
    ) == "neutral"
    assert manager.validate_emotion_tag(
        "angry", "他们又欺负你了？", "气死我了，我帮你骂回去。"
    ) == "angry"


# --- build_outgoing_messages：透传标签 ---


def _builder_config() -> SimpleNamespace:
    return SimpleNamespace(
        message_split_max_parts=3,
        message_split_max_chars=120,
        sticker_chance=1.0,
        sticker_cooldown_seconds=0,
    )


def test_build_outgoing_messages_passes_emotion_label(tmp_path) -> None:
    manager = _manager(tmp_path)
    config = _builder_config()

    messages = build_outgoing_messages(
        "哼，谁笨了",
        "哈哈你好笨",
        manager,
        config,
        None,
        emotion_label="pout",
    )

    # 文本气泡里不应残留内部标签。
    text = "".join(part.content for part in messages if part.kind == "text")
    assert "[[emotion:" not in text


# --- _finalize_reply：剥离标签并暂存，供 OneBot 消费 ---


def _engine(tmp_path) -> AtriReplyEngine:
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
    return AtriReplyEngine(config)


def test_finalize_reply_strips_tag_and_stores_pending_emotion(tmp_path) -> None:
    engine = _engine(tmp_path)

    final = engine._finalize_reply(
        "private:1",
        "你好笨",
        "哼，谁笨了。\n[[emotion:pout]]",
        strict_quality=False,
    )

    assert "[[emotion:" not in final
    assert engine.consume_emotion_label("private:1") == "pout"
    # 消费后即清空，不残留。
    assert engine.consume_emotion_label("private:1") == ""


def test_finalize_reply_normalizes_leet_tag_without_leaking(tmp_path) -> None:
    engine = _engine(tmp_path)

    final = engine._finalize_reply(
        "private:1",
        "你是不是闲得慌",
        "哼，谁像你那么无聊。\n[[emotion:t34s1ng]]",
        strict_quality=False,
    )

    assert "[[emotion:" not in final
    assert "t34s1ng" not in final
    assert engine.consume_emotion_label("private:1") == "teasing"


def test_finalize_reply_without_tag_leaves_empty_pending(tmp_path) -> None:
    engine = _engine(tmp_path)

    final = engine._finalize_reply(
        "private:1",
        "在吗",
        "我在，有什么事直接说。",
        strict_quality=False,
    )

    assert "[[emotion:" not in final
    assert engine.consume_emotion_label("private:1") == ""


# --- 词表误判回归：自称口头禅、问候语与傲娇短句 ---


def test_proud_keywords_exclude_persona_catchphrase() -> None:
    # 「高性能」「亚托莉」是自称口头禅和名字，不是自豪证据；
    # 留在词表里会让每句自我介绍都变成 proud 强证据，否决其他标签。
    keywords = DEFAULT_EMOTION_KEYWORDS["proud"]

    assert "高性能" not in keywords
    assert "亚托莉" not in keywords


def test_high_performance_line_does_not_block_teasing(tmp_path) -> None:
    manager = _manager(tmp_path)

    # 生产日志里最常见的误拒：一句自我介绍把 teasing 标签否决掉。
    assert manager.validate_emotion_tag(
        "teasing",
        "你才是玩具呢",
        "本机可是高性能的机器人少女，别拿几块钱的玩具跟我比。",
    ) == "teasing"


def test_proud_tag_needs_real_boast_evidence(tmp_path) -> None:
    manager = _manager(tmp_path)

    assert manager.validate_emotion_tag(
        "proud",
        "",
        "本机可是高性能的机器人少女。",
    ) == "neutral"
    assert manager.validate_emotion_tag(
        "proud",
        "",
        "厉害吧，本机一次就启动了。",
    ) == "proud"


def test_greeting_hao_ya_does_not_count_as_happy(tmp_path) -> None:
    manager = _manager(tmp_path)

    assert manager.validate_emotion_tag("happy", "", "晚上好呀。") == "neutral"
    assert manager.validate_emotion_tag(
        "teasing", "", "晚上好呀。哼，今天还算有礼貌嘛。"
    ) == "teasing"


def test_pout_tag_trusted_without_keyword(tmp_path) -> None:
    manager = _manager(tmp_path)

    # 傲娇短句没有固定词表，不能因为「没自证」就把 pout 全部拒掉。
    choice = manager.choose(
        "你才是赛博女儿吧",
        "喂！说谁是赛博女儿呢，本机明明是高性能的机器人少女。",
        chance=1.0,
        cooldown_seconds=0,
        emotion_override="pout",
    )

    assert choice is not None
    assert choice.emotion == "pout"


def test_pout_tag_still_suppressed_by_other_emotion(tmp_path) -> None:
    manager = _manager(tmp_path)

    # 降级成弱标签不等于无条件采信：回复里出现别的情绪的强证据照样否决。
    choice = manager.choose(
        "你才是赛博女儿吧",
        "哈哈哈，本机才不生气呢。",
        chance=1.0,
        cooldown_seconds=0,
        emotion_override="pout",
    )

    assert choice is None


def test_pout_tag_accepts_tsundere_denial_phrase(tmp_path) -> None:
    manager = _manager(tmp_path)

    # 「才不是」是最常见的傲娇否认口吻，pout 标签不能反过来被
    # teasing 的同词证据否决。
    assert manager.validate_emotion_tag(
        "pout", "", "喂！这叫高性能机器人的从容，才不是什么本事！"
    ) == "pout"


# --- 技术语境误判：方式副词「怎么」与故障「崩溃」 ---


def test_how_to_phrase_is_not_confusion_evidence() -> None:
    from atri_qq_bot.sticker_parts.core import (
        DEFAULT_EMOTION_KEYWORDS,
        collect_emotion_evidence,
    )

    # 「告诉你怎么做」「该怎么选」里的「怎么」是方式副词，不是困惑。
    for text in (
        "既然告诉你怎么做了，还不快去做。",
        "这个方案应该怎么选？",
    ):
        evidence = collect_emotion_evidence(text, DEFAULT_EMOTION_KEYWORDS)
        assert evidence["confused"]["strong"] == 0, text

    # 真正的疑惑句式仍然要能命中。
    evidence = collect_emotion_evidence("这是怎么回事？", DEFAULT_EMOTION_KEYWORDS)
    assert evidence["confused"]["strong"] >= 1


def test_process_crash_is_not_comfort_evidence() -> None:
    from atri_qq_bot.sticker_parts.core import (
        DEFAULT_EMOTION_KEYWORDS,
        collect_emotion_evidence,
    )

    # 进程/游戏崩溃说的是故障，不是她的情绪崩溃。
    for text in (
        "游戏进程崩溃了，重启试试。",
        "服务器崩溃以后会自动拉起。",
    ):
        evidence = collect_emotion_evidence(text, DEFAULT_EMOTION_KEYWORDS)
        assert evidence["comfort"]["strong"] == 0, text

    # 情绪崩溃仍然保留。
    evidence = collect_emotion_evidence("我真的要崩溃了。", DEFAULT_EMOTION_KEYWORDS)
    assert evidence["comfort"]["strong"] >= 1


def test_pout_survives_technical_sentence(tmp_path) -> None:
    manager = _manager(tmp_path)

    assert manager.validate_emotion_tag(
        "pout", "", "而且本机哪有半夜随便崩溃，那最多也就是重启一下。"
    ) == "pout"
    assert manager.validate_emotion_tag(
        "teasing", "", "看来是进程卡死没退干净呢，还不快去任务管理器看看。"
    ) == "teasing"
