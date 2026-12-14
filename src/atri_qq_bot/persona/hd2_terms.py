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
import re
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
_EXTRAS_ASSET = "helldivers/assets/chat_terms_extras.json"
_MIN_ALIAS_LEN = 2
_MAX_ALIAS_LEN = 24

# 群里说难度只写「N4」「n10」，不加边界会把「N4」误吞进英文单词里。
_DIFFICULTY_PATTERN = re.compile(r"(?<![a-z0-9])n(?:10|[1-9])(?![0-9])")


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


@lru_cache(maxsize=1)
def _extras_tokens() -> frozenset[str]:
    """补充条目里声明的关键词（统称、新装备俗称）。"""

    try:
        text = files("atri_qq_bot").joinpath(_EXTRAS_ASSET).read_text(encoding="utf-8")
        payload = json.loads(text)
    except (OSError, ValueError):
        return frozenset()
    keywords = payload.get("keywords") if isinstance(payload, dict) else None
    if not isinstance(keywords, list):
        return frozenset()
    tokens = set()
    for item in keywords:
        if not isinstance(item, str):
            continue
        normalized = normalize_query(item)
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
    if _DIFFICULTY_PATTERN.search(folded):
        return True
    normalized = normalize_query(raw)
    if not normalized:
        return False
    if any(token in normalized for token in _extras_tokens()):
        return True
    return any(token in normalized for token in _alias_tokens())


def hd2_terms_prompt(config: Any | None = None) -> str:
    """返回要注入的小抄正文；开关关闭时返回空串。"""

    if config is not None and not bool(
        getattr(config, "hd2_terms_prompt_enabled", True)
    ):
        return ""
    return HD2_TERMS_PROMPT


def _group_ids(config: Any | None) -> frozenset[str]:
    """白名单群号，统一成 ``group:<id>`` 形式的字符串。"""

    ids = getattr(config, "hd2_terms_group_ids", ()) or ()
    return frozenset(f"group:{int(item)}" for item in ids if str(item).strip())


def should_inject_hd2_terms(
    text: str,
    config: Any | None = None,
    conversation_id: str | None = None,
) -> bool:
    """是否注入小抄。

    白名单群直接常驻注入：真实群聊里聊 HD2 往往是「狗又把我夹住了」这种
    一个字都不沾游戏名的句子，任何关键词门都会漏。其余会话仍走关键词门。
    """

    if not hd2_terms_prompt(config):
        return False
    if conversation_id and str(conversation_id).strip() in _group_ids(config):
        return True
    return mentions_hd2_context(text)