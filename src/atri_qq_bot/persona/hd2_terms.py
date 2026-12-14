"""HD2 术语小抄的按需注入。

和 ``helldivers/core/chat_glossary.py`` 那套离线匹配不同：这里不做实体识别、
不产出置信度，只回答一个问题——**这条消息像不像在聊 HD2**。像就把整份
术语小抄塞进系统提示，让模型自己用语义把俗称对到装备上；不像就一个字都
不加，避免无关闲聊被人设以外的资料稀释。

设计取舍：门控只允许漏判（少注入一次），不允许把普通话题误判成 HD2 语境。
所以关键词表刻意收窄，俗称扫描也只认长度 >= 2 的别名。
"""

from __future__ import annotations

import json
from functools import lru_cache
from importlib.resources import files
from typing import Any

from ..helldivers.clients.arsenal_client import normalize_query
from ..prompting import load_prompt

HD2_TERMS_PROMPT = load_prompt("hd2_terms")

# 只放不会出现在别的语境里的强信号词；「护甲」「手雷」「机器人」这类通用词
# 故意不进表，靠下面的俗称扫描兜底。
HD2_CONTEXT_KEYWORDS = (
    "hd2",
    "helldivers",
    "绝地潜兵",
    "绝地战兵",
    "潜兵",
    "超级地球",
    "战略配备",
    "战备",
    "虫族",
    "自动机",
    "光能者",
    "冻肉",
)

_ALIAS_ASSET = "helldivers/assets/community_aliases_zh.json"
_MIN_ALIAS_LEN = 2
_MAX_ALIAS_LEN = 24


@lru_cache(maxsize=1)
def _alias_tokens() -> frozenset[str]:
    """俗称的规范化集合，用于廉价子串扫描。"""

    try:
        text = files("atri_qq_bot").joinpath(_ALIAS_ASSET).read_text(encoding="utf-8")
        payload = json.loads(text)
    except (OSError, ValueError):
        return frozenset()
    entries = payload.get("entries") if isinstance(payload, dict) else None
    if not isinstance(entries, list):
        return frozenset()
    tokens = set()
    for row in entries:
        if not isinstance(row, dict):
            continue
        for alias in row.get("aliases") or []:
            if not isinstance(alias, str):
                continue
            normalized = normalize_query(alias)
            if _MIN_ALIAS_LEN <= len(normalized) <= _MAX_ALIAS_LEN:
                tokens.add(normalized)
    return frozenset(tokens)


def mentions_hd2_context(text: str) -> bool:
    """判断文本是否需要带上 HD2 术语小抄。"""

    raw = str(text or "").strip()
    if not raw:
        return False
    folded = raw.casefold()
    if any(keyword in folded for keyword in HD2_CONTEXT_KEYWORDS):
        return True
    normalized = normalize_query(raw)
    if not normalized:
        return False
    return any(token in normalized for token in _alias_tokens())


def hd2_terms_prompt(config: Any | None = None) -> str:
    """返回要注入的小抄正文；开关关闭时返回空串。"""

    if config is not None and not bool(
        getattr(config, "hd2_terms_prompt_enabled", True)
    ):
        return ""
    return HD2_TERMS_PROMPT


def should_inject_hd2_terms(text: str, config: Any | None = None) -> bool:
    return bool(hd2_terms_prompt(config)) and mentions_hd2_context(text)