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