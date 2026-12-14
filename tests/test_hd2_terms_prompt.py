from __future__ import annotations

from types import SimpleNamespace

import pytest

from atri_qq_bot.persona.hd2_terms import (
    HD2_TERMS_PROMPT,
    _alias_tokens,
    hd2_terms_prompt,
    mentions_hd2_context,
    should_inject_hd2_terms,
)


def test_prompt_asset_covers_core_slang():
    # 小抄必须真的收录群聊高频词，否则注入了也等于没给资料。
    assert "补给背包｜" in HD2_TERMS_PROMPT
    assert "补包" in HD2_TERMS_PROMPT
    assert "电狗" in HD2_TERMS_PROMPT
    # 只带聊天需要的字段：不能把审阅元数据、来源链接之类的内部信息塞进去。
    assert "review_state" not in HD2_TERMS_PROMPT
    assert "http" not in HD2_TERMS_PROMPT


def test_prompt_asset_stays_compact():
    # 整篇会随消息注入，超出预算就会挤占对话上下文。
    assert 3000 < len(HD2_TERMS_PROMPT) < 12000
    rows = [line for line in HD2_TERMS_PROMPT.splitlines() if line.startswith("- ")]
    assert len(rows) >= 200


def test_alias_tokens_drop_single_char_slang():
    tokens = _alias_tokens()
    assert tokens, "俗称表没有加载出来"
    assert all(len(token) >= 2 for token in tokens)


@pytest.mark.parametrize(
    "text",
    [
        "补包还有吗",
        "这版本电弧是不是废了",
        "HD2 战备推荐一套",
        "鸟喷打虫子怎么样",
        "今晚带跳包还是护盾",
        "潜兵现在哪个赛季",
    ],
)
def test_injects_when_hd2_context_present(text):
    assert mentions_hd2_context(text) is True


@pytest.mark.parametrize(
    "text",
    [
        "今天好累",
        "我的狗生病了",
        "晚饭吃什么",
        "明天要上班",
        "这个天气真难受",
        "",
    ],
)
def test_skips_unrelated_chat(text):
    assert mentions_hd2_context(text) is False


def test_switch_off_disables_injection():
    off = SimpleNamespace(hd2_terms_prompt_enabled=False)
    on = SimpleNamespace(hd2_terms_prompt_enabled=True)
    assert hd2_terms_prompt(off) == ""
    assert should_inject_hd2_terms("补包还有吗", off) is False
    assert should_inject_hd2_terms("补包还有吗", on) is True
    # 没有配置对象时按默认开启处理，兼容测试替身。
    assert should_inject_hd2_terms("补包还有吗") is True

def test_prompt_includes_chat_extras():
    # 真实群聊里的统称、难度写法和新武器不在俗称表里，必须由补充段兜住。
    assert "老资历｜" in HD2_TERMS_PROMPT
    assert "N1–N10" in HD2_TERMS_PROMPT
    assert "LAS-22 切变" in HD2_TERMS_PROMPT
    # 大狗有两个指代，必须把「老资历在场＝猎犬」这条判断写进去。
    assert "大狗｜" in HD2_TERMS_PROMPT
    assert "没有老资历，大狗才是移动工厂" in HD2_TERMS_PROMPT


@pytest.mark.parametrize(
    "text",
    ["老资历又来了", "四五个老资历堵门", "手里只有一把切变"],
)
def test_injects_on_extra_slang(text):
    assert mentions_hd2_context(text) is True


@pytest.mark.parametrize("text", ["N4 又坐牢了", "n10 单通", "N1 也有人翻车"])
def test_injects_on_difficulty_shorthand(text):
    assert mentions_hd2_context(text) is True


@pytest.mark.parametrize("text", ["版本 8.0.0 更新了", "这是我第 4 次", "not4u"])
def test_skips_difficulty_lookalike(text):
    # 普通数字和英文缩写不该被当难度；N+数字本身按难度理解，
    # 代价是极少数「N4 号楼」式的地址会多注入一次（可接受的漏判）。
    assert mentions_hd2_context(text) is False


def test_big_dog_alone_is_not_a_gate_token():
    # 「大狗」平时也会指真狗，不能当强信号；群里靠白名单常驻注入覆盖。
    assert mentions_hd2_context("大狗又堵在街口了") is False
    config = SimpleNamespace(hd2_terms_prompt_enabled=True, hd2_terms_group_ids=(1051645731,))
    assert should_inject_hd2_terms("大狗又堵在街口了", config, "group:1051645731") is True


def test_group_whitelist_bypasses_keyword_gate():
    config = SimpleNamespace(hd2_terms_prompt_enabled=True, hd2_terms_group_ids=(1051645731,))
    plain = "狗又把我夹住了，退都退不回去"
    assert mentions_hd2_context(plain) is False
    assert should_inject_hd2_terms(plain, config, "group:1051645731") is True
    # 不在白名单的群和私聊仍要过关键词门。
    assert should_inject_hd2_terms(plain, config, "group:123456") is False
    assert should_inject_hd2_terms(plain, config, "private:3534721884") is False
    # 白名单不越过总开关。
    off = SimpleNamespace(hd2_terms_prompt_enabled=False, hd2_terms_group_ids=(1051645731,))
    assert should_inject_hd2_terms(plain, off, "group:1051645731") is False
