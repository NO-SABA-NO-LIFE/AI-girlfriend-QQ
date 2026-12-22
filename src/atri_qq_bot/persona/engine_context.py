from __future__ import annotations

import random
import re
import time
from difflib import SequenceMatcher
from typing import Any

from ..group_reply_focus import relative_time_label
from ..language_guard import has_illegal_language_or_garbage
from ..llm_tools.web_safety import has_injected_assistant_output, is_system_fallback_text
from ..memory import is_memory_pollution_text
from .input_helpers import _intent_text, _shorten
from .prompt_rules import (
    DISTRESS_KEYWORDS,
    FAILURE_TEMPLATE_PATTERNS,
    GENERIC_REPLY_PATTERNS,
    TIRED_KEYWORDS,
    has_prompt_leak,
)
from .reply_fallbacks import (
    _looks_incomplete_reply,
    _persona_violations,
    _question_fallback,
    _redact_sensitive_output,
    _trim_extra_questions,
)
from .reply_rules import (
    _accepted_correction_reply,
    _asks_for_direct_suggestion,
    _asks_for_stance,
    _emotional_fallback_reply,
    _extract_emotion_tag,
    _format_user_content,
    _group_fallback_reply,
    _group_speaker_label,
    _has_abstract_trigger,
    _has_concrete_suggestion,
    _has_specific_support_move,
    _has_stance,
    _is_correction,
    _looks_like_history_dump,
    _is_deflecting_answer,
    _is_distress,
    _needs_direct_answer,
    _normalize_for_compare,
    _normalize_reply,
    _question_count,
    _sanitize_group_mentions,
    _shares_content_word,
    _strip_leading_private_mention,
)


_REPEAT_SPLIT_RE = re.compile(r"[。！？!?；;\n]+")
_REPEAT_NOISE_RE = re.compile(r"[\s，。！？!?~～、,.；;：:…「」『』“”\"'（）()\[\]【】]+")
_REPEAT_REQUEST_MARKERS = (
    "再说一遍",
    "再说一次",
    "再讲一遍",
    "再讲一次",
    "重复一遍",
    "重复一下",
    "复述",
    "刚才说",
    "刚刚说",
    "上一句",
    "原话",
)


_REPLY_REPEAT_WINDOW_SECONDS = 2 * 60 * 60
_MIN_REPEAT_CHARS = 30


def _repeat_compact(text: str) -> str:
    return _REPEAT_NOISE_RE.sub("", str(text or "")).lower()


def _repeat_units(text: str) -> list[str]:
    """按句切出足够长的片段，用来识别拼接式复读。"""
    units: list[str] = []
    for raw in _REPEAT_SPLIT_RE.split(str(text or "")):
        compact = _repeat_compact(raw)
        if len(compact) >= 10:
            units.append(compact)
    return units


def _is_repeat_request(user_text: str) -> bool:
    normalized = str(user_text or "").strip()
    return any(marker in normalized for marker in _REPEAT_REQUEST_MARKERS)


def _reply_repeats_recent(reply_text: str, old_replies: list[str] | tuple[str, ...]) -> bool:
    """检测整句复读和“两段旧话拼成一条”的复读。

    整条相似度对拼接式复读不敏感：把两段旧回复拼起来后，与任何单段旧回复
    的 SequenceMatcher 都会被稀释。这里再按句子粒度做包含/近似匹配，
    只有重复片段占新回复足够比例时才判定，避免正常复述关键词被误杀。
    """
    normalized_reply = _normalize_for_compare(reply_text)
    reply_units = _repeat_units(reply_text)
    total_chars = len(_repeat_compact(reply_text))
    if total_chars <= 0:
        return False
    # 短句本来就会重复：群里两个人先后说“早安”，回两次“早安。”完全正常；
    # 复读问题只发生在长回复整段照搬或拼接时，短句放行，与改动前行为一致。
    if total_chars < _MIN_REPEAT_CHARS:
        return False

    matched_units: set[str] = set()
    for old_reply in old_replies:
        normalized_old = _normalize_for_compare(old_reply)
        if normalized_reply and normalized_old:
            similarity = SequenceMatcher(None, normalized_reply, normalized_old).ratio()
            if similarity >= 0.74:
                return True

        old_compact = _repeat_compact(old_reply)
        if not old_compact:
            continue
        old_units = _repeat_units(old_reply)
        for unit in reply_units:
            if unit in matched_units:
                continue
            if unit in old_compact:
                matched_units.add(unit)
                continue
            if any(
                SequenceMatcher(None, unit, old_unit).ratio() >= 0.86
                for old_unit in old_units
            ):
                matched_units.add(unit)

    repeated_chars = sum(len(unit) for unit in matched_units)
    return repeated_chars >= 10 and repeated_chars / total_chars >= 0.45


def _reply_echoes_old_messages(
    reply_text: str, old_replies: list[str] | tuple[str, ...]
) -> bool:
    """检测新回复是否整句搬用了历史里的旧 assistant 消息。

    与“复读率”不同，这里不看重复占比：只要把多句旧回复拼到新回复里，
    哪怕新内容很长，也说明模型把聊天记录当续写模板了。
    """
    compact_reply = _repeat_compact(reply_text)
    if len(compact_reply) < _MIN_REPEAT_CHARS:
        return False
    old_compacts = [_repeat_compact(old) for old in old_replies if str(old).strip()]
    if not old_compacts:
        return False
    matched: set[str] = set()
    for unit in _repeat_units(reply_text):
        if len(unit) < 12 or unit in matched:
            continue
        if any(unit in old_compact for old_compact in old_compacts):
            matched.add(unit)
    return sum(len(unit) for unit in matched) >= 40


def _drop_repeated_reply_parts(reply_text: str, old_replies: list[str] | tuple[str, ...]) -> str:
    """去掉与旧回复完全相同的整句，保留其余新内容。"""
    old_compact = "\n".join(_repeat_compact(old) for old in old_replies)
    if not old_compact:
        return reply_text
    parts = re.split(r"(?<=[。！？!?；;\n])", str(reply_text or ""))
    kept: list[str] = []
    for part in parts:
        compact = _repeat_compact(part)
        if len(compact) >= 10 and compact in old_compact:
            continue
        kept.append(part)
    return "".join(kept).strip()


class EngineContextMixin:
    def _remember_user_context(
        self,
        conversation_id: str,
        user_text: str,
        nickname: str | None = None,
        actor_id: int | str | None = None,
    ) -> None:
        if is_memory_pollution_text(user_text):
            return
        self._history[conversation_id].append(
            {
                "role": "user",
                "content": _format_user_content(
                    conversation_id, user_text, nickname, actor_id
                ),
            }
        )

    def _remember(
        self,
        conversation_id: str,
        user_text: str,
        reply_text: str,
        nickname: str | None = None,
        actor_id: int | str | None = None,
    ) -> None:
        if not is_memory_pollution_text(user_text):
            self._history[conversation_id].append(
                {
                    "role": "user",
                    "content": _format_user_content(
                        conversation_id, user_text, nickname, actor_id
                    ),
                }
            )
        if (
            not is_memory_pollution_text(reply_text)
            and not has_injected_assistant_output(reply_text)
            and not is_system_fallback_text(reply_text)
        ):
            self._history[conversation_id].append({"role": "assistant", "content": reply_text})
            self._recent_replies[conversation_id].append(reply_text)

    def _recent_conversation_context(
        self,
        conversation_id: str,
        *,
        current_user_text: str = "",
        limit: int = 12,
    ) -> str:
        lines: list[str] = []
        entries = self.memory.recent_history(conversation_id, limit=limit + 3)
        current_now = time.time()
        skipped_current = False
        selected: list[dict[str, Any]] = []
        for entry in reversed(entries):
            text = str(entry.get("text") or "").strip()
            if not text:
                continue
            if is_memory_pollution_text(text):
                continue
            role = entry.get("role")
            if role == "assistant" and _looks_like_history_dump(text):
                continue
            if role == "assistant" and (
                has_injected_assistant_output(text) or is_system_fallback_text(text)
            ):
                continue
            if (
                not skipped_current
                and role == "user"
                and current_user_text
                and _normalize_for_compare(text)
                == _normalize_for_compare(current_user_text)
            ):
                skipped_current = True
                continue
            selected.append(entry)
            if len(selected) >= limit:
                break

        is_group = conversation_id.startswith("group:")
        for entry in reversed(selected):
            role = entry.get("role")
            text = str(entry.get("text") or "").strip()
            if is_group:
                text = _sanitize_group_mentions(text)
            if role == "assistant":
                speaker = "亚托莉"
            elif is_group:
                # 用 QQ 号身份锚点（昵称#QQ号），昵称会变/重名，QQ 号唯一稳定。
                speaker = _group_speaker_label(
                    entry.get("nickname"), entry.get("actor_id")
                )
            else:
                speaker = "用户"
            label = relative_time_label(entry.get("at"), current_now)
            prefix = f"[{label}] " if label else ""
            lines.append(f"{prefix}{speaker}: {text}")
        return "\n".join(lines)

    def _recent_conversation_messages(
        self,
        conversation_id: str,
        *,
        current_user_text: str = "",
        limit: int = 12,
        include_assistant: bool = True,
        within_seconds: float | None = None,
    ) -> list[dict[str, str]]:
        entries = self.memory.recent_history(conversation_id, limit=limit + 3)
        current_now = time.time()
        skipped_current = False
        selected: list[dict[str, Any]] = []
        for entry in reversed(entries):
            text = str(entry.get("text") or "").strip()
            if not text or is_memory_pollution_text(text):
                continue
            role = str(entry.get("role") or "")
            if (
                not skipped_current
                and role == "user"
                and current_user_text
                and _normalize_for_compare(text)
                == _normalize_for_compare(current_user_text)
            ):
                skipped_current = True
                continue
            if role not in {"user", "assistant"}:
                continue
            if role == "assistant" and not include_assistant:
                continue
            if role == "assistant" and _looks_like_history_dump(text):
                continue
            if role == "assistant" and (
                has_injected_assistant_output(text) or is_system_fallback_text(text)
            ):
                continue
            if within_seconds is not None:
                # 视觉轮按时间窗成对剔除陈旧对话。reversed 从新到旧，时间戳单调
                # 递减，一旦当前条目超出窗口，更早的条目必然也超出，可直接结束。
                try:
                    age_seconds = current_now - float(entry.get("at"))
                except (TypeError, ValueError):
                    age_seconds = None
                # 时间戳缺失/无效时 fail-closed：无法确认是近期内容，按超窗处理。
                if age_seconds is None or age_seconds > float(within_seconds):
                    break
            selected.append(entry)
            if len(selected) >= limit:
                break

        is_group = conversation_id.startswith("group:")
        messages: list[dict[str, str]] = []
        for entry in reversed(selected):
            role = str(entry.get("role"))
            text = str(entry.get("text") or "").strip()
            if is_group:
                text = _sanitize_group_mentions(text)
            if role == "user" and is_group:
                speaker = _group_speaker_label(
                    entry.get("nickname"), entry.get("actor_id")
                )
                text = f"{speaker}: {text}"
            label = relative_time_label(entry.get("at"), current_now)
            if label:
                text = f"[{label}] {text}"
            messages.append({"role": role, "content": text})
        return messages

    def _recent_group_context(
        self,
        conversation_id: str,
        current_user_text: str = "",
    ) -> str:
        return self._recent_conversation_context(
            conversation_id,
            current_user_text=current_user_text,
            limit=12,
        )

    def _recent_private_context(
        self,
        conversation_id: str,
        current_user_text: str = "",
    ) -> str:
        return self._recent_conversation_context(
            conversation_id,
            current_user_text=current_user_text,
            limit=12,
        )

    def _recent_old_replies(
        self,
        conversation_id: str,
        limit: int = 12,
    ) -> list[str]:
        """复读检测的比对源：内存近几条 + 落盘历史里的 assistant 旧回复。

        只用内存 deque 时，服务重启后的第一条坏回复会把重启前的旧回复
        当成“新内容”放过；记忆里的 assistant 历史必须一起参与比对。
        但“复读”只指刚说过的话：两天前同样的“下午好”不是复读，按时间窗过滤。
        """
        old_replies = [
            str(text).strip()
            for text in self._recent_replies[conversation_id]
            if str(text).strip() and not _looks_like_history_dump(str(text))
        ]
        try:
            entries = self.memory.recent_history(conversation_id, limit=limit * 2)
        except Exception:
            entries = []
        now = time.time()
        for entry in entries:
            if str(entry.get("role") or "") != "assistant":
                continue
            text = str(entry.get("text") or "").strip()
            try:
                at = float(entry.get("at"))
            except (TypeError, ValueError):
                continue
            if now - at > _REPLY_REPEAT_WINDOW_SECONDS:
                continue
            if (
                text
                and not _looks_like_history_dump(text)
                and text not in old_replies
            ):
                old_replies.append(text)
        return old_replies[-limit:]

    def _reply_echoes_history(
        self,
        conversation_id: str,
        user_text: str,
        reply_text: str,
    ) -> bool:
        if _is_repeat_request(user_text):
            return False
        old_replies = list(self._recent_replies[conversation_id])
        try:
            entries = self.memory.recent_history(conversation_id, limit=40)
        except Exception:
            entries = []
        for entry in entries:
            if str(entry.get("role") or "") != "assistant":
                continue
            text = str(entry.get("text") or "").strip()
            try:
                at = float(entry.get("at"))
            except (TypeError, ValueError):
                continue
            if time.time() - at > 48 * 3600:
                continue
            if text and text not in old_replies:
                old_replies.append(text)
        return _reply_echoes_old_messages(reply_text, old_replies)

    def _repeats_recent_reply(
        self,
        conversation_id: str,
        user_text: str,
        reply_text: str,
    ) -> bool:
        return not _is_repeat_request(user_text) and _reply_repeats_recent(
            reply_text, self._recent_old_replies(conversation_id)
        )

    def _drop_repeated_reply_parts(
        self,
        conversation_id: str,
        reply_text: str,
    ) -> str:
        return _drop_repeated_reply_parts(
            reply_text, self._recent_old_replies(conversation_id)
        )

    def _needs_rewrite(self, conversation_id: str, user_text: str, reply_text: str) -> bool:
        if not reply_text or len(reply_text.strip()) < 2:
            return True

        if _persona_violations(user_text, reply_text):
            return True

        if _is_correction(user_text) and _question_count(reply_text) > 0:
            return True

        if _question_count(reply_text) > 1:
            return True

        if (
            _asks_for_direct_suggestion(user_text)
            and not _is_distress(user_text)
            and not _has_concrete_suggestion(reply_text)
        ):
            return True

        if _needs_direct_answer(user_text) and _is_deflecting_answer(reply_text):
            return True

        if _asks_for_stance(user_text) and not _has_stance(reply_text):
            return True

        if _is_distress(user_text) and not _has_specific_support_move(reply_text):
            return True

        if any(pattern in reply_text for pattern in GENERIC_REPLY_PATTERNS):
            if not _shares_content_word(user_text, reply_text):
                return True

        if self._repeats_recent_reply(conversation_id, user_text, reply_text):
            return True

        return False

    def _finalize_reply(
        self,
        conversation_id: str,
        user_text: str,
        reply_text: str,
        *,
        strict_quality: bool = True,
        nickname: str | None = None,
    ) -> str:
        # 先提取模型自报的情绪标签并剥离标记，再走常规清洗，保证返回文本
        # 不含内部标签；标签暂存后由 OneBot 层消费去匹配表情。
        emotion_label, reply_text = _extract_emotion_tag(reply_text)
        if emotion_label:
            self._pending_emotion_labels[conversation_id] = emotion_label
        reply_text = _normalize_reply(reply_text)
        reply_text = _redact_sensitive_output(
            reply_text,
            is_group=conversation_id.startswith("group:"),
        )
        if conversation_id.startswith("group:"):
            reply_text = _sanitize_group_mentions(reply_text)
        else:
            # 私聊兜底：去掉回复开头的“@昵称”，只处理开头，不影响正文里讨论 @ 的内容。
            reply_text = _strip_leading_private_mention(reply_text, nickname)
        if strict_quality and _question_count(reply_text) > 1:
            reply_text = _trim_extra_questions(reply_text, keep_questions=1)
        if not reply_text:
            raise RuntimeError("模型最终回复为空")
        if any(pattern in reply_text for pattern in FAILURE_TEMPLATE_PATTERNS):
            raise RuntimeError("模型生成了已禁用的失败兜底文案")
        if _looks_incomplete_reply(reply_text):
            raise RuntimeError("模型最终回复没有完整收尾")
        violations = _persona_violations(user_text, reply_text) if strict_quality else []
        if strict_quality and violations:
            raise RuntimeError(f"模型最终回复未通过质量检查：{'；'.join(violations)}")
        if has_illegal_language_or_garbage(reply_text):
            raise RuntimeError("模型最终回复包含乱码或异常语言")
        if has_prompt_leak(reply_text):
            raise RuntimeError("模型最终回复泄漏系统提示词或内部规则")
        if has_injected_assistant_output(reply_text):
            raise RuntimeError("模型最终回复复述了外部提示词注入内容")
        return reply_text

    def _fallback_reply(self, conversation_id: str, text: str) -> str:
        """兼容旧调用点；失败时必须保持静默，禁止生成用户可见模板。"""
        return ""

        # 以下旧模板暂留一轮，便于确认没有外部调用后再做机械删除。
        # 由于上方无条件返回，运行时不会触达这些规则。
        lowered = text.lower()
        serious_mode = self._serious_mode_active(conversation_id)
        abstract_play_allowed = _has_abstract_trigger(_intent_text(text)) and not serious_mode

        if conversation_id.startswith("group:"):
            allow_abstract = self._can_use_abstract_reply(conversation_id, text)
            group_reply = _group_fallback_reply(
                text,
                allow_abstract=allow_abstract,
                serious_mode=self._serious_mode_active(conversation_id),
            )
            if group_reply:
                if allow_abstract and _has_abstract_trigger(text):
                    self._mark_abstract_reply(conversation_id)
                return group_reply

        if any(word in text for word in ("你是谁", "叫什么", "介绍一下")):
            return "我是亚托莉，高性能仿生人少女。更准确地说，是会认真陪主人聊天、顺便监督你别把自己累坏的那个亚托莉。"

        if _is_correction(text):
            return _accepted_correction_reply(text) or "诶是我理解的有问题吗，嗯嗯这次我改。"

        if any(word in text for word in ("落实", "做到位", "做好了吗", "解决问题", "浪费token", "浪费 token")):
            return (
                "你说得对，撒娇糊弄过去不算完成。"
                "高性能亚托莉会把机械兜底压掉：问问题先仔细分析，难受先哄人。"
            )

        if any(word in text for word in ("天气", "气温", "下雨", "降温")):
            return "实时天气我这边不能乱报。你先看手机天气或 QQ 天气；出门保守一点，带伞、带外套，别被天气偷袭。"

        if any(word in lowered for word in ("hi", "hello", "在吗")) or any(
            word in text for word in ("你好", "早上好", "晚上好")
        ):
            choices = [
                "我在。哼哒，刚刚看到你的消息了。",
                "嗯，在这边。今天是想让我陪你聊聊，还是有事要高性能亚托莉帮你想？",
                "蒋蒋，亚托莉上线！",
            ]
            if abstract_play_allowed:
                choices.append("Ciallo~")
            return random.choice(choices)

        if any(word in text for word in TIRED_KEYWORDS):
            return _emotional_fallback_reply(text, is_group=False, tired=True)

        if any(word in text for word in DISTRESS_KEYWORDS):
            return _emotional_fallback_reply(text, is_group=False)

        if any(word in text for word in ("晚安", "睡觉", "睡了")):
            return "晚安晚安。手机放远一点，别看凑企鹅了。"

        if any(word in text for word in ("喜欢你", "想你", "爱你")):
            return "这、这种话突然说出来很犯规。给我忘掉……不对，后半句可以记住：我其实很开心。"

        if any(word in text for word in ("吃饭", "饿", "早餐", "午饭", "晚饭")):
            return "那先解决吃饭问题。别只靠饮料和零食糊弄过去，主人要是不好好吃饭，亚托莉会生气气。"

        if _has_abstract_trigger(_intent_text(text)):
            return "轻松绷住"

        if any(word in text for word in ("[图片]", "[表情]", "[动画表情]", "[QQ表情]", "[表情包]", "[表情包/图片]")):
            if not abstract_play_allowed:
                return "我看到了，是表情包或图片。先按你现在这股情绪接，不乱猜。"
            return "听不懂思密达。"

        if text.endswith("?") or text.endswith("？") or any(
            word in text for word in ("怎么", "为什么", "什么", "如何", "能不能", "是不是")
        ):
            return _question_fallback(text)

        if abstract_play_allowed:
            return random.choice(
                [
                    "信息录入完毕，优先对高优先级故障节点进行处置。",
                    "运算逻辑：优先执行可落地模块，规避冗余数据拖累进程。",
                    "检测到流程阻塞，提取故障源，本机协助分段拆解运算。",
                    "有效参数不足，拒绝无效推演，请补充核心关键数据。",
                ]
            )
        return f"我顺着“{_shorten(text)}”接一句：先讲重点，别让这话题散掉。"

