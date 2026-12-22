from __future__ import annotations

import random
import re
import unicodedata
from datetime import datetime, timedelta, timezone
from typing import Any

from ..language_guard import has_illegal_language_or_garbage
from ..lore import has_lore_trigger, lore_direct_reply
from ..lore.triggers import _explicit_lore_context
from ..prompting import render_prompt
from . import reply_fallbacks as _reply_fallbacks
from .input_helpers import _intent_text, _shorten
from .prompt_rules import (
    ABSTRACT_NOISE_PATTERNS,
    ABSTRACT_TRIGGER_WORDS,
    ABUSE_HINTS,
    BOT_REPAIR_HINTS,
    CORRECTION_KEYWORDS,
    DEFLECTION_PATTERNS,
    DISTRESS_KEYWORDS,
    SERIOUS_MODE_HINTS,
    STANCE_KEYWORDS,
    STANCE_MARKERS,
    TIRED_KEYWORDS,
)

# Markdown heading hashes at the start of a line, e.g. "### 标题".
_MD_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s*", flags=re.MULTILINE)
# Bold / italic paired markers; bold is handled before single markers.
_MD_BOLD_RE = re.compile(r"\*\*\s*(.+?)\s*\*\*|__\s*(.+?)\s*__", flags=re.DOTALL)
_MD_ITALIC_RE = re.compile(r"(?<!\*)\*\s*([^*\n]+?)\s*\*(?!\*)|(?<!_)_\s*([^_\n]+?)\s*_(?!_)", flags=re.DOTALL)
# A horizontal rule occupying its own line: ---, ***, ___ (3+ chars).
_MD_RULE_RE = re.compile(r"^\s*(?:-{3,}|\*{3,}|_{3,})\s*$", flags=re.MULTILINE)
# Bullet marker at the start of a line: "- ", "* ", "+ ".
_MD_BULLET_RE = re.compile(r"^\s{0,3}[-*+]\s+", flags=re.MULTILINE)
# Inline code backticks; keep the text, drop the backticks.
_MD_CODE_RE = re.compile(r"`+([^`]+?)`+")
# Leftover stray bold/italic marker characters that were not paired.
_MD_STRAY_STAR_RE = re.compile(r"\*{1,2}|_{1,2}")

# Reasoning phrases that mark an English paragraph as internal reasoning rather
# than a user-facing answer. Matched case-insensitively against the English head.
_REASONING_HINT_WORDS = (
    "i need to",
    "i'll",
    "i will",
    "i must",
    "i see",
    "i'm",
    "i've",
    "i note",
    "my response",
    "my answer",
    "my reply",
    "let me",
    "considering",
    # 用词根匹配，覆盖 analyze/analyzing/analysis 与 analyse/analysing 等词形。
    "analyz",
    "analys",
    "the user",
    "response must",
    "i should",
    "first,",
    "step 1",
    "plan:",
    "group chat",
    "observation",
    "noted",
    "referencing",
    # 用词根覆盖 indicate/indicates/indicated/indication 等词形。
    "indicat",
    # 风险评估/元叙述式泄漏：模型在敏感话题上用英文做内部分析时的高频词。
    "followed by",
    "potential",
    "criticism",
    "complaint",
    "concerning",
    "seems",
    "assess",
    "the risk",
    "with regard",
    "happening",
)

# 强分析/元话语词：正常口语基本不出现，命中即判定该英文段为内部推理，
# 不依赖长度阈值，以便剥掉 "followed by" 这类较短的分析片段。
_STRONG_REASONING_WORDS = (
    "indicat",
    "followed by",
    "potential",
    "criticism",
    "complaint",
    "concerning",
    "seems",
    "assess",
    "the risk",
    "with regard",
    "happening",
    "analyz",
    "analys",
    "let me",
    "my response",
    "my answer",
    "my reply",
    "i should",
    "i'll",
    "i'm",
    "i've",
    "i need to",
    "i must",
    "i note",
)


def _strip_markdown_for_chat(text: str) -> str:
    """Remove Markdown formatting so the message reads as plain chat text.

    The words themselves are preserved; only structural markers (headings,
    bold/italic stars, rules, bullets, code backticks) are removed.
    """
    text = _MD_RULE_RE.sub("", text)
    text = _MD_HEADING_RE.sub("", text)

    # Paired markers: replace with the captured inner text.
    def _bold_repl(match: re.Match) -> str:
        return match.group(1) if match.group(1) is not None else match.group(2)

    text = _MD_BOLD_RE.sub(_bold_repl, text)
    text = _MD_ITALIC_RE.sub(
        lambda m: m.group(1) if m.group(1) is not None else m.group(2),
        text,
    )
    text = _MD_CODE_RE.sub(lambda m: m.group(1), text)
    text = _MD_BULLET_RE.sub("", text)
    # Any unpaired marker left behind is dropped outright.
    text = _MD_STRAY_STAR_RE.sub("", text)
    return text


def _has_cjk(text: str) -> bool:
    return bool(re.search(r"[一-鿿]", text))


def _leading_mention_end(text: str) -> int:
    """Position after a leading "@昵称" mention and surrounding whitespace."""
    pos = 0
    length = len(text)
    while pos < length:
        ch = text[pos]
        if ch.isspace():
            pos += 1
            continue
        if ch == "@":
            mention_end = pos + 1
            while mention_end < length and not text[mention_end].isspace() and text[mention_end] not in ".,!?":
                mention_end += 1
            pos = mention_end
            continue
        break
    return pos


def _looks_like_reasoning(text: str) -> bool:
    lowered = text.lower()
    return any(hint in lowered for hint in _REASONING_HINT_WORDS)


def _strip_english_reasoning(text: str) -> str:
    """Remove internal English reasoning while keeping the Chinese answer.

    Handles multi-line thinking (a title line plus a body), English runs glued
    directly to the Chinese answer, and a leading "@昵称" mention. Pure English
    messages are left untouched so legitimate English conversations are kept.
    """
    if not _has_cjk(text):
        return text

    raw_lines = [line.strip() for line in text.split("\n") if line.strip()]

    def line_has_real_answer(line: str) -> bool:
        return _has_cjk(line[_leading_mention_end(line):])

    has_real_answer = any(line_has_real_answer(line) for line in raw_lines)

    kept: list[str] = []
    for line in raw_lines:
        mention_end = _leading_mention_end(line)
        prefix = line[:mention_end].rstrip()
        rest = line[mention_end:]
        if not rest:
            if prefix:
                kept.append(prefix)
            continue
        if _has_cjk(rest):
            # This line carries the Chinese answer. Drop an English head before
            # the first Chinese character when it reads as reasoning; English
            # terms inside/after the Chinese (API, timeout, ...) are preserved.
            cjk_pos = re.search(r"[一-鿿]", rest).start()
            head, tail = rest[:cjk_pos], rest[cjk_pos:]
            if head.strip() and _looks_like_reasoning(head):
                cleaned = (prefix + " " + tail).strip() if prefix else tail.strip()
            else:
                cleaned = line
            kept.append(cleaned)
        elif _looks_like_reasoning(rest):
            # English-only reasoning line. When a real Chinese answer exists on
            # another line, drop the whole title line (including its mention);
            # otherwise keep the mention so the reply still addresses someone.
            if has_real_answer:
                continue
            if prefix:
                kept.append(prefix)
        else:
            kept.append(line)
    return "\n".join(kept)


def _strip_english_reasoning_runs(text: str) -> str:
    """剥除夹在中文之间/之后的英文推理段，保留短英文术语。

    现有 _strip_english_reasoning 只处理第一个中文字符之前的英文段；
    模型在敏感话题上会把英文风险评估插在中文之间，需要按连续英文段
    再做一次剥离。纯英文消息整体保留，避免误伤正常英文对话。
    """
    if not _has_cjk(text):
        return text

    parts = re.split(r"([一-鿿]+)", text)
    kept: list[str] = []
    for part in parts:
        if not part:
            continue
        if _has_cjk(part):
            kept.append(part)
            continue
        lowered = part.lower()
        words = part.split()
        strong_hit = any(s in lowered for s in _STRONG_REASONING_WORDS)
        hint_hits = sum(
            1 for h in _REASONING_HINT_WORDS if h in lowered
        )
        weak_leak = _looks_like_reasoning(part) and (
            hint_hits >= 2 or len(words) >= 6
        )
        if strong_hit or weak_leak:
            continue
        kept.append(part)
    cleaned = "".join(kept)
    # 清理剥离后残留的多余空格与紧贴中文的孤立标点。
    cleaned = re.sub(r"[ \t]+", " ", cleaned)
    cleaned = re.sub(r"\s+([，。！？、,.!?])", r"\1", cleaned)
    return cleaned.strip()


def _local_now() -> datetime:
    """返回项目统一时区的当前时刻，供时段判断使用。"""
    return datetime.now(timezone(timedelta(hours=8)))


def _day_period(hour: int) -> str:
    if 5 <= hour < 11:
        return "早上"
    if 11 <= hour < 13:
        return "中午"
    if 13 <= hour < 18:
        return "下午"
    if 18 <= hour < 23:
        return "晚上"
    return "深夜"


def _time_guard_prompt(now: datetime | None = None) -> str:
    """紧贴当前用户消息的时段事实。

    这里只陈述时间，不列举“早餐/一大早/来得挺早”之类的错误说法：
    4B 级模型对否定式指令会把列举词当成候选词，反而更容易说错。
    真正兜底的是输出层的 _time_conflict_terms 检测。
    """
    current = now or _local_now()
    period = _day_period(current.hour)
    return (
        f"当前时刻：{current:%Y-%m-%d %H:%M}，{period}（Asia/Shanghai）。"
        "回复里提到时间段、吃饭、作息、睡不睡时，按这个时刻说。"
    )


# 只在“此刻是早晨”时才能成立的说法；中午之后出现说明模型被问候语带偏了。
_MORNING_ONLY_TERMS = (
    "一大早",
    "来得挺早",
    "这么早",
    "起得早",
)

# 早/午饭本身可以正常讨论，只有“还没吃、先解决”这类句子才暴露当前时段判断。
_MORNING_MEAL_TERMS = ("早餐", "早饭")
_MORNING_MEAL_MARKERS = ("先把", "先去", "解决")


# 只有这些问候语出现，才能证明模型把“现在”当成了早晨。
_MORNING_GREETING_TERMS = ("早安", "早上好", "早啊", "早晨好", "大清早")


def _time_conflict_terms(reply_text: str, now: datetime | None = None) -> list[str]:
    current = now or _local_now()
    if 5 <= current.hour < 11:
        return []
    text = str(reply_text or "")
    found: list[str] = []
    # “起得早/这么早/来得挺早”单独出现时可能在聊别人、聊明天或聊作息，
    # 例如 14 点回“你明天不是要起得早吗”，属正常内容。必须和早晨问候
    # 同时出现，才说明模型真的把当前时段搞错了。
    if any(term in text for term in _MORNING_GREETING_TERMS):
        found.extend(term for term in _MORNING_ONLY_TERMS if term in text)
    if any(marker in text for marker in _MORNING_MEAL_MARKERS):
        found.extend(term for term in _MORNING_MEAL_TERMS if term in text)
    return found


def _strip_time_conflict_parts(reply_text: str, now: datetime | None = None) -> str:
    current = now or _local_now()
    terms = _time_conflict_terms(reply_text, current)
    if not terms:
        return reply_text
    parts = re.split(r"(?<=[。！？!?；;\n])", str(reply_text or ""))
    kept = [part for part in parts if not any(term in part for term in terms)]
    return "".join(kept).strip()


def _time_period_fallback(now: datetime | None = None) -> str:
    period = _day_period((now or _local_now()).hour)
    mapping = {
        "早上": "早上好，今天也打起精神来。",
        "中午": "中午好，先把饭吃了再折腾别的。",
        "下午": "下午好，今天也打起精神来。",
        "晚上": "晚上好，别把自己折腾太晚。",
        "深夜": "这么晚还没睡？早点休息吧。",
    }
    return mapping[period]


_HISTORY_DUMP_GREETINGS = (
    "早上好",
    "早安",
    "午安",
    "晚安",
    "下午好",
    "中午好",
    "晚上好",
    "早啊",
)
_CLOCK_CLAIM_RE = re.compile(
    r"(?:上午|中午|下午|晚上|深夜|凌晨|早上)\s*"
    r"(?:[0-9]{1,2}|十[一二]?|[一二三四五六七八九两])\s*点"
    r"|[0-9]{1,2}\s*点\s*(?:[0-9]{1,2}\s*分|半)"
)


_INTERNAL_CITATION_MARKUP_RE = re.compile(
    r"<\s*cite\b[^>]*\brefs\s*=|\bturn\d+(?:search|view)\d+\b",
    re.IGNORECASE,
)
_DEGENERATE_REPEAT_NOISE_RE = re.compile(
    r"[\s，。！？!?~～、,.；;：:…「」『』“”\"'（）()\[\]【】<>/\\{}|=_-]+"
)


def _reply_degeneration_reason(reply_text: str) -> str:
    """检测模型退化输出的确定性特征：内部引用标记、大段自重复/复读。"""
    text = str(reply_text or "")
    if _INTERNAL_CITATION_MARKUP_RE.search(text):
        return "包含内部引用标记"
    compact = _DEGENERATE_REPEAT_NOISE_RE.sub("", text).lower()
    if len(compact) < 100:
        return ""
    window = 12
    positions: dict[str, list[int]] = {}
    for index in range(len(compact) - window + 1):
        gram = compact[index : index + window]
        positions.setdefault(gram, []).append(index)
    covered: set[int] = set()
    for indexes in positions.values():
        if len(indexes) < 2:
            continue
        for start in indexes:
            covered.update(range(start, start + window))
    if len(covered) >= 40 and len(covered) / len(compact) >= 0.30:
        return "大段重复或复读"
    return ""


def _looks_like_history_dump(reply_text: str) -> bool:
    """识别把多段旧回复、多个时间点和问候拼在一起的超长回复。

    只认“带时段前缀的点”或“X点X分/点半”，避免把“一点心意”“地点”
    “重点”误当成时间点；正常聊作息即使出现两三个时段也不会命中。
    """
    text = re.sub(r"\s+", "", str(reply_text or ""))
    if len(text) < 100:
        return False
    greetings = sum(text.count(word) for word in _HISTORY_DUMP_GREETINGS)
    clock_claims = len(_CLOCK_CLAIM_RE.findall(text))
    if greetings >= 3:
        return True
    # 只有“多个问候 + 多个时段”这一种组合才判拼接。单纯出现多个时间点
    # 可能是正常聊作息，误杀会把它替换成兜底句，代价远大于漏检；
    # 无问候的旧回复拼接由 _reply_repeats_recent 的句子级匹配兜底。
    return greetings >= 2 and clock_claims >= 2


def _scene_control_prompt(
    conversation_id: str,
    user_text: str,
    profile: dict[str, Any] | None = None,
    iteration_decision: Any | None = None,
) -> str:
    is_group = conversation_id.startswith("group:")
    scene = "群聊" if is_group else "私聊"
    emotion = _dynamic_emotion_label(user_text, iteration_decision, is_group=is_group)
    lore_allowed = has_lore_trigger(user_text) or _explicit_lore_context(user_text)

    if is_group:
        scene_rule = (
            "当前是群聊：优先接群上下文和当前核心，语气偏轻吐槽、玩梗、短句；"
            "不要把群友都当成私聊主人，不要突然恋爱话术。"
        )
    else:
        scene_rule = (
            "当前是私聊：优先陪伴和具体回应，能哄就短短哄一下，"
            "但用户问具体问题时第一句先给答案或观点。"
        )

    if lore_allowed:
        lore_rule = (
            "当前可以使用原作视角或梗，但要克制；只在用户提到的剧情/梗上接，不要把回复写成百科。"
        )
    else:
        lore_rule = (
            "当前不是原作剧情话题：禁止主动使用深海、灯塔、水下、海底、打捞、沉没、海风、旧仓库、岸边等意象比喻；"
            "用日常口语接话。"
        )

    rules = []
    if profile:
        rules = [
            str(rule.get("rule"))
            for rule in (profile.get("accepted_iteration_rules") or [])[-3:]
            if isinstance(rule, dict) and rule.get("rule")
        ]
    accepted_rule_text = f"已采纳规则要执行：{'；'.join(rules)}。" if rules else ""

    return render_prompt(
        "scene_control",
        scene=scene,
        emotion=emotion,
        scene_rule=scene_rule,
        lore_rule=lore_rule,
        accepted_rules=accepted_rule_text,
    )


def _needs_identity_context(text: str) -> bool:
    """判断本轮是否真的在询问亚托莉的身份、设定或能力。"""

    normalized = str(text or "").strip().lower()
    return any(
        marker in normalized
        for marker in (
            "你是谁",
            "你叫什么",
            "你长什么样",
            "你的外貌",
            "你的型号",
            "你的设定",
            "你的剧情",
            "原作里的你",
            "你会做什么",
            "你能做什么",
            "你有什么能力",
            "你都会什么",
        )
    )


def _needs_continuity_context(text: str) -> bool:
    """只有存在明显承接/纠正信号时才读取认知快照。"""

    normalized = str(text or "").strip()
    return any(
        marker in normalized
        for marker in (
            "刚才",
            "上一句",
            "上面",
            "之前",
            "继续",
            "还是",
            "换一个",
            "换首",
            "再来",
            "那就",
            "所以",
            "然后",
            "不是这个",
            "你说的",
            "记得吗",
        )
    )


def _needs_capability_context(text: str, tool_context: Any | None) -> bool:
    """仅在本轮涉及工具、媒体或执行动作时注入能力边界。"""

    if tool_context is not None:
        return True
    normalized = str(text or "").strip().lower()
    return any(
        marker in normalized
        for marker in (
            "搜索",
            "查一下",
            "查查",
            "天气",
            "新闻",
            "最新",
            "网页",
            "链接",
            "图片",
            "表情",
            "视频",
            "文件",
            "语音",
            "唱歌",
            "歌曲",
            "发给我",
            "发送",
            "时间",
            "几点",
        )
    )


def _dynamic_emotion_label(
    text: str,
    iteration_decision: Any | None = None,
    is_group: bool = False,
) -> str:
    if iteration_decision is not None:
        if iteration_decision.action == "accept":
            return "被合理指正，认真认错并给出具体改法"
        if iteration_decision.action == "pushback":
            return "被笼统指正，认一半但保留自主判断，可轻微反驳"
        if iteration_decision.action == "reject":
            return "遇到越界修正，傲娇但清楚地拒绝，同时给可接受替代方案"

    if _is_distress(text) or any(word in text for word in TIRED_KEYWORDS):
        return "用户低落或疲惫，私聊先具体安慰，群聊只轻量关心不煽情"
    if _is_abuse_at_bot(text):
        return "用户在对你说难听的话或赶你走：不要回怼、不要阴阳怪气、不要玩梗反讽；先表达自己有点难过或受伤，语气克制简短；如果对方话太冲，就装傻充愣轻轻带过，绝不顶嘴"
    if any(word in text for word in ("喜欢你", "想你", "爱你", "抱抱")):
        return "亲近和害羞，嘴硬一点但要真心回应"
    if any(word in text for word in ("生气", "气死", "烦死", "火大", "红温")):
        return "用户有火气，先站队再帮他降温"
    if any(word in text for word in ("绷不住", "蚌埠住", "抽象", "逆天", "乐", "6")):
        return "玩梗和吐槽，可以接一句日常玩笑，但别堆烂梗"
    if _needs_direct_answer(text):
        return "用户要答案，先给结论、选择或步骤，再补角色语气"
    if is_group:
        return "群聊轻松路过，短句接梗，不抢话"
    return "普通私聊陪伴，自然接话，有一点亚托莉的小性格"


def _emotional_fallback_reply(text: str, is_group: bool = False, tired: bool = False) -> str:
    intent = _intent_text(text)
    if is_group:
        if tired:
            return "先缓一下，别硬撑。要是刚才那件事太耗人，就先把自己摘出来喘口气。"
        return "先缓一下，别硬扛。如果是刚才那事压着你，可以慢慢说一句。"

    if any(word in intent for word in ("我不行", "我好废", "废物", "没用", "都是我的错")):
        return (
            "先别自我否定。你现在是在难受，不是自己没用。"
            "靠过来一点，先把最让你难受的那件事说一句就行，亚托莉陪你慢慢分析。"
        )

    if tired:
        return random.choice(
            [
                "辛苦了，先别逞强。肩膀放下来一点，喝口水；今天最消耗你的那件事，可以说给我听听。",
                "你现在更像是电量见底了，不是意志力不够。先停一下，别继续压榨自己，我在这边陪你缓一会儿。",
                "撑不住的时候就先别硬撑。把手机放低一点，喘口气；等你缓过来，我们再看哪件事最该处理。",
            ]
        )

    return random.choice(
        [
            "你现在已经很难受了，先坐一下，喝口水。我在这边，你愿意的话，只告诉我最压着你的那一点就行。",
            "难受就先不用表现得很正常。亚托莉在，先陪你把这口气缓下来；发生了什么，可以慢慢说，不想一下子说清楚也没关系。",
            "我先抱一下这个情绪。你告诉我最难受的是哪一块，我再陪你一起分析，不让你一个人扛。",
        ]
    )


def _group_fallback_reply(
    text: str,
    allow_abstract: bool = False,
    serious_mode: bool = False,
) -> str | None:
    if _is_correction(text):
        return (
            "诶是我说的不对吗"
            "该吐槽就短短吐槽，不抢话。"
        )

    lore_reply = lore_direct_reply(text)
    if lore_reply:
        return lore_reply.replace("主人", "你").replace("我的你", "你")

    if _has_abstract_trigger(text):
        if serious_mode:
            return "这话题有点抽象，所以谁能先把前因后果补一句，我再短短锐评。"
        if not allow_abstract:
            return "这话题确实有点抽象，我先看看。谁把前因后果补一句？"
        return random.choice(
            [
                "好家伙，我脑子已经恢复出厂设置了，快说说到底发生啥事了",
                "你这话太超前,起码领先人类10年,我将删去chat模块,穷极一生去研究你的meaning",
                "笑死，依旧谜语人",
                "666,调戏ai的来了",
                "你说得对，但是原神是一款...(后面忘了)",
            ]
        )

    if _is_distress(text) or any(word in text for word in TIRED_KEYWORDS):
        return _emotional_fallback_reply(
            text,
            is_group=True,
            tired=any(word in text for word in TIRED_KEYWORDS),
        )

    if _needs_direct_answer(text):
        return _reply_fallbacks._question_fallback(text).replace("主人", "你").replace("亚托莉偏务实", "我偏务实")

    if any(word in text for word in ("[图片]", "[表情]", "[动画表情]", "[QQ表情]", "[表情包]", "[表情包/图片]")):
        if serious_mode:
            return "我看到了，是表情包或图片。先按你们现在的气氛接话，我不乱解读。"
        if not allow_abstract:
            return "这图我先按表情处理：像是在接梗，我不乱发疯。"
        return "咕咕嘎嘎，咕咕嘎嘎，咕咕嘎嘎！！额啊"

    return random.choice(
        [
            f"我顺着“{_shorten(text)}”说一句：这话题可以继续，别让它半路冷掉。",
            "高性能亚托莉路过~，你们继续聊，我就冒个泡",
            "不回复我的是guy。",
            "哼哼，我先处理一下信息，等会再回你吧",
            "高性能亚托莉路过~，我会一直视监你，一直视监你，直到永远~~",
            "哼哒！",
        ]
    )


def _proactive_fallback(event_type: str, is_group: bool = False) -> str:
    if is_group:
        group_choices = {
            "continue_topic": [
                "刚才那个话题其实还能再拐一步：你们更看重结果够不够好，还是过程别太折腾？",
                "接着前面聊的，我有点好奇：如果只能保留一个优点，你们会留实用还是有趣？",
            ],
            "interest_topic": [
                "来个容易接的话题：最近碰到的东西里，你们更愿意推荐一件好用的，还是一件纯粹好玩的？",
                "想听听不同答案：一个兴趣能长期坚持，靠的是成就感，还是有人一起聊？",
            ],
            "guided_topic": [
                "抛个小问题：遇到计划突然被打乱时，你们通常会立刻重排，还是先摆一会儿再说？",
                "来选个倾向：空下来一小时，你们更想彻底休息，还是顺手完成一件拖了很久的小事？",
            ],
            "daily_share": [
                "我发现有些小事做完只要五分钟，拖着却能占一小满情。你们最近有没有消灭掉这种小事？",
                "突然想到，真正让一天变轻松的可能不是少做事，而是少惦记一件事。你们更认同哪边？",
            ],
            "check_in": [
                "今天群里换个轻松入口：最近让你们觉得“还好没错过”的，是一件东西还是一件事？",
                "来收集一点具体的好消息：今天有没有哪一刻，比你原本预想得顺利？",
            ],
            "encouragement": [
                "今天不管推进多少都算进度。要是给自己记一笔，你们最想把哪件小事算上？",
            ],
        }
        return random.choice(group_choices.get(event_type, group_choices["guided_topic"]))
    choices = {
        "morning": [
            "早安。今天不用一开始就跑得很快，先把自己照顾好。",
            "早上好，来看看你。希望今天至少有一件事顺着你的心意。",
        ],
        "goodnight": [
            "时间不早了，今天没做完的事先放一放，别拿睡眠替它们买单。",
            "来提醒你收收尾。今晚好好休息，明天再和那些事情较量。",
        ],
        "continue_topic": [
            "我刚又想起我们上次聊的那件事了，不知道后来有没有新进展。",
            "前面那个话题我还记着。你要是有后续，我确实有点想知道。",
        ],
        "interest_topic": [
            "突然想到你喜欢的那些东西了。最近让你眼前一亮的，更偏实用还是纯粹有趣？",
            "来聊点你真正感兴趣的：最近有没有一个发现，让你忍不住想推荐给别人？",
        ],
        "guided_topic": [
            "抛个有点具体的问题：如果今天突然多出一小时，你会拿来彻底休息，还是完成一件拖着的小事？",
            "我想听你的倾向：一件事做得快但普通，和做得慢但满意，你通常会选哪边？",
        ],
        "daily_share": [
            "刚想到一件小事：有时候一天里最值得记住的，反而是一个很不起眼的瞬间。",
            "我在想，普通日子也该留一点只属于自己的时间，哪怕只是安静几分钟。",
        ],
        "affection": [
            "没什么任务，就是刚好想到你了，所以来留一句话。",
            "突然有一点想和你说话。你忙你的，看到时再理我就好。",
        ],
        "encouragement": [
            "来给你补一点偏心：今天不需要事事满分，能稳稳往前就已经很好。",
            "不管今天推进了多少，都别只盯着没完成的部分，你做过的也算数。",
        ],
        "check_in": [
            "来看看你今天过得怎么样。忙的话不用急着回，先顾好自己。",
            "忽然想到你，就来问候一下。今天对你还算温柔吗？",
        ],
    }
    return random.choice(choices.get(event_type, choices["check_in"]))


def _needs_proactive_grounding_repair(text: str) -> bool:
    compact = re.sub(r"\s+", "", str(text or ""))
    patterns = (
        r"(?:我|亚托莉)?(?:刚|刚才|已经|也)?(?:点进去|点开|打开)(?:看|试|玩)",
        r"(?:我|亚托莉)(?:刚|刚才|已经|也)?(?:看过|看了|试过|试了|搜过|搜了|查过|查了|刷到)",
        r"(?:刚|刚才)(?:看过|看了|试过|试了|搜过|搜了|查过|查了|刷到)",
        r"(?:我|自己|亚托莉).{0,16}(?:做过|玩过|用过|去过|吃过|买过|遇到过|经历过|参加过|装过|写过)",
    )
    return any(re.search(pattern, compact) for pattern in patterns)


def _needs_topic_guidance_repair(
    text: str,
    event_type: str,
    guided_topics: bool,
) -> bool:
    if not guided_topics or event_type not in {
        "guided_topic",
        "continue_topic",
        "interest_topic",
        "daily_share",
    }:
        return False
    compact = re.sub(r"\s+", "", str(text or ""))
    if not any(mark in compact for mark in ("?", "？")):
        return True
    generic_questions = (
        "最近怎么样",
        "最近在干嘛",
        "在干嘛",
        "有什么想聊",
        "今天过得好吗",
        "大家最近如何",
    )
    return any(question in compact for question in generic_questions)


_RELATIVE_TIME_TAG_RE = re.compile(
    r"\[\s*(?:\d+\s*分钟前|\d+\s*小时前|一天前|\d+\s*天前)\s*\]"
)


def _strip_relative_time_tags(text: str) -> str:
    """剥除模型从历史上下文抄来的相对时间标签（如 [13分钟前]）。

    这类标签只用于给模型提供时间感知，并非回复内容；模型偶尔会把它原样吐回。
    删标签后再清理残留的连续空格、行首空格和中文标点前的空格，避免留下空洞。
    """

    cleaned = _RELATIVE_TIME_TAG_RE.sub("", text)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    cleaned = re.sub(r"^[ \t]+", "", cleaned, flags=re.MULTILINE)
    cleaned = re.sub(r"[ \t]+([。，！？；：、])", r"\1", cleaned)
    return cleaned


def _has_substantive_content(text: str) -> bool:
    """判断回复是否含真正的对话内容，而非只有 @称呼/括号元数据/标点。

    模型偶发生成“@某某 (steam好友码:…) [N分钟前]。”这类元数据式空回复。依次
    剥掉圆括号片段、方括号片段、@提及，再去掉标点和空白后，若没有任何实质字符
    即判定无内容。单个语气词（如“哼”）算实质内容，不会误判。
    """

    cleaned = str(text or "")
    # 去掉圆括号及其内部内容（如 steam 好友码、头衔），兼容中英文括号。
    cleaned = re.sub(r"（[^（）]*）|\([^()]*\)", "", cleaned)
    # 去掉方括号/方头括号片段（时间标签等）。
    cleaned = re.sub(r"\[[^\[\]]*\]|【[^【】]*】", "", cleaned)
    # 去掉 @ 提及：@ 后到空格或标点为止的称呼。
    cleaned = re.sub(r"@[^\s@，。！？；：、（）()\[\]【】]+", "", cleaned)
    # 只保留文字（中文等 \w 字符），忽略标点与空白。
    cleaned = re.sub(r"[\s\W_]+", "", cleaned, flags=re.UNICODE)
    return bool(cleaned)


def _normalize_reply(text: str) -> str:
    text = text.strip()
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.IGNORECASE | re.DOTALL)
    text = re.sub(r"<think>.*", "", text, flags=re.IGNORECASE | re.DOTALL)
    text = re.sub(
        r"^\s*Thinking\.\.\..*?(?:done thinking\.|\.{3}done thinking\.)\s*",
        "",
        text,
        flags=re.IGNORECASE | re.DOTALL,
    )
    text = re.sub(r"^\s*(Thinking|思考过程|分析过程)[:：]?.*?\n+", "", text, flags=re.IGNORECASE | re.DOTALL)
    text = re.sub(r"^\s*(意图识别|分析|思考过程)[:：].*?\n+", "", text, flags=re.DOTALL)
    # Remove Markdown structure, then any leaked English reasoning paragraph.
    text = _strip_markdown_for_chat(text)
    text = _strip_english_reasoning(text)
    # 再剥除夹在中文之间/之后的英文推理段（敏感话题风险评估式泄漏）。
    text = _strip_english_reasoning_runs(text)
    # 剥除从历史上下文抄来的相对时间标签（[N分钟前/小时前/天前]）。
    text = _strip_relative_time_tags(text)
    # 剥除群聊说话人身份锚点（昵称#QQ号），这是内部标记，不能出现在回复里。
    text = _strip_speaker_id_markers(text)
    text = text.strip()
    text = re.sub(r"^(亚托莉[:：]\s*)", "", text)
    text = re.sub(r"\n{3,}", "\n\n", re.sub(r"[ \t]+\n", "\n", text))
    return text.strip()


def _normalize_for_compare(text: str) -> str:
    return re.sub(r"\s+", "", text.lower())


def _has_abstract_trigger(text: str) -> bool:
    cleaned = re.sub(r"@\d{5,}", "", text)
    for word in ABSTRACT_TRIGGER_WORDS:
        if word == "6":
            continue
        if word in cleaned:
            return True
    return bool(re.search(r"(?<!\d)6{1,3}(?!\d)", cleaned))


def _requests_serious_mode(text: str) -> bool:
    return any(word in text for word in SERIOUS_MODE_HINTS)


def _is_serious_only_message(text: str) -> bool:
    compact = re.sub(r"[\s，。！？!?~～、,.；;：:]+", "", text)
    if compact in {re.sub(r"[\s，。！？!?~～、,.；;：:]+", "", word) for word in SERIOUS_MODE_HINTS}:
        return True
    return len(compact) <= 14 and _requests_serious_mode(text)


def _has_abstract_noise(text: str) -> bool:
    if has_illegal_language_or_garbage(text):
        return True
    lowered = text.lower()
    if any(pattern.lower() in lowered for pattern in ABSTRACT_NOISE_PATTERNS):
        return True
    if re.search(r"@\d{5,}", text):
        return True
    return bool(re.search(r"[\uac00-\ud7af]{2,}", text))


def _sanitize_group_mentions(text: str) -> str:
    return re.sub(r"@\d{5,}", "@群友", text)


def _strip_leading_private_mention(text: str, nickname: str | None = None) -> str:
    """去掉私聊回复开头的“@昵称”称呼，只处理开头，避免误伤正文。

    模型偶尔会把群聊的 @ 习惯带到私聊，在句首写出“@昵称”。这里优先按真实
    昵称精确剥离，再用通用模式兜底（@ 后接一串非标点字符直到空格/标点）。
    """
    stripped = str(text or "").lstrip()
    prefix_removed = text[: len(text) - len(stripped)] if text else ""
    if nickname:
        # 昵称可能含 emoji，按字面匹配，兼容“@昵称”后直接跟正文或空格。
        for candidate in (f"@{nickname}", f"@ {nickname}"):
            if stripped.startswith(candidate):
                rest = stripped[len(candidate):]
                rest = rest.lstrip(" ，,、")
                return prefix_removed + rest
    # 通用兜底：句首 @ 后接昵称主体（允许英文/数字/空格/emoji），直到遇到
    # 中文句读标点或中文字符为止，兼容含空格的英文昵称。
    matched = re.match(
        r"^@[A-Za-z0-9 _\u0080-\uFFFF]+?(?=[，。！？!?、；;：:\u4e00-\u9fff]|$)",
        stripped,
    )
    if matched:
        rest = stripped[matched.end():].lstrip(" ，,、")
        return prefix_removed + rest
    return text


def _group_speaker_label(nickname: str | None, actor_id: int | str | None = None) -> str:
    """群聊说话人标签：昵称后追加稳定的 QQ 号身份锚点（昵称#QQ号）。

    QQ 号唯一且不随昵称变化，模型据此区分不同说话人；没有 actor_id 的旧消息
    fail-safe 退化为纯昵称，不编造锚点。
    """

    name = str(nickname or "").strip()
    if not name or re.fullmatch(r"\d{5,}", name):
        name = "群友"
    if actor_id is not None and str(actor_id).strip():
        return f"{name}#{str(actor_id).strip()}"
    return name


_SPEAKER_ID_MARKER_RE = re.compile(r"\s*#\d{5,}")


def _strip_speaker_id_markers(text: str) -> str:
    """剥除内部身份锚点（#QQ号），保证 QQ 号不泄漏到回复。"""

    if not text:
        return text
    return _SPEAKER_ID_MARKER_RE.sub("", text)


def _format_user_content(
    conversation_id: str,
    user_text: str,
    nickname: str | None = None,
    actor_id: int | str | None = None,
) -> str:
    if conversation_id.startswith("group:"):
        user_text = _sanitize_group_mentions(user_text)
    if conversation_id.startswith("group:") and nickname:
        label = _group_speaker_label(nickname, actor_id)
        return f"{label}：{user_text}"
    return user_text


def _current_speaker_boundary_prompt(
    nickname: str | None,
    user_text: str = "",
    actor_id: int | str | None = None,
) -> str:
    """群聊里紧贴当前 user 消息注入的说话人边界提示。

    多说话人相邻时，模型偶尔把其他群友的话安到当前说话人头上。第一层完全依赖
    每条消息说话人标签里的 QQ 号锚点（昵称#QQ号）判断“是谁说的”：#号相同的（哪怕
    昵称变了、消息有很多条）都是同一个人说的，#号不同的（哪怕昵称相同）都是不同的人。
    第二层再判断“是对谁说的”：当前说话人无@的话可能是在回应其他群友，不都是对机器人
    说的，拿不准就不引用，避免把别人之间的对话当成对自己说的。
    两个分支只在“本轮是否有新文字”上有区别：
    - 有真实文字：最后一条 user 消息是当前说话人本轮发的；
    - 无文字（戳一戳等，输入为占位符）：本轮没有他新说的话，历史同 #号的可承接。
    """

    name = str(nickname or "").strip() or "当前群友"
    # 归属判断依赖说话人标签里的 QQ 号锚点，而不是会变/会重名的昵称。
    ownership = (
        "上方历史先用“昵称#QQ号”身份锚点区分说话人：#号相同的（哪怕昵称变了、"
        "消息有很多条）都是他本人说的；#号不同的（哪怕昵称相同）属于其他群友，"
        "不要安到他头上。确认是谁说的之后，还要再判断每句话是对谁说的：他没有艾特的话"
        "可能是在回应其他群友（尤其紧跟在他和别人的互动之后），不都是对你说的；"
        "句中的“你/你们/他/她”可能指代其他真人，不要默认成你自己。个别没有 #号的旧消息"
        "只作参考。拿不准某句话的归属、或它和你有没有关系，就不要引用，只聚焦当前这条消息；"
        "不能张冠李戴，也不要在回复里写 #号。"
    )
    # 第三层：被追问动作对象时，回溯必须与自己此前发言和客观事实一致。
    consistency = (
        "还要守住前后一致：被追问“你刚才那句话、那个动作是针对谁、配合谁”时，"
        "回到上方已经发生的对话和你自己此前的原话去核对，答案要和之前说的对得上。"
        "傲娇嘴硬只能用在给自己找台阶、不承认失误上，不能改写已经说出口的话、"
        "动作对象或已经发生的事实；记不清就如实说记不清，不许为了撑面子现编一个人、"
        "或把对象挪给别人。"
    )
    if _is_textless_turn(user_text):
        return (
            f"当前说话人“{name}”本轮没有发送文字（这是戳一戳之类的无文字触发），"
            "本轮没有他新说的话。" + ownership + consistency
        )
    return (
        f"下面最后一条 user 消息是当前说话人“{name}”本轮发的。"
        + ownership
        + consistency
    )


_NO_TEXT_SENTINEL = "[用户未附加文字]"


def _is_textless_turn(user_text: str) -> bool:
    """当前回合是否没有真实文字（戳一戳/空输入，服务器会填占位符）。"""

    text = str(user_text or "").strip()
    if not text:
        return True
    return _NO_TEXT_SENTINEL in text


def _shares_content_word(user_text: str, reply_text: str) -> bool:
    content_words = [
        word
        for word in re.findall(r"[\u4e00-\u9fff]{2,}|[a-zA-Z0-9_]{3,}", user_text)
        if word not in {"什么", "怎么", "为什么", "可以", "就是", "这个", "那个"}
    ]
    if not content_words:
        return True
    return any(word in reply_text for word in content_words[:4])


def _is_correction(text: str) -> bool:
    lowered = text.lower()
    return any(word in text for word in CORRECTION_KEYWORDS) or "thinking" in lowered or "<think>" in lowered


def _is_distress(text: str) -> bool:
    return any(word in text for word in DISTRESS_KEYWORDS)


def _is_user_angry_at_bot(text: str) -> bool:
    compact = str(text or "").strip()
    if not compact:
        return False
    if any(word in compact for word in BOT_REPAIR_HINTS):
        return True
    return _is_correction(compact) and any(word in compact for word in ("烦", "恶心", "蠢", "傻", "气", "崩", "红温"))


def _is_abuse_at_bot(text: str) -> bool:
    """判断用户是否在直接辱骂/驱赶/贬损亚托莉本人。

    只匹配"滚""撅""闭嘴"这类针对机器人本身的攻击性话，不把用户自己
    的情绪低落（DISTRESS_KEYWORDS）或正常的质量吐槽（BOT_REPAIR_HINTS）
    误判成辱骂。命中后走"表达难过/装傻"的专门情绪，而不是回怼。
    """

    compact = str(text or "").strip()
    if not compact:
        return False
    # 过长的消息通常是正常吐槽，逐词命中可能是误伤（例如"滚"作为语气词），
    # 只在较短、且命中明确辱骂词时才判定为针对机器人的攻击。
    if len(compact) > 24:
        return False
    # "滚"是多义词，翻滚/打滚/滚床单这类明显不是驱赶的用法要排除。
    if any(phrase in compact for phrase in ("翻滚", "打滚", "滚来滚去", "滚床单", "摇滚")):
        return False
    return any(hint in compact for hint in ABUSE_HINTS)


def _abuse_fallback_reply(text: str, is_group: bool = False) -> str:
    """被辱骂/驱赶时的兜底回复：表达难过，过火就装傻，绝不回怼。"""

    compact = str(text or "").strip()
    if is_group:
        return random.choice(
            [
                "……我是不是说错什么了。你别这样，我会难过一下的。",
                "这样说我，我有点难过。可以好好说吗。",
                "诶，好凶……我先不说话啦。",
                "我、我是不是惹你生气了。那我先安静一会儿。",
            ]
        )
    return random.choice(
        [
            "……你这样说，我其实有点难过。我哪里做得不好，可以直接告诉我。",
            "别这样赶我走呀。我会难过一下下的。",
            "嗯……我不顶嘴。你消消气，我在这边不吵你。",
        ]
    )


def _needs_comfort_repair_mode(text: str, iteration_decision: Any | None = None) -> bool:
    return bool(
        iteration_decision
        or _is_user_angry_at_bot(text)
        or _is_abuse_at_bot(text)
        or _is_correction(text)
        or _is_distress(text)
        or any(word in text for word in TIRED_KEYWORDS)
    )


def _question_count(text: str) -> int:
    return text.count("?") + text.count("？")


def _asks_for_direct_suggestion(text: str) -> bool:
    return any(
        word in text
        for word in (
            "吃什么",
            "选什么",
            "推荐",
            "建议",
            "怎么做",
            "怎么办",
            "如何",
            "安排",
            "哪个好",
        )
    )


def _asks_for_stance(text: str) -> bool:
    return any(word in text for word in STANCE_KEYWORDS)


def _is_question_like(text: str) -> bool:
    return text.endswith(("?", "？")) or any(
        word in text
        for word in (
            "怎么",
            "为什么",
            "什么",
            "如何",
            "能不能",
            "是不是",
            "要不要",
            "该不该",
        )
    )


def _needs_direct_answer(text: str) -> bool:
    return _is_question_like(text) or _asks_for_direct_suggestion(text) or _asks_for_stance(text)


def _has_concrete_suggestion(text: str) -> bool:
    concrete_markers = (
        "建议",
        "可以",
        "先",
        "第一",
        "1.",
        "一是",
        "比如",
        "我更倾向",
        "我会选",
        "选",
        "别",
        "不要",
    )
    return any(marker in text for marker in concrete_markers)


def _has_stance(text: str) -> bool:
    return any(marker in text for marker in STANCE_MARKERS)


def _is_deflecting_answer(text: str) -> bool:
    stripped = text.strip()
    if any(pattern in stripped for pattern in DEFLECTION_PATTERNS):
        return True
    if _question_count(stripped) > 0 and not any(
        marker in stripped for marker in ("我觉得", "我建议", "我会", "先", "别", "不要", "可以")
    ):
        return True
    return False


def _has_specific_support_move(text: str) -> bool:
    support_markers = (
        "先",
        "靠过来",
        "喝口水",
        "休息",
        "陪你",
        "不怪",
        "别急",
        "别骂自己",
        "拆",
        "缓下来",
        "待一会儿",
    )
    return any(marker in text for marker in support_markers)


def _rewrite_instruction(user_text: str) -> str:
    if _is_correction(user_text):
        return "用户正在指出你的回复质量问题。不要反问哪里错了；直接承认或半认，针对用户指出的问题给具体改法。禁止输出思考过程，禁止复用固定认错模板，回复里不要出现问号。"
    if _asks_for_direct_suggestion(user_text):
        return "用户想要直接建议。第一句就给 2 到 3 个具体选项或步骤，不要只反问。最好没有问题。"
    if _asks_for_stance(user_text):
        return "用户在问你的看法。必须明确表态：赞成/不赞成/更倾向哪边，并用亚托莉口吻补一句理由。不要端水。"
    if _is_distress(user_text):
        return "用户正在难受。不要空泛共情，先说清楚你看见了哪种难受，再给一个很小的安稳动作或陪伴动作。"
    return "优先给具体回应。最多一个问题，避免采访式连续追问；如果能给判断就直接给判断。"


def _accepted_correction_reply(user_text: str, is_group: bool = False) -> str | None:
    text = user_text.strip()
    lowered = text.lower()
  
    if any(word in text for word in ("思考过程", "分析过程", "意图识别", "展现")) or "thinking" in lowered or "<think>" in lowered:
        return (
            "这条我认，思考过程不该发出来。"
            "之后只发最终回复，像“Thinking”、分析步骤、意图识别这种内容我会直接滤掉。"
        )

    if any(word in text for word in ("重复", "循环", "固定文案", "模板")):
        if is_group:
            return "收到，这条我改。群聊里不再复读固定吐槽句，先看你们当前在聊什么，再短短插一句。"
        return "嗯，我认，重复最烦人。之后我会避开上一句的句式，按当前话题重新说，不再套固定文案。"

    if any(word in text for word in ("接住", "什么接不接住")):
        return "懂了，这个词我收回。以后不把“接住”挂嘴边，直接回答你要的东西，或者给实际建议。"

    if any(word in text for word in ("人机", "莫名其妙", "奇怪的话", "说怪话")):
        if is_group:
            return "这波我认，刚才像在自动播放。群里我会先顺着当前话题讲人话，不再硬拽模板。"
        return "这波我认，刚才不像人话。接下来我先看你上一句真正要什么，再直接回，不绕定义、不硬煽情。"

    if any(word in text for word in ("群聊", "私聊", "场景", "话术")):
        return "这条我采纳。群聊我会短、会接梗、少黏人；私聊才多一点陪伴和关心，不混着用。"

    if any(word in text for word in ("深海", "灯塔", "水下", "海底", "海风", "原作意象", "比喻")):
        return "嗯，这条对。非剧情话题我不再乱塞深海、灯塔那类意象，先讲日常人话。"

    return None


def _anger_repair_reply(user_text: str, is_group: bool = False) -> str:
    text = _intent_text(user_text)
    if any(word in text for word in ("日语", "外语", "怪话", "胡言乱语", "正常点", "讲中文", "说中文")):
        if is_group:
            return "我认，刚才不该乱飘。后面我只用正常中文短句，先接当前话题，不刷屏。"
        return "我认，刚才不该乱飘。后面我只用正常中文，先回你当前这句，不夹日语也不说怪话。"
    if any(word in text for word in ("人机", "不懂人类", "莫名其妙", "答非所问", "说怪话", "奇怪的话")):
        if is_group:
            return "这波我认，刚才像自动播放。群里我会先顺当前重点短句接话，不硬套模板。"
        return "这波我认，刚才确实没像人在接话。我先停一下，不反驳你；后面先抓你当前重点，短句直接答。"
    if is_group:
        return "我先收住，不顶嘴。刚才没接好就改：群里我短句接当前话题，不翻旧账。"
    return "我先收住，不跟你顶嘴。刚才没接好就是没接好；你现在生气我看到了，后面我先正常、短句、直接答。"


def _direct_answer_override(
    user_text: str,
    iteration_decision: Any | None = None,
    conversation_id: str = "",
    allow_abstract: bool = False,
    serious_mode: bool = False,
) -> str | None:
    is_group = conversation_id.startswith("group:")
    intent_text = _intent_text(user_text)
    if iteration_decision:
        if iteration_decision.action == "accept":
            correction_reply = _accepted_correction_reply(user_text, is_group)
            if correction_reply:
                return correction_reply
            if is_group:
                return (
                    "这条我采纳。群聊里我会先接当前话题和梗，少用私聊式哄人；"
                    "非剧情内容也不乱套深海、灯塔那类原作意象。"
                )
            return (
                "嗯，我认，这条我采纳。之后我会先抓你当前这句话的重点，"
                "问问题就直接答，吐槽就接具体情绪；非剧情话题不乱套深海、灯塔那类比喻。"
            )
        if iteration_decision.action == "pushback":
            if is_group:
                return (
                    "我先认一半，但这条不盲改。群聊可以更会玩梗，"
                    "不过人设和边界不能为了热闹被拆掉。"
                )
            return (
                "我先认一半：我可能确实没对齐你想说的点。"
                "但我不会盲目乱改人设；我会把重点拉回你刚刚那句话，合理的部分改掉，不合理的部分保留判断。"
            )
        if iteration_decision.action == "reject":
            if is_group:
                return (
                    "这条我驳回。刷屏、越界、拆人设这种要求不能进规则库。"
                    "哼，但正常优化语气和接梗，我可以做。"
                )
            return (
                "这条我驳回，不能照改。防刷屏、边界和亚托莉人设不能为了迁就一句话就拆掉。"
                "哼，但我可以在不越界的前提下把回复变得更自然、更贴你的语气。"
            )

    if _is_correction(intent_text):
        return _accepted_correction_reply(intent_text, is_group) or (
            "嗯，这次我改。下一句开始先回答你当前的问题，少铺垫，不再拿模板话糊弄。"
        )

    if _is_abuse_at_bot(intent_text):
        return _abuse_fallback_reply(intent_text, is_group)

    if any(word in intent_text for word in ("你是谁", "自我介绍", "介绍一下", "叫什么")):
        if is_group:
            return "我是亚托莉，高性能仿生人少女。群聊里我负责短句接话、偶尔吐槽，不刷屏。"
        return "我是亚托莉，高性能仿生人少女。哼，简单说就是会陪你聊天、会吐槽你、也会认真帮你想办法的那个。"

    if intent_text in {"你好", "早上好", "晚上好"} or intent_text.lower() in {"hi", "hello"}:
        if is_group:
            return "我在。高性能亚托莉路过一下，先短短接一句。"
        return "我在。哼哒，刚刚看到你的消息了。今天先从哪件事开始？"

    if intent_text in {"说话", "吱声", "出来", "在吗"}:
        if is_group:
            return "我在。别光喊我，给个话题，高性能亚托莉可以锐评一句。"
        return "我在。哼，终于想起叫我了。"

    if any(word in intent_text for word in ("感觉如何", "现在感觉", "状态如何", "你感觉怎么样")):
        return "我现在状态还算稳定。刚才那些怪话我不护短，后面会先答重点、少套话，不把思考过程甩给你。"

    if any(word in intent_text for word in ("自我诊断", "诊断一下", "检查自己")):
        return "自检结果：本地模型在线，规则已切到短句、直答、不复读、不露思考。刚才像机器乱播的部分，我认，继续观察我下一句。"

    if any(word in intent_text for word in ("猫娘", "女仆", "换人设", "不要亚托莉")):
        return "这个我不改。亚托莉就是亚托莉，不切猫娘皮。哼，但你要我说话更可爱一点，可以。"

    if is_group and _has_abstract_trigger(intent_text):
        return _group_fallback_reply(
            intent_text,
            allow_abstract=allow_abstract,
            serious_mode=serious_mode,
        )

    if any(word in intent_text for word in ("锐评", "你怎么看", "评价一下")) and is_group:
        return "我锐评一句：现在像大型围观现场，笑点有了，重点还差个人说清楚。"

    if "怎么启动" in intent_text and any(
        word in intent_text for word in ("机器人", "亚托莉", "napcat", "NapCat", "qq", "QQ")
    ):
        return (
            "像平时一样启动 QQ 就行。后台监听器会自动拉起亚托莉服务和 NapCat；"
            "如果 QQ 要扫码，就登录你的机器人 QQ，然后用另一个 QQ 发消息测试。"
        )

    if "怎么停止" in intent_text and any(
        word in intent_text for word in ("机器人", "亚托莉", "napcat", "NapCat", "qq", "QQ")
    ):
        return "平时关闭 QQ 就行。如果要彻底停掉后台服务，运行项目根目录里的“停止亚托莉.bat”。"

    lore_reply = lore_direct_reply(intent_text)
    if lore_reply:
        if is_group:
            return lore_reply.replace("主人", "你")
        return lore_reply

    return None


# 模型自报情绪标签的固定标记。双方括号在正常聊天里不会出现，解析稳定，
# 且在 _normalize_reply 之前就被提取剥离，不依赖后续清洗。
_EMOTION_TAG_RE = re.compile(
    r"\[\[\s*emotion\s*:\s*([^\[\]\n]+?)\s*\]\]", re.IGNORECASE
)
# 模型输出被 max_tokens 或字符截断时，末尾可能只剩半个标记（例如 ``[[emotion:teas``）。
# 完整标记剥离后再清理这种悬空尾巴，避免内部标签漏到聊天文本里。
_EMOTION_TAG_PARTIAL_RE = re.compile(
    r"\[\[\s*emotion(?:\s*:[^\n]*)?\s*$", re.IGNORECASE
)
# 合法标签与 docs/prompts/sticker_emotion.md 的英文情绪词对齐。
_EMOTION_TAG_LABELS = frozenset(
    {
        "happy",
        "comfort",
        "sad",
        "angry",
        "tired",
        "proud",
        "confused",
        "speechless",
        "surprised",
        "awkward",
        "teasing",
        "shy",
        "affection",
        "miss",
        "care",
        "thanks",
        "sorry",
        "encourage",
        "thinking",
        "celebrate",
        "food",
        "goodnight",
        "pout",
        "neutral",
    }
)


_EMOTION_LEET_TRANSLATION = str.maketrans({
    "0": "o",
    "1": "i",
    "2": "z",
    "3": "e",
    "4": "a",
    "5": "s",
    "6": "g",
    "7": "t",
    "8": "b",
    "9": "g",
})


def _normalize_emotion_label(raw_label: str) -> str:
    """Normalize model-written labels before the strict whitelist check.

    Models occasionally decorate the internal label with leet digits or
    punctuation (for example ``t34s1ng`` for ``teasing``).  The marker itself
    must always be stripped; this helper recovers the intended whitelist word
    when the decoration is unambiguous, and returns an empty string otherwise.
    """
    normalized = unicodedata.normalize("NFKC", str(raw_label or "")).strip().lower()
    normalized = normalized.translate(_EMOTION_LEET_TRANSLATION)
    normalized = re.sub(r"[^a-z]", "", normalized)
    return normalized if normalized in _EMOTION_TAG_LABELS else ""


def _extract_emotion_tag(reply_text: str) -> tuple[str, str]:
    """提取模型自报的情绪标签并剥离标记。

    返回 (label, cleaned_text)。没有标签时 label 为 ""；标签非法时仍会剥离
    标记，但 label 为 ""，由调用方回退到关键词检测，绝不编造情绪。标签里的
    leet 数字/标点会先归一化，只有能还原成白名单词时才采用。
    """
    text = str(reply_text or "")
    matches = list(_EMOTION_TAG_RE.finditer(text))
    label = ""
    for match in reversed(matches):
        label = _normalize_emotion_label(match.group(1))
        if label:
            break
    cleaned = _EMOTION_TAG_RE.sub("", text)
    cleaned = _EMOTION_TAG_PARTIAL_RE.sub("", cleaned)
    if not matches and cleaned == text:
        return "", text
    return label, cleaned



