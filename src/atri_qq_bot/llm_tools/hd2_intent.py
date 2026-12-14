"""Helldivers 自然语言工具的意图归一与斜杠重建。

本模块只负责把 LLM 工具调用的结构化参数（command + argument）校验、归一，
并重建出一条标准斜杠命令文本，再交给已有的 ``HelldiversBridge.handle``
解析执行。这样自然语言链路与斜杠链路复用同一套命令分发、别名和参数校验，
不会出现两套实现漂移。

设计要点：
- ``HD2_CANONICAL_COMMANDS`` 每个功能只暴露一个"规范命令词"，避免模型在
  一堆别名里乱选；这些词都能在 bridge 的 ``_COMMANDS`` 中直接命中。
- 只有需要实体的 4 个功能（战线/星球/wiki/军需簿）允许带 argument，
  其余功能的 argument 必须为空。
"""

from __future__ import annotations

import re
from functools import lru_cache

from ..helldivers.core.glossary import (
    ENEMY_NAMES,
    PLANET_NAMES,
    STRATAGEM_NAMES,
    normalize_planet_name,
)
from ..helldivers.core.war_state import FACTION_ALIASES, FACTION_CN

# 22 个功能各自的规范命令词。顺序与 help_text 的分组大致对应，便于人工核对。
# 每个字符串都必须是 HelldiversBridge._COMMANDS 中真实存在的 key。
HD2_CANONICAL_COMMANDS: tuple[str, ...] = (
    # 帮助 / 系统
    "hd2",
    "hd2help",
    "hd2ping",
    # 战况图片卡片
    "dashboard",
    "hd2stats",
    "order",
    "map",
    "global_events",
    "warfront",
    "planet",
    "dss",
    "steam",
    # 文本 / 外部资讯
    "wiki",
    "hd2data",
    # 网页截图 / 快报
    "hd2news",
    "companion",
    "hd2refresh",
    "银河快报",
    # 订阅 / 退订
    "hd2news订阅",
    "hd2news退订",
    "银河快报订阅",
    "银河快报退订",
)

# 需要从自然语句里抽取实体的功能：参数缺失时无法执行，必须显式报错让模型补全。
# 对应 bridge 中读取 args 的命令：战线（阵营）、星球（名称/编号/链接）、
# wiki（关键词）、军需簿（武器/护甲/敌人名称）。
HD2_ARGUMENT_COMMANDS: frozenset[str] = frozenset(
    {"warfront", "planet", "wiki", "hd2data"}
)

# argument 允许的最大长度，防止模型把整段废话塞进实体里。
_MAX_ARGUMENT_LENGTH = 200

# 结果新鲜度：auto 允许复用几分钟内的同一条结果（用户"再看一眼"也发得出来），
# latest 强制重新出图（数据侧尽量取最新）。
HD2_FRESHNESS_VALUES: tuple[str, ...] = ("auto", "latest")


class HD2IntentError(ValueError):
    """自然语言工具参数无效时抛出，便于上层统一转成工具回执。"""


def normalize_hd2_arguments(arguments: dict[str, object]) -> tuple[str, str]:
    """把工具入参校验并归一为 ``(command, argument)``。

    - command 缺失、不是字符串或不在规范清单内 -> HD2IntentError；
    - 规范命令词大小写不敏感（统一转小写），中文命令词原样保留；
    - argument 统一 strip；需要实体的功能不允许为空，其余功能忽略多余参数。
    """
    if not isinstance(arguments, dict):
        raise HD2IntentError("参数必须是 JSON 对象")

    raw_command = arguments.get("command")
    if not isinstance(raw_command, str) or not raw_command.strip():
        raise HD2IntentError("缺少 command 字段")
    command = raw_command.strip().lower()
    if command not in HD2_CANONICAL_COMMANDS:
        raise HD2IntentError(f"不支持的命令：{command}")

    raw_argument = arguments.get("argument", "")
    argument = raw_argument.strip() if isinstance(raw_argument, str) else ""
    if len(argument) > _MAX_ARGUMENT_LENGTH:
        raise HD2IntentError("argument 过长，请只保留关键名称")

    if command in HD2_ARGUMENT_COMMANDS:
        if not argument:
            raise HD2IntentError(f"/{command} 需要一个名称作为参数")
    else:
        # 无参功能不接受实体，避免模型把闲聊内容误拼进命令。
        argument = ""

    return command, argument


def normalize_hd2_freshness(arguments: dict[str, object]) -> str:
    """读取结果新鲜度参数，缺省或非法值一律回退 ``auto``。

    独立于 ``normalize_hd2_arguments``：freshness 不是命令实体，缺失不能算错，
    更不能因为模型多塞了一个字段就让整条情报查询失败。
    """
    raw = arguments.get("freshness") if isinstance(arguments, dict) else None
    if not isinstance(raw, str):
        return "auto"
    value = raw.strip().lower()
    return value if value in HD2_FRESHNESS_VALUES else "auto"


def normalize_hd2_internal(arguments: dict[str, object]) -> bool:
    """读取静默内部查证开关，缺省或非法值一律回退 ``False``。

    与 freshness 同理：internal 不是命令实体，缺失或类型不对都不能让情报
    查询失败，只在模型显式传 true 时才走不发图的文本事实路径。
    """
    if not isinstance(arguments, dict):
        return False
    return arguments.get("internal") is True


def normalize_hd2_entity(command: str, argument: str) -> str:
    """把同一实体的不同写法归一到同一个键（缓存复用与“是不是同一张图”都靠它）。

    有规范实体的两个命令才做映射，且直接复用 bridge 自己的表，避免两份别名
    各自漂移（``warfront`` 用 ``FACTION_ALIASES``，``planet`` 用官方中文译名
    反查）；``wiki`` / ``hd2data`` 是模糊关键词检索、没有唯一实体，只做空白与
    大小写归一；其余命令的 argument 已被丢弃，走不到这里。
    """
    text = _compact_entity(argument)
    command = str(command or "")
    if command == "warfront":
        return _HD2_FACTION_KEYS.get(text, text)
    if command == "planet":
        # 星球另走官方归一：``erata_prime`` / ``Erata Prime`` / ``艾拉特主星`` /
        # Companion 链接同键。
        return _planet_entity_key(argument, text)
    return text


_PLANET_SLUG_RE = re.compile(r"planets/([^/?#]+)", re.IGNORECASE)
_PLANET_INDEX_SUFFIX_RE = re.compile(r"[_\s]*\(\s*\d+\s*\)$")
_PLANET_INDEX_ONLY_RE = re.compile(
    r"^(?:行星|星球|planet|#)?\s*(\d{1,6})(?:\s*号)?$", re.IGNORECASE
)


def _planet_entity_key(argument: str, fallback: str) -> str:
    """星球实体的归一键：先剥掉 Companion 链接与编号后缀，再查官方译名表。"""
    text = str(argument or "")
    match = _PLANET_SLUG_RE.search(text)
    if match:
        text = _PLANET_INDEX_SUFFIX_RE.sub("", match.group(1))
    key = _compact_entity(normalize_planet_name(text))
    index = _PLANET_INDEX_ONLY_RE.match(key)
    if index:
        # “行星283” / “283号” / “#283” 都是同一个编号查询。
        return index.group(1)
    return _HD2_PLANET_KEYS.get(key, fallback)


def _compact_entity(value: object) -> str:
    """去掉所有空白并统一大小写：``"Erata Prime"`` 与 ``"erata_prime"`` 同键。"""
    return re.sub(r"\s+", "", str(value or "")).casefold()


def _build_faction_keys() -> dict[str, str]:
    """把 bridge 的阵营别名表压成 ``去空白小写写法 -> 规范阵营``。"""
    keys = {
        _compact_entity(alias): str(canonical).casefold()
        for alias, canonical in FACTION_ALIASES.items()
    }
    for standard in ("Terminids", "Automaton", "Illuminate", "Humans"):
        keys.setdefault(_compact_entity(standard), standard.casefold())
    return keys


def _build_planet_keys() -> dict[str, str]:
    """用官方中文译名表做双向归一键：中文名、英文名、``- Void`` 变体同一个键。

    中文译名不唯一时（同名星球/未启用副本，如 ``哈卓毕亚斯``）直接不映射，
    宁可少复用一次，也不能把两颗不同的星球并成一个键。
    """
    keys: dict[str, str] = {}
    conflicts: set[str] = set()
    for english, chinese in PLANET_NAMES.items():
        canonical = _compact_entity(normalize_planet_name(english))
        keys[canonical] = canonical
        chinese_key = _compact_entity(chinese)
        previous = keys.get(chinese_key)
        if previous is None:
            keys[chinese_key] = canonical
        elif previous != canonical:
            conflicts.add(chinese_key)
    for key in conflicts:
        keys.pop(key, None)
    return keys


_HD2_FACTION_KEYS: dict[str, str] = _build_faction_keys()
_HD2_PLANET_KEYS: dict[str, str] = _build_planet_keys()
_HD2_FACTION_CN: dict[str, str] = {
    str(canonical).casefold(): chinese for canonical, chinese in FACTION_CN.items()
}


def hd2_entity_label(command: str, entity: str) -> str:
    """给模型看的实体标签：战线返回「终结族 / Terminids」，其余命令返回空串。

    模型拿到的是工具回执文本，看不到图片内容；不告诉它这一轮查的是哪个阵营，
    它就只能靠猜，容易把「东线」说成西线或者干脆说不知道。
    """
    if str(command or "") != "warfront":
        return ""
    chinese = _HD2_FACTION_CN.get(str(entity or ""))
    if not chinese:
        return ""
    return f"{chinese} / {str(entity).capitalize()}"


def has_explicit_hd2_freshness(arguments: dict[str, object]) -> bool:
    """模型是否显式给了 freshness（哪怕给的是 auto）。

    显式表态优先：模型自己判断“这一轮该复用”时，不再用关键词改它的主意；
    只有模型根本没提这个字段，才由用户原话兜底。
    """
    if not isinstance(arguments, dict):
        return False
    raw = arguments.get("freshness")
    return isinstance(raw, str) and bool(raw.strip())


def build_hd2_slash(command: str, argument: str = "") -> str:
    """根据规范命令词与实体重建一条斜杠命令文本。

    例如 ("planet", "富源") -> "/planet 富源"；无参命令 -> "/dashboard"。
    这里只做字符串拼接，真正的合法性由 normalize_hd2_arguments 保证。
    """
    if argument:
        return f"/{command} {argument}"
    return f"/{command}"


# 成功发卡后，最终文本若仍声称查不到/做不到，即与已就绪的卡片自相矛盾。
# 仅在本轮确实有成功的 HD2 卡片时才据此判定，避免误伤普通闲聊。
_HD2_INCAPABILITY_MARKERS: tuple[str, ...] = (
    "查不到", "查不了", "找不到", "做不到", "没法", "无法",
    "连不上", "没连", "未连接", "没连着", "不能查", "手头又没",
)


def has_hd2_capability_contradiction(text: str) -> bool:
    """成功卡片已就绪时，文本却声称无法查询，返回 True。"""
    normalized = re.sub(r"\s+", "", str(text or ""))
    if not normalized:
        return False
    return any(marker in normalized for marker in _HD2_INCAPABILITY_MARKERS)


# 自然语句里的强命令词 -> 规范命令。先长后短，确保更具体的词优先命中。
# 用于在允许的轮次注入确定性提示，提高模型对缩写/别名的召回；提示不强制
# 调用，模型仍结合上下文判断，避免普通聊天被误触发。
_HD2_KEYWORD_HINTS: tuple[tuple[str, str], ...] = (
    ("民主空间站", "dss"),
    ("空间站", "dss"),
    ("dss", "dss"),
    ("战况总览", "dashboard"),
    ("总览", "dashboard"),
    ("dashboard", "dashboard"),
    ("最高命令", "order"),
    ("major_order", "order"),
    ("order", "order"),
    ("全球事件", "global_events"),
    ("global_events", "global_events"),
    ("军需簿", "hd2data"),
    ("武器库", "hd2data"),
    ("数据库", "hd2data"),
    ("hd2data", "hd2data"),
    ("数据", "hd2data"),
    ("穿甲", "hd2data"),
    ("射速", "hd2data"),
    ("弹匣", "hd2data"),
    ("后坐力", "hd2data"),
    ("银河快报订阅", "银河快报订阅"),
    ("订阅银河快报", "银河快报订阅"),
    ("银河快报退订", "银河快报退订"),
    ("退订银河快报", "银河快报退订"),
    ("hd2news订阅", "hd2news订阅"),
    ("hd2news退订", "hd2news退订"),
    ("银河快报", "银河快报"),
    ("galaxy_news", "银河快报"),
    ("战线", "warfront"),
    ("warfront", "warfront"),
    ("银河战争地图", "map"),
    ("银河地图", "map"),
    ("银河星图", "map"),
    ("星图", "map"),
    ("星球", "planet"),
    ("planet", "planet"),
    ("steam", "steam"),
    ("companion", "companion"),
    ("刷新缓存", "hd2refresh"),
    ("hd2refresh", "hd2refresh"),
    ("自检", "hd2ping"),
    ("诊断", "hd2ping"),
    ("hd2ping", "hd2ping"),
    ("命令帮助", "hd2help"),
    ("指令帮助", "hd2help"),
    ("hd2帮助", "hd2help"),
    ("有什么命令", "hd2help"),
    ("支持哪些命令", "hd2help"),
    ("hd2help", "hd2help"),
    ("hd2stats", "hd2stats"),
)

_ASCII_TOKEN_RE = re.compile(r"^[a-z0-9_]+$")

# 这些词太日常，单独出现时往往与游戏无关：要么整句就是这个词，要么句子里
# 带 HD2 上下文锚点，才当作命令提示，避免“order 了吗 / map 函数 / Steam 打折”
# 把模型推向错误的情报命令。
_HD2_AMBIGUOUS_HINTS: frozenset[str] = frozenset({
    "order",
    "steam",
    "planet",
    "companion",
    "诊断",
})

# wiki 类请求通常带着要查的条目名（“wiki 电弧发射器”）；单独一个“维基”
# 不当作命令，避免把随便提到的百科词条推去查游戏 wiki。
_HD2_WIKI_HINTS: tuple[str, ...] = ("维基", "百科", "wiki")

# 命令式说法（“百科，制导手枪”“wiki P-33”）：方括号里的条目词不一定在本地
# 俗称/官方名词典里（新债卷的“制导手枪”就没有），所以不再要求先认识它，
# 只看百科词是否在句首、后面还跟不跟得上一个像条目的词。
_WIKI_LEAD_WORDS: tuple[str, ...] = ("维基百科", "百度百科", "维基", "百科", "wiki")
_WIKI_LEAD_PUNCT_RE = re.compile(r"^[\s，,。.、：:；;！!？?~～\-—…《》\"'“”‘’]+")
_WIKI_LEAD_FILLER_RE = re.compile(
    r"^(?:请|帮我|帮忙|我|想看看|想|要|查一下|查查|查|搜索|搜|看一下|看看|看|"
    r"关于|有关|的|上面|上|里面|里|中|页面|词条|内容|介绍|资料|信息|怎么|"
    r"说|讲|写|是|什么|啥|吧|啊|呢|吗|么|一下|下)+"
)


def _wiki_lead_target(text: str) -> str:
    """句首是百科词时，返回后面剩下的条目名；没有条目名返回空串。"""
    raw = str(text or "").strip()
    if not raw:
        return ""
    lowered = raw.lower()
    for word in _WIKI_LEAD_WORDS:
        if not lowered.startswith(word):
            continue
        rest = raw[len(word):]
        rest = _WIKI_LEAD_PUNCT_RE.sub("", rest)
        rest = _WIKI_LEAD_FILLER_RE.sub("", rest)
        rest = _WIKI_LEAD_PUNCT_RE.sub("", rest).strip()
        # “百科全书”不是命令；“百科上说”这类提及也会被填词剥空。
        if rest.startswith("全"):
            return ""
        return rest
    return ""


# 用户明确要“新的一张 / 最新数据”时，不能拿几分钟前那份复用结果糊弄。
# 命中即按 latest 处理（多抓一次也认），模型没传 freshness 也不影响用户诉求。
_HD2_REFRESH_HINTS: tuple[str, ...] = (
    "刷新",
    "最新",
    "新的",
    "新图",
    "新的一张",
    "重新查",
    "重查",
    "再查一次",
    "实时",
    "现在多少",
    "现在怎么样",
    "更新一下",
    "更新下",
    "换一张",
    "换张",
    "来张新",
    "来一张新",
    "重做一张",
)

# 用户明确要“再看一眼 / 再来一张”时，图必须发得出来（只是不必重新抓）。
# 用于区分“对着图吐槽”和“想再看图”：后者不能因为引用而把图吞掉。
_HD2_REDISPLAY_HINTS: tuple[str, ...] = (
    "再看",
    "再来一张",
    "再发一张",
    "再发一遍",
    "再发一次",
    "发一张",
    "发张",
    "看一眼",
    "翻出来",
    "调出来",
    "重新发",
)


def _normalize_hd2_text(text: str) -> str:
    return re.sub(r"\s+", "", str(text or "")).lower()


def detect_hd2_refresh_hint(text: str) -> bool:
    """用户这句话是否明确要求“新的一张 / 最新数据”。"""
    normalized = _normalize_hd2_text(text)
    if not normalized:
        return False
    return any(hint in normalized for hint in _HD2_REFRESH_HINTS)


def detect_hd2_redisplay_hint(text: str) -> bool:
    """用户这句话是否明确要求“再看一眼 / 再来一张图”。"""
    normalized = _normalize_hd2_text(text)
    if not normalized:
        return False
    return any(hint in normalized for hint in _HD2_REDISPLAY_HINTS)


def detect_hd2_command_hint_match(text: str) -> tuple[str, str] | None:
    """识别强命令词，返回 (命中的关键词, 规范命令)，无可靠命中返回 None。

    ASCII 词按词边界匹配（避免 dss 命中包含它的更长单词），中文按子串匹配；
    关键词表已按先长后短排列，命中第一个即返回。日常多义词还要再过一道
    上下文门槛（整句就是该词，或句子里带 HD2 锚点）。
    """
    normalized = str(text or "").lower()
    if not normalized.strip():
        return None
    if _contains_hint_name(text) and any(
        hint in normalized for hint in _HD2_WIKI_HINTS
    ):
        return ("wiki", "wiki")
    if len(_wiki_lead_target(text)) >= 2:
        return ("wiki", "wiki")
    for keyword, command in _HD2_KEYWORD_HINTS:
        if _ASCII_TOKEN_RE.match(keyword):
            pattern = rf"(?<![a-z0-9]){re.escape(keyword)}(?![a-z0-9])"
            if not re.search(pattern, normalized):
                continue
        elif keyword not in normalized:
            continue
        if keyword in _HD2_AMBIGUOUS_HINTS:
            compact = re.sub(r"\s+", "", normalized)
            if compact != keyword and not _has_hd2_context_anchor(normalized):
                continue
        return (keyword, command)
    return None


def detect_hd2_command_hint(text: str) -> str | None:
    """从自然语句里识别强命令词，返回规范命令，无可靠命中返回 None。"""

    matched = detect_hd2_command_hint_match(text)
    return matched[1] if matched else None


# 无参数命令：命中这些关键词就直接由程序查、直接发卡，不等模型自己决定
# 要不要调用工具。群聊里模型容易嘴硬说“已发”而其实没查，这类命令补不了
# 实体参数，确定性预取比提示词可靠。
# 只收不会出现在日常闲聊里的写法：「总览」「order」「空间站」这类多义词
# 故意不收，免得把普通对话换成一张情报卡。
_HD2_ENTITYLESS_PREFETCH = frozenset({
    "dss",
    "民主空间站",
    "dashboard",
    "战况总览",
    "最高命令",
    "major_order",
    "全球事件",
    "hd2stats",
    "hd2help",
    "hd2帮助",
    "命令帮助",
    "指令帮助",
})


def hd2_prefetch_target(text: str) -> tuple[str, str] | None:
    """预取目标：返回 (命令, 参数)，不需要程序先查时返回 None。

    分两类：命中具体条目时先查该条目的数据文本（不画图）；命中的是无参
    强命令时直接跑该命令，由程序把卡片放进待发队列。
    """

    matched = detect_hd2_command_hint_match(text)
    if matched and matched[1] == "wiki":
        # 维基条目要模型自己挑条目名，程序不替它猜。
        return None
    entity = detect_hd2_entity_hint(text)
    if entity:
        return ("hd2data", entity)
    if matched and matched[0] in _HD2_ENTITYLESS_PREFETCH:
        return (matched[1], "")
    return None


_HD2_ITEM_CODE_RE = re.compile(
    r"(?<![a-z0-9])(?:sg|ar|arc|rl|td|mg|mgx|las|rs|ac|plas|tx|eat|gl|amw|sh|hd2)"
    r"[-_ ]?\d{1,4}(?:[-_ ]?[a-z]{1,3})?(?![a-z0-9])",
    re.IGNORECASE,
)
_HD2_QUESTION_HINTS = (
    "?", "？", "吗", "呢", "多少", "几", "怎么", "咋", "什么", "如何",
    "哪个", "哪种", "好不好", "行不行", "能不能", "是不是", "有没有",
    "求", "查", "看看", "评价", "推荐",
    "数据", "数值", "属性", "面板", "参数", "详情", "资料", "图鉴",
)


@lru_cache(maxsize=1)
def _normalized_local_aliases() -> tuple[tuple[str, str], ...]:
    """已审核俗称的归一化键，按长度降序，便于优先命中更长、更具体的名字。"""
    from ..helldivers.clients.arsenal_client import (
        load_local_aliases,
        normalize_query,
    )

    rows = []
    for names in load_local_aliases().values():
        for name in names:
            key = normalize_query(name)
            if len(key) >= 2:
                rows.append((key, name))
    return tuple(sorted(rows, key=lambda row: len(row[0]), reverse=True))


@lru_cache(maxsize=1)
def _normalized_official_names() -> tuple[tuple[str, str], ...]:
    """官方中文译名（战备/敌人）的归一化键。

    俗称表只收录玩家口头叫法，官方名（如“电弧发射器”）不在其中；这里
    直接取本地译名词典补齐，避免用户用游戏里的正式名反而查不到。
    """
    from ..helldivers.clients.arsenal_client import normalize_query

    rows: dict[str, str] = {}
    for name in (*STRATAGEM_NAMES.values(), *ENEMY_NAMES.values()):
        key = normalize_query(name)
        if len(key) >= 2 and key not in rows:
            rows[key] = name
    return tuple(
        sorted(rows.items(), key=lambda row: len(row[0]), reverse=True)
    )


@lru_cache(maxsize=1)
def _normalized_hint_names() -> tuple[tuple[str, str], ...]:
    """俗称 + 官方名合并后的候选池，按长度降序；同名时保留俗称。"""
    merged: dict[str, str] = {}
    for key, name in _normalized_local_aliases():
        merged.setdefault(key, name)
    for key, name in _normalized_official_names():
        merged.setdefault(key, name)
    return tuple(
        sorted(merged.items(), key=lambda row: len(row[0]), reverse=True)
    )


@lru_cache(maxsize=1)
def _official_name_keys() -> frozenset[str]:
    """官方译名的归一化键集合，用于对短名加更严的上下文门槛。"""
    return frozenset(key for key, _ in _normalized_official_names())


@lru_cache(maxsize=1)
def _anchor_required_alias_keys() -> frozenset[str]:
    """俗称表里登记过的两字短名，同样需要游戏语境锚点才认。"""
    from ..helldivers.clients.arsenal_client import (
        load_anchor_required_aliases,
    )

    return load_anchor_required_aliases()


def _contains_hint_name(text: str) -> bool:
    """句子里是否出现了已知条目名（俗称或官方名）。

    wiki 请求一般会带“要查的东西”，这里只做存在性判断；两字短名也不加
    锚点门槛，因为“wiki 机炮”本身已经限定了游戏语境。
    """
    from ..helldivers.clients.arsenal_client import normalize_query

    compact = normalize_query(text)
    if not compact:
        return False
    return any(key in compact for key, _ in _normalized_hint_names())


# 两字官方名（机炮/盟友/热狗/纪元…）里有不少日常词，单靠问法词容易误触；
# 句子里出现这些游戏或数值锚点时才认，避免把“热狗多少钱”推去查武器。
_HD2_CONTEXT_ANCHORS: tuple[str, ...] = (
    "hd2", "绝地潜兵", "helldivers", "潜兵", "战备", "配装", "穿甲", "射速",
    "弹匣", "后坐力", "伤害", "护甲", "打虫", "打机器人", "东线", "西线",
    "南线", "虫族", "机器人", "光能", "数据", "数值", "属性", "面板",
    "参数", "图鉴", "武器", "装备", "空袭", "炮台", "战线",
)


def _has_hd2_context_anchor(text: str) -> bool:
    lowered = str(text or "").lower()
    return any(anchor in lowered for anchor in _HD2_CONTEXT_ANCHORS)


# “Apex”既是装备英文名，也是另一款游戏的名字；句子没有游戏或数值锚点时
# 不认（“Apex”裸叫仍算），避免把“Apex 英雄怎么样”推去查武器。
_HD2_CONTEXT_REQUIRED_ALIASES: frozenset[str] = frozenset({"apex"})


def detect_hd2_entity_hint(text: str) -> str | None:
    """识别已审核俗称、官方译名或装备型号，返回用户原话里的命中词。

    只用于给模型一个“这句可能是在问某个具体条目”的提示，不直接触发查询。
    型号短句和疑问/数值问法优先；普通陈述（“鸟喷真好玩”）不命中，避免把
    闲聊也推去查数据。
    """
    raw = str(text or "")
    normalized = _normalize_hd2_text(raw)
    if not normalized:
        return None
    match = _HD2_ITEM_CODE_RE.search(raw)
    if match:
        bare = normalized == _normalize_hd2_text(match.group(0))
        if bare or len(normalized) <= 24 or _has_question_hint(raw):
            return match.group(0)
    from ..helldivers.clients.arsenal_client import normalize_query

    compact = normalize_query(raw)
    if not compact:
        return None
    for key, name in _normalized_hint_names():
        if key == compact:
            return name
    if not _has_question_hint(raw):
        return None
    anchor_ok = _has_hd2_context_anchor(raw)
    for key, name in _normalized_hint_names():
        if key not in compact:
            continue
        # 官方名/官方短名里的两字词先过上下文锚点，避免“热狗多少钱”这类误触。
        if (
            (key in _official_name_keys() or key in _anchor_required_alias_keys())
            and len(key) < 3
            and not anchor_ok
        ):
            continue
        # “Apex”这类同名英文词没有游戏或数值锚点时不认。
        if key in _HD2_CONTEXT_REQUIRED_ALIASES and not anchor_ok:
            continue
        return name
    return None


def _has_question_hint(text: str) -> bool:
    lowered = str(text or "").lower()
    return any(hint in lowered for hint in _HD2_QUESTION_HINTS)
