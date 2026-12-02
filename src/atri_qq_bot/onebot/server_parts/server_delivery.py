from __future__ import annotations

import asyncio
import contextlib
import copy
import json
import logging
import math
import time
import uuid
from collections import deque
from collections.abc import Sequence
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable

from ...message_plan import (
    OutgoingMessage,
    outgoing_to_onebot_message,
    outgoing_to_segments,  # type: ignore[import-not-found]
)
from ...music import SingingDecision
from ...toolbox_parts.visual_origin import (
    ImageOrigin,
    MESSAGE_ID_META_KEY,
    MESSAGE_ORDER_META_KEY,
    ORIGIN_META_KEY,
    SEGMENT_INDEX_META_KEY,
    SENDER_NAME_META_KEY as SENDER_NAME_META_KEY,
    image_origin_from_segment,
    is_visual_segment,
    segment_data,
    stamp_visual_segments,
    visual_origin_key_from_segment,
    visual_origin_keys,
)
from ...voice import VoiceRequest, split_spoken_text
from .. import server as _server
from ..message_batch import _message_to_segments
from ..message_parser import (
    extract_plain_text,
    extract_reply_inline_message,
    extract_reply_message_id,
)
from ..reply_budget import reply_phase
from ..reply_policy import is_bot_mentioned, normalize_dedup_key
from ..visual_followup import referenced_message_id
from .helpers import (
    _conversation_id,
    _event_has_visual_material,
    _is_visual_followup,
    _merge_pending_visual_event,
    _message_gap_delay,
    _message_queue_id,
    _nickname,
    _onebot_action_error_detail,
    _pending_visual_key,
    _quoted_payload_matches,
    _quoted_response_data,
    _require_onebot_action_success,
    _send_delay,
    _typing_delay,
    _voice_remaining_text,
)

LOGGER = logging.getLogger("atri.onebot")

_SEND_RESERVE_SECONDS = 1.0


class _DeliveryDeadlineExceeded(TimeoutError):
    """The turn ended before a OneBot send was acknowledged."""


class _PartialDelivery(str):
    """The acknowledged text of a reply that stopped before completion."""


async def _pause_before_delivery(
    delay: float, deadline: float | None, sends_left: int = 1,
) -> None:
    if deadline is not None:
        remaining = deadline - asyncio.get_running_loop().time()
        delay = min(delay, remaining / sends_left - _SEND_RESERVE_SECONDS)
    if delay > 0:
        await asyncio.sleep(delay)


# 群内重复内容去重窗口：该秒数内意思相同的消息只回复一次。
GROUP_DEDUP_WINDOW_SECONDS = 120.0

# 引用图片与“最近一次情报生成时间”的最大偏差：超出说明引用的是别的图。
_HD2_QUOTED_MATCH_SECONDS = 180.0

def cached_origin_name(cached: Any, current_person_id: str) -> str:
    """从视觉缓存条目计算需要标注的发送者名（空串表示无需标注）。

    缓存条目为 (时间戳, 结果, 发送者QQ, 发送者昵称)，兼容旧的 2 元组。
    能确认发送者时：本人发的图返回空、别人发的图返回昵称（缺昵称退回 QQ）；
    发送者 ID 缺失但留有昵称时按昵称标注，绝不默认成当前人。
    """

    if not isinstance(cached, tuple):
        return ""
    sender_id = cached[2] if len(cached) > 2 else ""
    sender_name = cached[3] if len(cached) > 3 else ""
    if sender_id:
        if sender_id == current_person_id:
            return ""
        return str(sender_name or sender_id)
    return str(sender_name or "")


def _sender_display_name(sender: Any) -> str:
    """从 OneBot sender dict 提取显示名：群名片优先，昵称次之，都没有则空串。

    引用消息的 sender 可能缺失字段，这里统一做防御性提取，不抛异常。
    """

    if not isinstance(sender, dict):
        return ""
    for key in ("card", "nickname"):
        value = sender.get(key)
        if value is None:
            continue
        text = str(value).strip()
        if text:
            return text
    user_id = sender.get("user_id")
    return str(user_id).strip() if user_id not in (None, "") else ""


def _sender_user_id(sender: Any) -> str:
    """从 OneBot sender dict 取发送者 QQ 号；缺失时返回空串。"""

    if not isinstance(sender, dict):
        return ""
    user_id = sender.get("user_id")
    return str(user_id).strip() if user_id not in (None, "") else ""


def _coerce_message_time(value: Any) -> float:
    """把 OneBot 的 time 字段转成秒级时间戳；非法值一律当作未知（0）。"""

    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return 0.0
    return seconds if math.isfinite(seconds) and seconds > 0 else 0.0


def _format_relative_age(at: float) -> str:
    """把时间戳转成“约 N 分钟前”；用于标注引用消息发生得多久以前。"""

    if not at:
        return ""
    delta = max(0.0, time.time() - float(at))
    if delta < 60:
        return "不到 1 分钟前"
    if delta < 3600:
        return f"约 {int(delta // 60)} 分钟前"
    if delta < 86400:
        return f"约 {int(delta // 3600)} 小时前"
    return f"约 {int(delta // 86400)} 天前"


def _message_id_from_result(result: Any) -> str:
    """从 OneBot 发送回执里取 message_id；缺失或异常一律返回空串。

    只用于“这张图是不是我刚发的那张”的精确比对，取不到就退回纯元信息判断，
    绝不能因为它影响发送本身。
    """
    if not isinstance(result, dict):
        return ""
    data = result.get("data")
    if not isinstance(data, dict):
        return ""
    raw = data.get("message_id")
    if raw is None:
        return ""
    return str(raw).strip()


def _quoted_image_is_sticker(segments: Any) -> bool:
    """引用里的图片是不是表情/表情包（而不是普通截图或情报图）。

    QQ 的收藏表情通常以 ``image`` 段到达，但带 ``sub_type=1`` 或
    ``summary="[动画表情]"``；这类图片永远不可能是战线图，不能触发复用拦截。
    """
    for segment in segments or []:
        if not isinstance(segment, dict):
            continue
        if str(segment.get("type") or "").lower() != "image":
            continue
        data = segment.get("data") if isinstance(segment.get("data"), dict) else {}
        try:
            if int(data.get("sub_type") or 0) == 1:
                return True
        except (TypeError, ValueError):
            pass
        if "表情" in str(data.get("summary") or ""):
            return True
    return False


def _quoted_media_kinds(segments: Any) -> str:
    """概括引用消息里有哪些媒体段，返回“图片/表情/语音”这类描述。"""

    kinds: list[str] = []
    for segment in segments or []:
        if not isinstance(segment, dict):
            continue
        kind = str(segment.get("type") or "").lower()
        label = {
            "image": "图片",
            "mface": "表情",
            "marketface": "表情",
            "record": "语音",
        }.get(kind, "")
        if label and label not in kinds:
            kinds.append(label)
    return "、".join(kinds)


def _history_event_time(event: dict[str, Any]) -> datetime | None:
    """读取 OneBot 历史消息的 epoch 秒，异常记录不参与时间范围判断。"""

    try:
        return datetime.fromtimestamp(float(event.get("time")), timezone.utc)
    except (TypeError, ValueError, OSError):
        return None


def _outgoing_delay_text(
    messages: list[Any],
    fallback_text: str | None = None,
) -> str:
    """估算打字耗时要用的文本：文本取正文，语音等取将要发出的文本。"""
    for message in messages:
        if getattr(message, "kind", "") == "text":
            content = str(getattr(message, "content", "") or "").strip()
            if content:
                return content
    if fallback_text:
        return str(fallback_text)
    return "".join(str(getattr(message, "content", "") or "") for message in messages)


class OneBotDeliveryMixin:
    async def send_group_summary(self, group_id: str, image_path: str) -> None:
        """将总结 PNG 作为 QQ 图片消息发送到对应群聊。"""
        websocket = self._first_active_websocket()
        if websocket is None:
            raise RuntimeError("NapCat 当前未连接，无法发送群聊总结")
        path = Path(str(image_path)).expanduser().resolve()
        if not path.is_file():
            raise FileNotFoundError(f"群聊总结图片不存在：{path}")
        result = await self.call_action_and_wait(
            websocket,
            "send_group_msg",
            {
                "group_id": str(group_id),
                "message": [{"type": "image", "data": {"file": str(path), "cache": 0}}],
            },
            15.0,
        )
        self._require_message_delivery(result)

    def _singing_outgoing(
        self,
        event: dict[str, Any],
        user_text: str,
        decision: SingingDecision,
    ) -> tuple[list[OutgoingMessage], str]:
        """将点歌决策转换为唯一一种 OneBot 输出，并记录可诊断事件。"""

        voice_request = VoiceRequest(
            text=str(user_text or "")[: max(20, int(self.config.voice_max_chars))],
            reason="explicit_request",
            mode="singing",
        )
        if decision.song is not None:
            fallback_text = f"《{decision.song.title}》完整歌曲"
            message = OutgoingMessage("record", str(decision.song.path))
            self._log_voice_event(
                event,
                "complete_song_selected",
                request=voice_request,
                message=message,
                error=decision.reason,
            )
            return [message], fallback_text

        if not decision.handled:
            return [], ""
        reply_text = decision.reply_text
        self._log_voice_event(
            event,
            "song_unavailable" if decision.reason not in {"catalog", "stopped"} else "singing_guidance",
            request=voice_request,
            error=decision.reason,
        )
        return [OutgoingMessage("text", reply_text)], ""

    async def _resolve_quoted_message(
        self,
        websocket: Any,
        event: dict[str, Any],
        *,
        deadline: float | None = None,
        on_resolved: Callable[[str, dict[str, Any], Any], None] | None = None,
    ) -> tuple[str, str, list[dict[str, Any]], str, str, float]:
        """解析用户引用的消息，供本轮模型和多模态工具共同使用。

        QQ/OneBot 的 reply 消息段通常只携带目标消息 ID；若事件没有直接
        附带原文，就按需调用 ``get_msg``。读取失败时保留“存在引用”的
        明确信息，但绝不根据 ID 猜测原文。

        返回 ``(消息ID, 原文, 段列表, 发送者显示名, 发送者QQ, 发送时间)``。
        后两项用于给模型标注引用来源（例如“这是你自己 3 分钟前发的战线图”），
        让它在评论旧情报时不必重新查询一次；拿不到时为空串 / 0。
        """

        message_id = referenced_message_id(event)
        if not message_id:
            return "", "", [], "", "", 0.0

        bot_qq = getattr(getattr(self, "config", None), "bot_qq", None)
        reply_payload = event.get("reply")
        inline_message = None
        if isinstance(reply_payload, dict) and _quoted_payload_matches(event, message_id, reply_payload, bot_qq):
            inline_message = extract_reply_inline_message(event)
        if inline_message is not None:
            if on_resolved is not None:
                on_resolved(message_id, reply_payload, inline_message)
            inline_sender = reply_payload.get("sender")
            return (
                message_id,
                extract_plain_text(inline_message),
                _message_to_segments(inline_message),
                _sender_display_name(inline_sender),
                _sender_user_id(inline_sender),
                _coerce_message_time(reply_payload.get("time")),
            )

        request_id: int | str = int(message_id) if message_id.isdigit() else message_id
        try:
            async with reply_phase(deadline):
                result = await self.call_action_and_wait(
                    websocket,
                    "get_msg",
                    {"message_id": request_id},
                    3.0,
                )
            data = _quoted_response_data(event, message_id, result, bot_qq)
            if data is not None and (quoted_message := data.get("message")) is not None:
                if on_resolved is not None:
                    on_resolved(message_id, data, quoted_message)
                return (
                    message_id,
                    extract_plain_text(quoted_message),
                    _message_to_segments(quoted_message),
                    _sender_display_name(data.get("sender")),
                    _sender_user_id(data.get("sender")),
                    _coerce_message_time(data.get("time")),
                )
        except TimeoutError:
            LOGGER.debug("引用消息读取到达时限：message_id=%s", message_id)
        except Exception as exc:
            LOGGER.warning("引用消息读取失败：message_id=%s error=%s", message_id, exc)

        return message_id, "[引用消息原文暂时无法读取]", [], "", "", 0.0

    def _event_with_quoted_message(
        self,
        event: dict[str, Any],
        quoted_segments: list[dict[str, Any]],
        quoted_sender_name: str = "",
        *,
        quoted_message_id: str = "",
        quoted_sender_id: str = "",
        quoted_sent_at: float = 0.0,
    ) -> dict[str, Any]:
        """把引用消息的媒体段合并到本轮分析事件，不改变原始事件。

        若引用的是别人发的图片，在图片段内部字段标注真实发送者，下游
        toolbox 会生成归属提示，避免把引用图片当成当前用户发的。
        """

        if not quoted_segments:
            return event
        marked_segments = stamp_visual_segments(
            {"message": quoted_segments}, origin="quoted",
            message_id=quoted_message_id, sender_id=quoted_sender_id,
            sender_name=quoted_sender_name, sent_at=quoted_sent_at,
        )["message"]
        merged = dict(event)
        current_segments = _message_to_segments(event.get("message"))
        merged["message"] = (
            [{"type": "text", "data": {"text": "[引用消息]"}}]
            + marked_segments
            + [{"type": "text", "data": {"text": "\n[当前消息]"}}]
            + current_segments
        )
        return merged

    def _quoted_provenance(
        self,
        sender_name: str,
        sender_id: str,
        sent_at: float,
        quoted_text: str,
        quoted_segments: list[dict[str, Any]],
        conversation_id: str,
        quoted_message_id: str = "",
    ) -> str:
        """拼一条给模型看的引用来源说明；没有引用内容时返回空串。

        只补事实（谁、多久以前、什么类型、是不是刚发的情报图），不写任何
        “不许查询”的规则，让模型自己判断该不该重新取数。
        """

        if not (str(quoted_text or "").strip() or quoted_segments):
            # 没有引用内容就清掉“正在看自家情报图”的标记，避免它残留到下一轮。
            from .server_connection import _clear_quoted_own_intel

            _clear_quoted_own_intel(self, conversation_id)
            return ""
        config = getattr(self, "config", None)
        bot_qq = str(getattr(config, "bot_qq", "") or "")
        is_bot = bool(sender_id) and bool(bot_qq) and str(sender_id) == bot_qq
        name = str(sender_name or "").strip()
        if is_bot:
            who = f"{name or '亚托莉'}（你自己发的）"
        elif name:
            who = name
        else:
            who = "未知发送者"

        parts = [who]
        when = _format_relative_age(sent_at)
        if when:
            parts.append(when)
        media = _quoted_media_kinds(quoted_segments)
        parts.append(media or "文字")

        intel_note = ""
        if (
            is_bot
            and "图片" in media
            and not _quoted_image_is_sticker(quoted_segments)
        ):
            from .server_connection import _hd2_last_intel_entry, _hd2_msg_ids_of

            entry = _hd2_last_intel_entry(self, conversation_id)
            if entry:
                command, _entity, noted_at = entry
                noted = float(noted_at or 0.0)
                age = time.time() - noted
                # 优先按消息 ID 精确比对：她 3 分钟内连发两张图时也能分清。
                # 没有记录到 ID（老数据、发送回执没带 id）才退回时间窗判断。
                known_ids = _hd2_msg_ids_of(self, conversation_id)
                if known_ids:
                    same_image = str(quoted_message_id or "") in known_ids
                else:
                    at = float(sent_at or 0.0)
                    same_image = (not at) or (
                        abs(at - noted) <= _HD2_QUOTED_MATCH_SECONDS
                    )
                if age <= 600 and same_image:  # 10 分钟内：确实是她刚发的那张情报图
                    intel_note = (
                        f"，疑似刚用 /{command} 生成的情报图"
                        f"（{_format_relative_age(noted_at)}）"
                    )
        # 命中“自家情报图”时打标记：这一轮执行器复用结果也不会再补发同一张图。
        from .server_connection import _clear_quoted_own_intel, _mark_quoted_own_intel

        if intel_note:
            _mark_quoted_own_intel(self, conversation_id)
        else:
            _clear_quoted_own_intel(self, conversation_id)
        return "，".join(parts) + intel_note

    def _allow_poke_back(self, event: dict[str, Any]) -> bool:
        """回戳动作的会话级短冷却：正常连续戳都能回戳，只防秒级狂戳刷屏。"""

        return self._poke_cooldown_passed(
            event, "_last_poke_back_at", _server.POKE_BACK_COOLDOWN_SECONDS
        )

    def _allow_poke_text(self, event: dict[str, Any]) -> bool:
        """文字回复的会话级长冷却：避免连续戳产生大段文字刷屏。"""

        return self._poke_cooldown_passed(
            event, "_last_poke_text_at", _server.POKE_TEXT_COOLDOWN_SECONDS
        )

    def _poke_cooldown_passed(
        self, event: dict[str, Any], store_name: str, cooldown_seconds: float
    ) -> bool:
        key = _message_queue_id(event)
        now = time.time()
        store = getattr(self, store_name, None)
        if store is None:
            store = {}
            setattr(self, store_name, store)
        if now - store.get(key, 0.0) < cooldown_seconds:
            return False
        store[key] = now
        return True

    def _mark_pending_group_visual_consumed(
        self,
        event: dict[str, Any],
        origins: Sequence[ImageOrigin],
        legacy_visual: dict[str, Any] | None = None,
        tracked_origins: Sequence[ImageOrigin] = (),
    ) -> None:
        """Remove only images used in the acknowledged reply."""
        key = _pending_visual_key(event)
        if not key or not (origins or legacy_visual):
            return
        pending = self._pending_group_visual_events
        bucket = pending.get(key)
        if not bucket:
            return
        if bucket.maxlen == 1:
            if not legacy_visual or bucket[-1][1] is not legacy_visual:
                return
            used = {
                origin.key for origin in tracked_origins
                if origin.message_id and origin.segment_index >= 0
                and origin.evidence_level != "none"
            }
            pending_keys = visual_origin_keys(legacy_visual)
            if not pending_keys & used:
                # The single slot holds an image that was not actually read
                # this turn (for example B was dropped because three recent
                # images filled the analysis limit). Keep it for the next turn.
                return
            remaining_keys = pending_keys - used
            if not remaining_keys:
                pending.pop(key)
                return
            fallback_message_id = str(legacy_visual.get("message_id") or "")
            remaining_segments = []
            for index, segment in enumerate(
                _message_to_segments(legacy_visual.get("message"))
            ):
                if is_visual_segment(segment) and visual_origin_key_from_segment(
                    segment, index=index, fallback_message_id=fallback_message_id
                ) in used:
                    continue
                remaining_segments.append(segment)
            stored_at = bucket[-1][0]
            bucket.clear()
            bucket.append((stored_at, {**legacy_visual, "message": remaining_segments}))
            return
        sender_id = str(event.get("user_id") or "")
        used = {
            origin.key for origin in origins
            if origin.sender_id == sender_id and origin.message_id and origin.evidence_level != "none"
        }
        if not used:
            return
        remaining = [
            item for item in bucket
            if image_origin_from_segment(item[1], index=-1).key not in used
        ]
        if remaining:
            bucket.clear()
            bucket.extend(remaining)
        else:
            pending.pop(key)

    def _remember_pending_group_visual(self, event: dict[str, Any]) -> None:
        key = _pending_visual_key(event)
        if not key or not _event_has_visual_material(event):
            return
        user_id = str(event.get("user_id") or "")
        if user_id == str(getattr(self.config, "bot_qq", "")):
            return
        now = time.time()
        pending = self._pending_group_visual_events
        if not getattr(self.config, "image_attribution_enabled", True):
            pending[key] = deque([(now, event)], maxlen=1)
        else:
            bucket = pending.get(key)
            if bucket is None or bucket.maxlen != 8:
                bucket = pending[key] = deque(maxlen=8)
            cutoff = now - _server.PENDING_GROUP_VISUAL_TTL_SECONDS
            while bucket and bucket[0][0] < cutoff:
                bucket.popleft()
            stored = {
                (data.get(MESSAGE_ID_META_KEY), data.get(SEGMENT_INDEX_META_KEY))
                for _, previous in bucket if (data := segment_data(previous))
            }
            marked = stamp_visual_segments(event, origin="pending")
            for segment in marked["message"]:
                if is_visual_segment(segment):
                    data = segment_data(segment)
                    identity = (data.get(MESSAGE_ID_META_KEY), data.get(SEGMENT_INDEX_META_KEY))
                    if identity[0] and identity in stored:
                        continue
                    bucket.append((now, segment))
                    stored.add(identity)
        if len(self._pending_group_visual_events) > 256:
            oldest_key = min(
                self._pending_group_visual_events,
                key=lambda item: self._pending_group_visual_events[item][-1][0],
            )
            self._pending_group_visual_events.pop(oldest_key, None)
        # 同时记入群维度的近期图片队列，供被 @ 回复时顺带理解。
        self._remember_recent_group_visual(event, now)

    def _remember_recent_group_visual(
        self, event: dict[str, Any], now: float
    ) -> None:
        if not getattr(self.config, "group_recent_visual_enabled", True):
            return
        group_id = str(event.get("group_id") or "")
        message = event.get("message")
        if event.get("message_type") != "group" or not group_id or not isinstance(message, list):
            return
        if not getattr(self.config, "image_attribution_enabled", True):
            self._remember_legacy_group_visual(event, now)
            return
        sender_id = str(event.get("user_id") or "")
        if not sender_id or sender_id == str(getattr(self.config, "bot_qq", "")):
            return

        ttl = max(30, int(getattr(self.config, "group_recent_visual_ttl_seconds", 300)))
        max_count = max(1, int(getattr(self.config, "group_recent_visual_max", 4)))
        group_bucket = self._recent_group_visuals.get(group_id)
        if not isinstance(group_bucket, dict):
            group_bucket = {}
            self._recent_group_visuals[group_id] = group_bucket
        sender_bucket = group_bucket.get(sender_id)
        if sender_bucket is None or sender_bucket.maxlen != max_count:
            sender_bucket = deque(sender_bucket or (), maxlen=max_count)
            group_bucket[sender_id] = sender_bucket

        marked = stamp_visual_segments(event, origin="same_sender_recent")
        while sender_bucket and now - sender_bucket[0][0] > ttl:
            sender_bucket.popleft()
        sender_bucket.extend(
            (now, segment) for segment in marked["message"] if is_visual_segment(segment)
        )
        buckets = [
            (items[-1][0], group, sender)
            for group, members in self._recent_group_visuals.items()
            if isinstance(members, dict)
            for sender, items in members.items() if items
        ]
        if len(buckets) > 256:
            _, oldest_group, oldest_sender = min(buckets)
            oldest_members = self._recent_group_visuals[oldest_group]
            del oldest_members[oldest_sender]
            if not oldest_members:
                del self._recent_group_visuals[oldest_group]

    def _event_with_recent_group_visuals(self, event: dict[str, Any]) -> dict[str, Any]:
        """Bring the same speaker's earlier images into an explicit visual follow-up."""
        if not getattr(self.config, "group_recent_visual_enabled", True) or event.get("message_type") != "group":
            return event
        if not getattr(self.config, "image_attribution_enabled", True):
            return self._event_with_legacy_group_visuals(event)
        if _event_has_visual_material(event) or extract_reply_message_id(event.get("message")) or event.get("reply"):
            return event
        if not _is_visual_followup(extract_plain_text(event.get("message"))):
            return event

        group_id = str(event.get("group_id") or "")
        sender_id = str(event.get("user_id") or "")
        group_bucket = self._recent_group_visuals.get(group_id)
        if not isinstance(group_bucket, dict) or not sender_id:
            return event
        sender_bucket = group_bucket.get(sender_id)
        if not sender_bucket:
            return event
        now = time.time()
        ttl = max(30, int(getattr(self.config, "group_recent_visual_ttl_seconds", 300)))
        while sender_bucket and now - sender_bucket[0][0] > ttl:
            sender_bucket.popleft()
        if not sender_bucket:
            del group_bucket[sender_id]
            if not group_bucket:
                del self._recent_group_visuals[group_id]
            return event
        return {
            **event,
            "message": _message_to_segments(event.get("message")) + [copy.deepcopy(segment) for _, segment in sender_bucket],
        }

    def _remember_legacy_group_visual(self, event: dict[str, Any], now: float) -> None:
        group_id = str(event.get("group_id") or "")
        message = event.get("message")
        if not group_id or not isinstance(message, list):
            return
        ttl = max(30, int(getattr(self.config, "group_recent_visual_ttl_seconds", 300)))
        max_count = max(1, int(getattr(self.config, "group_recent_visual_max", 3)))
        bucket = self._recent_group_visuals.setdefault(group_id, [])
        if not isinstance(bucket, list):
            bucket = []
        # 记录图片真实发送者：昵称拿不到时退回 QQ 号，保证归属始终有值。
        sender_id = str(event.get("user_id") or "")
        sender_name = str(_nickname(event) or sender_id or "群友")
        # 收集本条消息里的图片/动画表情段（深拷贝，避免后续 event 被修改影响存档）。
        for segment in message:
            if not isinstance(segment, dict):
                continue
            if str(segment.get("type") or "").lower() in {
                "image", "mface", "marketface"
            }:
                bucket.append(
                    (now, copy.deepcopy(segment), sender_id, sender_name)
                )
        # 先按 TTL 淘汰过期项，再限制张数，始终保留时间最新的若干张。
        fresh = [item for item in bucket if now - item[0] <= ttl]
        if len(fresh) > max_count:
            fresh = fresh[-max_count:]
        self._recent_group_visuals[str(group_id)] = fresh

    def _event_with_legacy_group_visuals(
        self, event: dict[str, Any]
    ) -> dict[str, Any]:
        """被 @ 回复时，把群里近期图片段合并到本次 event，供本次分析顺带读懂。"""
        if not getattr(self.config, "group_recent_visual_enabled", True):
            return event
        if event.get("message_type") != "group":
            return event
        group_id = str(event.get("group_id") or "")
        now = time.time()
        ttl = max(30, int(getattr(self.config, "group_recent_visual_ttl_seconds", 300)))
        max_count = max(1, int(getattr(self.config, "group_recent_visual_max", 3)))
        bucket = self._recent_group_visuals.get(group_id, [])
        # 兼容旧的 2 元组存档：缺失发送者时按“未知群友”处理，不猜测成当前人。
        recent_entries = [
            item for item in bucket if now - item[0] <= ttl
        ][-max_count:]
        if not recent_entries:
            return event
        current_id = str(event.get("user_id") or "")
        current_segments = (
            event.get("message")
            if isinstance(event.get("message"), list)
            else []
        )
        # 去重：当前消息里已经带的图片不重复合并。
        existing_keys = {
            str((seg.get("data") or {}).get("file") or (seg.get("data") or {}).get("url"))
            for seg in current_segments
            if isinstance(seg, dict)
        }
        extra: list[dict[str, Any]] = []
        for entry in recent_entries:
            # 兼容旧的 2 元组存档：缺失发送者时留空，按“非本人”处理而不猜测成当前人。
            stored_at, segment = entry[0], entry[1]
            sender_id = entry[2] if len(entry) > 2 else ""
            sender_name = entry[3] if len(entry) > 3 else ""
            seg_key = str(
                (segment.get("data") or {}).get("file")
                or (segment.get("data") or {}).get("url")
            )
            if seg_key in existing_keys:
                continue
            copied = copy.deepcopy(segment)
            # 别人发的图：在内部字段标注真实发送者，下游把它转成明确的归属提示，
            # 模型就不会把这张图当成当前触发者发的。本人发的图无需标注。
            if sender_id and sender_id != current_id:
                copied.setdefault("data", {})[SENDER_NAME_META_KEY] = (
                    sender_name or sender_id
                )
                copied["data"][ORIGIN_META_KEY] = "legacy_other"
            extra.append(copied)
        if not extra:
            return event
        merged = dict(event)
        merged["message"] = extra + [dict(seg) for seg in current_segments]
        return merged

    def _event_with_pending_group_visual(
        self,
        event: dict[str, Any],
        *,
        focus_event: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        analysis_event = focus_event or event
        key = _pending_visual_key(event)
        if not key:
            return analysis_event
        pending = self._pending_group_visual_events.get(key)
        if not pending or _event_has_visual_material(event):
            return analysis_event
        cutoff = time.time() - _server.PENDING_GROUP_VISUAL_TTL_SECONDS
        while pending and pending[0][0] < cutoff:
            pending.popleft()
        if not pending:
            self._pending_group_visual_events.pop(key, None)
            return analysis_event
        if not getattr(self.config, "image_attribution_enabled", True):
            if pending.maxlen == 1 and focus_event is None:
                _, previous = pending[-1]
                return _merge_pending_visual_event(previous, event, image_attribution=False)
            return analysis_event
        if pending.maxlen != 8:
            return analysis_event
        visual_segments = []
        for order, (_, segment) in enumerate(pending):
            data = {**segment_data(segment), MESSAGE_ORDER_META_KEY: order}
            visual_segments.append({**segment, "data": data})
        return {
            **analysis_event,
            "message": visual_segments + [
                segment for segment in _message_to_segments(analysis_event.get("message"))
                if not is_visual_segment(segment)
            ],
        }

    async def _send_streamed_speech_reply(
        self,
        websocket: Any,
        event: dict[str, Any],
        conversation_id: str,
        request: Any,
        *,
        delivery_deadline: float | None = None,
    ) -> str:
        segments = split_spoken_text(
            request.text,
            maximum_units=int(
                getattr(self.config, "voice_segment_max_chars", 34) or 34
            ),
        )
        if not segments:
            return ""

        delivered_segments: list[str] = []
        # Leave time to send the unsent text if synthesis or record delivery stalls.
        voice_deadline = (
            delivery_deadline - _SEND_RESERVE_SECONDS if delivery_deadline is not None else None
        )
        for index, text in enumerate(segments):
            segment_started_at = time.monotonic()
            segment_request = replace(request, text=text)
            try:
                synthesis = await self._synthesize_voice_segment(
                    conversation_id,
                    segment_request,
                    enforce_cooldown=index == 0,
                    delivery_deadline=voice_deadline,
                )
                self._log_voice_event(
                    event,
                    "synthesized",
                    request=segment_request,
                    result=synthesis,
                    elapsed_ms=(time.monotonic() - segment_started_at) * 1000,
                )
                delivered = await self.send_reply(
                    websocket,
                    event,
                    [OutgoingMessage("record", str(synthesis.audio_path))],
                    fallback_text=text,
                    model_type="voice",
                    model_name=self._delivery_model_name("voice"),
                    first_delay=index == 0,
                    delivery_deadline=voice_deadline,
                )
            except Exception as exc:
                LOGGER.error(
                    "语音分段合成失败：conversation=%s segment=%s error=%s",
                    conversation_id,
                    index + 1,
                    exc,
                )
                self._log_voice_event(
                    event,
                    "synthesis_failed",
                    request=segment_request,
                    error=exc,
                    elapsed_ms=(time.monotonic() - segment_started_at) * 1000,
                )
                break
            if not delivered:
                break
            delivered_segments.append(text)
            if index < len(segments) - 1:
                await _pause_before_delivery(_send_delay(self.config), voice_deadline)
        else:
            return str(request.text or "").strip()

        # The already acknowledged speech stays in the history even if the
        # text fallback also fails. Only send the part that was not heard.
        remaining_text = _voice_remaining_text(request.text, segments, delivered_segments, index)
        text_delivered = await self.send_reply(
            websocket,
            event,
            [OutgoingMessage("text", remaining_text)],
            model_type="voice",
            model_name=self._delivery_model_name("voice"),
            first_delay=delivery_deadline is None,
            delivery_deadline=delivery_deadline,
        )
        confirmed_speech = "".join(delivered_segments)
        if text_delivered:
            return confirmed_speech + text_delivered
        return _PartialDelivery(confirmed_speech)

    async def _synthesize_voice_segment(
        self,
        conversation_id: str,
        request: VoiceRequest,
        *,
        enforce_cooldown: bool,
        delivery_deadline: float | None = None,
    ) -> Any:
        """One guarded seam for all conversational TTS segments."""

        async def synthesize() -> Any:
            if enforce_cooldown:
                return await self.voice.synthesize(conversation_id, request)
            return await self.voice.synthesize(
                conversation_id,
                request,
                enforce_cooldown=False,
            )

        if delivery_deadline is None:
            return await synthesize()
        remaining = delivery_deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            raise TimeoutError("语音合成已超过本轮截止时间")
        async with asyncio.timeout_at(delivery_deadline):
            return await synthesize()

    def _delivery_model_name(self, model_type: str) -> str:
        if model_type == "vision":
            return str(
                getattr(self.config, "toolbox_vision_model", "")
                or getattr(self.config, "toolbox_vision_fallback_model", "")
                or ""
            )[:160]
        if model_type == "voice":
            return str(
                getattr(self.config, "voice_zh_profile", "")
                or getattr(self.config, "voice_profile", "")
                or ""
            )[:160]
        return str(getattr(self.config, "openai_model", "") or "")[:160]

    async def send_reply(
        self,
        websocket: Any,
        event: dict[str, Any],
        messages: str | list[OutgoingMessage],
        fallback_text: str | None = None,
        model_type: str = "",
        model_name: str = "",
        first_delay: bool = True,
        group_quote: bool = True,
        collect_ids: list[str] | None = None,
        delivery_deadline: float | None = None,
    ) -> str:
        """发送一组消息并返回已送达的文本。

        ``collect_ids`` 非空时，把**图片气泡**的 message_id 追加进去，
        供“用户引用的是不是这张图”做精确比对。
        """
        outgoing = [OutgoingMessage("text", messages)] if isinstance(messages, str) else messages
        normalized_model_type = str(model_type or "").strip().lower()
        if normalized_model_type not in {"chat", "vision", "voice"}:
            normalized_model_type = "voice" if any(item.kind == "record" for item in outgoing) else "chat"
        delivered_parts: list[str] = []

        def record_deadline(message: OutgoingMessage) -> None:
            self._record_delivery_event(
                event, message=message, model_type=normalized_model_type, model_name=model_name,
                status="failed", error="delivery_deadline",
            )
            LOGGER.warning(
                "OneBot 发送超过本轮截止时间：message_type=%s user=%s group=%s kind=%s",
                event.get("message_type"), event.get("user_id"), event.get("group_id"), message.kind,
            )

        if outgoing and first_delay:
            # 真人不会在消息到达的同一瞬间发出回复：先停顿"看到消息 + 起手打字"。
            # 语音分段逐段调用本方法，由调用方用 first_delay=False 关掉重复停顿。
            await _pause_before_delivery(
                _server._first_reply_delay(
                    self.config, _outgoing_delay_text(outgoing, fallback_text)
                ),
                delivery_deadline,
                len(outgoing),
            )
        # 指令返图合并：开关开启且这一组里含图片时，把文字和图片拼成一条消息
        # 整体发送。普通对话（无图片或只有一条）不进入此分支，保持逐条流式。
        if (
            getattr(self.config, "hd2_merge_messages", False)
            and len(outgoing) > 1
            and any(item.kind == "image" for item in outgoing)
        ):
            try:
                return await self._send_merged_reply(
                    websocket,
                    event,
                    outgoing,
                    group_quote=group_quote,
                    collect_ids=collect_ids,
                    delivery_deadline=delivery_deadline,
                )
            except _DeliveryDeadlineExceeded:
                for message in outgoing:
                    record_deadline(message)
                return ""
        for index, message in enumerate(outgoing):
            try:
                # 引用+@只加在第一个气泡，后续气泡不带前缀，避免重复刷屏。
                send_kwargs: dict[str, Any] = {}
                if not (group_quote and index == 0):
                    send_kwargs["group_quote"] = False
                if delivery_deadline is not None:
                    send_kwargs["delivery_deadline"] = delivery_deadline
                message_id = await self._send_one_reply(
                    websocket, event, message, **send_kwargs
                )
                if (
                    collect_ids is not None
                    and message.kind == "image"
                    and message_id
                ):
                    collect_ids.append(message_id)
                self._record_delivery_event(event, message=message, model_type=normalized_model_type, model_name=model_name, status="success")
            except _DeliveryDeadlineExceeded:
                record_deadline(message)
                return _PartialDelivery("\n".join(delivered_parts).strip())
            except Exception as exc:
                self._record_delivery_event(event, message=message, model_type=normalized_model_type, model_name=model_name, status="failed", error=str(exc))
                LOGGER.error(
                    "OneBot 发送失败：message_type=%s user=%s group=%s kind=%s error=%s",
                    event.get("message_type"),
                    event.get("user_id"),
                    event.get("group_id"),
                    message.kind,
                    exc,
                )
                if message.kind == "record" and fallback_text:
                    # 语音是可选的传输形式。record 上传失败时，直接在同一
                    # 个发送边界改发文本，避免上层把一次语音失败误判成整条
                    # 回复失败。这里不递归调用 send_reply，防止二次异常扩大。
                    text_fallback = OutgoingMessage("text", str(fallback_text).strip())
                    try:
                        fallback_kwargs: dict[str, Any] = {}
                        if not group_quote:
                            fallback_kwargs["group_quote"] = False
                        if delivery_deadline is not None:
                            fallback_kwargs["delivery_deadline"] = delivery_deadline
                        await self._send_one_reply(
                            websocket, event, text_fallback, **fallback_kwargs
                        )
                        self._record_delivery_event(event, message=text_fallback, model_type=normalized_model_type, model_name=model_name, status="success")
                    except _DeliveryDeadlineExceeded:
                        record_deadline(text_fallback)
                        return _PartialDelivery("\n".join(delivered_parts).strip())
                    except Exception as fallback_exc:
                        self._record_delivery_event(event, message=text_fallback, model_type=normalized_model_type, model_name=model_name, status="failed", error=str(fallback_exc))
                        LOGGER.error(
                            "语音失败后的文本兜底也发送失败：user=%s group=%s error=%s",
                            event.get("user_id"),
                            event.get("group_id"),
                            fallback_exc,
                        )
                        await self._mark_napcat_manual_login_required()
                        return _PartialDelivery("\n".join(delivered_parts).strip())
                    delivered_parts.append(text_fallback.content)
                    confirmed = "\n".join(delivered_parts).strip()
                    return _PartialDelivery(confirmed) if index < len(outgoing) - 1 else confirmed
                await self._mark_napcat_manual_login_required()
                return _PartialDelivery("\n".join(delivered_parts).strip())

            if message.kind == "text":
                delivered_parts.append(message.content)
            elif message.kind == "record" and fallback_text:
                delivered_parts.append(fallback_text)

            if index < len(outgoing) - 1:
                # 文字后接表情/图片/QQ表情时，不按"把文字打完"的时长等待；
                # 否则长回复会把表情压后到 TYPING_MAX_DELAY_SECONDS 秒。
                await _pause_before_delivery(
                    _message_gap_delay(
                        self.config,
                        outgoing[index + 1].kind,
                        _outgoing_delay_text([message], fallback_text),
                    ),
                    delivery_deadline,
                    len(outgoing) - index - 1,
                )
        return "\n".join(part for part in delivered_parts if part).strip()

    def _record_delivery_event(
        self,
        event: dict[str, Any],
        *,
        message: OutgoingMessage,
        model_type: str,
        model_name: str = "",
        status: str,
        error: str = "",
    ) -> None:
        if self.insights is None:
            return
        recorder = getattr(self.insights, "record_delivery", None)
        if not callable(recorder):
            return
        message_id = str(event.get("message_id") or uuid.uuid4().hex)
        recorder(
            event_id=f"{message_id}:{uuid.uuid4().hex[:8]}",
            conversation_id=_conversation_id(event),
            group_id=str(event.get("group_id") or ""),
            message_type=str(event.get("message_type") or ""),
            message_kind=str(message.kind or "text"),
            model_type=model_type,
            model_name=model_name,
            status=status,
            error=str(error or "")[:500],
        )

    def _smart_group_reply_allowed(
        self,
        event: dict[str, Any],
        conversation_id: str,
        plain_text: str,
    ) -> bool:
        if event.get("message_type") != "group":
            return True
        if self.config.reply_mode != "smart":
            return True
        if is_bot_mentioned(event, self.config.bot_qq, plain_text):
            return True

        now = datetime.now().timestamp()
        last_at = float(self._last_smart_group_reply_at.get(conversation_id, 0.0))
        return now - last_at >= _server.SMART_GROUP_REPLY_COOLDOWN_SECONDS

    def _mark_smart_group_reply(
        self,
        event: dict[str, Any],
        conversation_id: str,
        plain_text: str,
    ) -> None:
        if event.get("message_type") != "group":
            return
        if self.config.reply_mode != "smart":
            return
        if is_bot_mentioned(event, self.config.bot_qq, plain_text):
            return
        self._last_smart_group_reply_at[conversation_id] = datetime.now().timestamp()

    def _duplicate_group_content(
        self,
        event: dict[str, Any],
        conversation_id: str,
        plain_text: str,
    ) -> bool:
        """群里窗口内是否已对意思相同的内容回复过；命中则本次不再回复。"""
        if event.get("message_type") != "group":
            return False
        key = normalize_dedup_key(plain_text)
        if not key:
            return False
        now = datetime.now().timestamp()
        for ts, old_key in self._recent_group_reply_keys.get(conversation_id, []):
            if now - ts <= GROUP_DEDUP_WINDOW_SECONDS and old_key == key:
                return True
        return False

    def _remember_group_reply_key(
        self,
        event: dict[str, Any],
        conversation_id: str,
        plain_text: str,
    ) -> None:
        """回复成功后记录本次内容的归一化 key，并清理过期记录。"""
        if event.get("message_type") != "group":
            return
        key = normalize_dedup_key(plain_text)
        if not key:
            return
        now = datetime.now().timestamp()
        items = [
            (ts, old_key)
            for ts, old_key in self._recent_group_reply_keys.get(conversation_id, [])
            if now - ts <= GROUP_DEDUP_WINDOW_SECONDS
        ]
        items.append((now, key))
        self._recent_group_reply_keys[conversation_id] = items

    def _group_reply_prefix_segments(
        self, event: dict[str, Any]
    ) -> list[dict[str, Any]]:
        """构造群聊回复开头的引用(reply) + @对方(at) 段。"""
        prefix: list[dict[str, Any]] = []
        message_id = str(event.get("message_id") or "").strip()
        user_id = str(event.get("user_id") or "").strip()
        if message_id:
            prefix.append({"type": "reply", "data": {"id": message_id}})
        if user_id:
            prefix.append({"type": "at", "data": {"qq": user_id}})
            # @ 昵称后补一个空格，避免昵称和正文挤在一起。
            prefix.append({"type": "text", "data": {"text": " "}})
        return prefix

    async def _send_group_poke(
        self,
        websocket: Any,
        group_id: Any,
        target_id: Any,
    ) -> bool:
        """在群里主动戳一戳指定成员。失败只记录不抛出，避免拖垮主回复。"""
        if not getattr(self.config, "group_poke_enabled", True):
            return False
        if websocket is None or group_id in (None, "") or target_id in (None, ""):
            return False
        try:
            result = await self.call_action_and_wait(
                websocket,
                "group_poke",
                {"group_id": int(group_id), "user_id": int(target_id)},
                8.0,
            )
            return result is not None
        except Exception as exc:  # pragma: no cover - 网络/协议异常兜底
            LOGGER.warning("主动戳一戳失败 group=%s target=%s: %s", group_id, target_id, exc)
            return False

    def _with_group_reply_prefix(
        self,
        event: dict[str, Any],
        onebot_message: Any,
        *,
        group_quote: bool = True,
    ) -> Any:
        """群聊回复在消息开头加引用+@；私聊、开关关闭或本次禁用时原样返回。"""
        if (
            not group_quote
            or event.get("message_type") != "group"
            or not getattr(self.config, "group_reply_quote_enabled", True)
        ):
            return onebot_message
        # 统一成段数组，再把前缀拼到最前面。
        if isinstance(onebot_message, str):
            segments = (
                [{"type": "text", "data": {"text": onebot_message}}]
                if onebot_message
                else []
            )
        else:
            segments = onebot_message
        return self._group_reply_prefix_segments(event) + segments

    async def _send_action(
        self,
        websocket: Any,
        action: str,
        params: dict[str, Any],
        delivery_deadline: float | None,
        timeout_seconds: float = 12.0,
    ) -> dict[str, Any] | None:
        """在整轮发送截止时间前完成一次 OneBot 发送动作。

        OneBot 的 ``call_action_and_wait`` 内部会把超时下限压到 1 秒，单靠
        ``timeout_seconds`` 无法表达“只剩 200 毫秒”的硬截止；这里在外层再套
        一层 ``asyncio.timeout_at``，保证发送 RPC 不会突破本轮 deadline。
        """
        if delivery_deadline is None:
            return await self.call_action_and_wait(
                websocket, action, params, timeout_seconds
            )
        remaining = delivery_deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            raise _DeliveryDeadlineExceeded("回复发送已超过本轮截止时间")
        scope = asyncio.timeout_at(delivery_deadline)
        try:
            async with scope:
                return await self.call_action_and_wait(
                    websocket,
                    action,
                    params,
                    min(float(timeout_seconds), remaining),
                )
        except TimeoutError as exc:
            if scope.expired():
                raise _DeliveryDeadlineExceeded("未在本轮截止前收到 OneBot 确认") from exc
            raise

    async def _send_one_reply(
        self,
        websocket: Any,
        event: dict[str, Any],
        message: OutgoingMessage,
        *,
        group_quote: bool = True,
        delivery_deadline: float | None = None,
    ) -> str:
        """发出一条消息，成功时返回 OneBot 的 message_id（取不到返回空串）。"""
        message_type = event.get("message_type")
        onebot_message = outgoing_to_onebot_message(message)
        if message.kind == "record":
            if message_type == "private":
                result = await self._send_action(
                    websocket,
                    "send_private_msg",
                    {"user_id": event["user_id"], "message": onebot_message},
                    delivery_deadline,
                )
                try:
                    self._require_message_delivery(result)
                except RuntimeError as exc:
                    self._log_voice_event(event, "delivery_failed", error=str(exc))
                    raise
                self._log_voice_event(event, "delivered", message=message, result=result)
                return _message_id_from_result(result)
            if message_type == "group":
                group_message = self._with_group_reply_prefix(
                    event, onebot_message, group_quote=group_quote
                )
                result = await self._send_action(
                    websocket,
                    "send_group_msg",
                    {"group_id": event["group_id"], "message": group_message},
                    delivery_deadline,
                )
                try:
                    self._require_message_delivery(result)
                except RuntimeError as exc:
                    self._log_voice_event(event, "delivery_failed", error=str(exc))
                    raise
                self._log_voice_event(event, "delivered", message=message, result=result)
                return _message_id_from_result(result)
        if message_type == "private":
            result = await self._send_action(
                websocket,
                "send_private_msg",
                {"user_id": event["user_id"], "message": onebot_message},
                delivery_deadline,
            )
            self._require_message_delivery(result)
            return _message_id_from_result(result)

        if message_type == "group":
            group_message = self._with_group_reply_prefix(
                event, onebot_message, group_quote=group_quote
            )
            result = await self._send_action(
                websocket,
                "send_group_msg",
                {"group_id": event["group_id"], "message": group_message},
                delivery_deadline,
            )
            self._require_message_delivery(result)
            return _message_id_from_result(result)
        return ""

    async def _send_merged_reply(
        self,
        websocket: Any,
        event: dict[str, Any],
        outgoing: list[OutgoingMessage],
        *,
        group_quote: bool = True,
        collect_ids: list[str] | None = None,
        delivery_deadline: float | None = None,
    ) -> str:
        """把多条 OutgoingMessage 的消息段 flatten 成一条 QQ 消息整体发送。"""
        segments: list[dict[str, Any]] = []
        for message in outgoing:
            segments.extend(outgoing_to_segments(message))
        if not segments:
            return ""
        if event.get("message_type") == "group":
            merged_segments = self._with_group_reply_prefix(
                event, segments, group_quote=group_quote
            )
            result = await self._send_action(
                websocket,
                "send_group_msg",
                {"group_id": event["group_id"], "message": merged_segments},
                delivery_deadline,
            )
        else:
            result = await self._send_action(
                websocket,
                "send_private_msg",
                {"user_id": event["user_id"], "message": segments},
                delivery_deadline,
            )
        self._require_message_delivery(result)
        if collect_ids is not None and any(item.kind == "image" for item in outgoing):
            message_id = _message_id_from_result(result)
            if message_id:
                collect_ids.append(message_id)
        # 返回值与逐条路径保持一致：拼接已送达的文本，供上层记录/归档。
        return "\n".join(
            item.content for item in outgoing if item.kind == "text" and item.content
        ).strip()

    def _require_message_delivery(self, result: dict[str, Any] | None) -> None:
        try:
            _require_onebot_action_success(result)
        except RuntimeError:
            detail = _onebot_action_error_detail(result, default="QQ 消息发送失败")
            _server.publish_onebot_probe_result(False, detail=detail, self_id=self.config.bot_qq)
            self._onebot_probe_failures += 1
            raise
        self._onebot_probe_failures = 0
        _server.publish_onebot_probe_result(
            True,
            detail="QQ 消息发送成功",
            self_id=self.config.bot_qq,
        )

    async def call_action(
        self, websocket: Any, action: str, params: dict[str, Any]
    ) -> None:
        payload = {
            "action": action,
            "params": params,
            "echo": f"atri-{uuid.uuid4().hex}",
        }
        LOGGER.debug("调用 OneBot action=%s", action)
        await websocket.send(json.dumps(payload, ensure_ascii=False))

    async def fetch_group_list(self) -> list[dict[str, Any]]:
        """从当前 NapCat 连接读取群列表，供 WebUI 显示群名；失败时返回空列表。"""
        for websocket in tuple(self._active_websockets):
            try:
                result = await self.call_action_and_wait(websocket, "get_group_list", {}, 4.0)
            except Exception as exc:
                LOGGER.debug("读取 QQ 群列表失败：%s", exc)
                continue
            data = result.get("data") if isinstance(result, dict) else None
            if not isinstance(data, list):
                continue
            groups: list[dict[str, Any]] = []
            for item in data:
                if not isinstance(item, dict) or not item.get("group_id"):
                    continue
                groups.append(
                    {
                        "group_id": str(item.get("group_id")),
                        "group_name": str(item.get("group_name") or "").strip()[:200],
                    }
                )
            return groups
        return []

    async def fetch_group_history(
        self,
        group_id: str,
        start: datetime,
        end: datetime,
        limit: int,
        progress: Callable[[int, int], Awaitable[None]] | None = None,
    ) -> list[dict[str, Any]]:
        """按需从当前登录 QQ 客户端读取一个时间范围内的群历史。

        这是 NapCat 暴露给已登录 QQ 内核的 ``get_group_msg_history``，不是
        ATRI 的实时事件归档。分页直到覆盖 ``start``，因此 ATRI 昨天未运行
        不会让今天的手动日报少统计那段时间的客户端历史。
        """

        normalized_group_id = str(group_id or "").strip()
        if not normalized_group_id:
            raise ValueError("群号不能为空")
        if start.tzinfo is None or end.tzinfo is None or start >= end:
            raise ValueError("历史记录读取时间范围无效")

        maximum = max(100, min(20000, int(limit)))
        # ``get_group_msg_history`` 在部分 QQ NT 内核上一次转换大量消息会阻塞
        # 回执，继而使反向 WS 心跳超时。使用 NapCat 的默认页大小，换取稳定的
        # 小批次读取；仅在用户手动生成报告时运行，不影响日常消息链路。
        # 20 条一页会让高活跃群在 24 小时窗口内产生数百次 WS 往返；50 条仍
        # 明显低于曾引发 QQ 内核阻塞的 100 条大页，同时可大幅缩短手动日报等待。
        page_size = min(50, maximum)
        cursor = ""
        seen_cursors: set[str] = set()
        seen_messages: set[str] = set()
        matched: list[dict[str, Any]] = []
        reached_start = False

        # 首次调用取最新一页；之后以本页最早的消息为游标，并显式要求向更早
        # 的方向翻页。此前 ``reverse_order=False`` 会反复落到较新的记录，最终
        # 在去重时静默结束，造成“24 小时”只采到一页的假象。
        for page_index in range((maximum + page_size - 1) // page_size + 2):
            params: dict[str, Any] = {
                "group_id": normalized_group_id,
                "count": page_size,
                "reverse_order": bool(cursor),
                # 日报只需文本和媒体类型，不需要为每张历史图片额外解析 URL，
                # 也无需展开合并转发；这两项是大群历史读取的主要耗时来源。
                "disable_get_url": True,
                "parse_mult_msg": False,
            }
            if cursor:
                params["message_seq"] = cursor
            result: dict[str, Any] | None = None
            last_error: Exception | None = None
            # NapCat 重连会替换 websocket；每次重试重新取活动连接，避免把已
            # 关闭的 socket 固定到整次历史导入中。
            for attempt in range(3):
                websocket = self._first_active_websocket()
                if websocket is None:
                    last_error = RuntimeError("NapCat 当前未连接")
                    await asyncio.sleep(0.8 * (attempt + 1))
                    continue
                try:
                    result = await self.call_action_and_wait(
                        websocket, "get_group_msg_history", params, 30.0
                    )
                    break
                except (asyncio.TimeoutError, ConnectionError, OSError) as exc:
                    last_error = exc
                    LOGGER.warning(
                        "读取群历史超时或连接重置，准备重试：group=%s page=%s attempt=%s error=%r",
                        normalized_group_id, len(matched), attempt + 1, exc,
                    )
                    await asyncio.sleep(0.8 * (attempt + 1))
            if result is None:
                raise RuntimeError(
                    "QQ 客户端未响应群历史读取请求；NapCat 已自动重试 3 次"
                    + (f"（{last_error!r}）" if last_error is not None else "")
                )
            if not isinstance(result, dict) or str(result.get("status") or "ok").lower() != "ok":
                detail = ""
                if isinstance(result, dict):
                    detail = str(result.get("wording") or result.get("message") or result.get("msg") or "")
                raise RuntimeError(f"QQ 客户端历史读取失败{f'：{detail}' if detail else ''}")
            data = result.get("data") if isinstance(result, dict) else None
            batch = data.get("messages") if isinstance(data, dict) else None
            if not isinstance(batch, list) or not batch:
                if reached_start:
                    break
                raise RuntimeError("QQ 客户端历史分页在到达周期起点前提前结束，未使用不完整消息生成报告")

            oldest: datetime | None = None
            # 游标必须对应时间上最早的一条消息，不能依赖短 ID 的数值大小。
            # QQ 短 ID 并不承诺按时间单调递增。
            oldest_cursor: tuple[datetime, str] | None = None
            new_in_page = 0
            for item in batch:
                if not isinstance(item, dict):
                    continue
                item_group_id = str(item.get("group_id") or normalized_group_id)
                if item_group_id != normalized_group_id:
                    continue
                message_key = str(item.get("message_id") or item.get("message_seq") or item.get("id") or "")
                if not message_key:
                    message_key = f"{item.get('user_id')}:{item.get('time')}:{item.get('raw_message')}"
                if message_key in seen_messages:
                    continue
                seen_messages.add(message_key)
                new_in_page += 1
                occurred_at = _history_event_time(item)
                if occurred_at is not None:
                    oldest = occurred_at if oldest is None or occurred_at < oldest else oldest
                    if occurred_at < start:
                        reached_start = True
                    if start <= occurred_at < end:
                        matched.append(item)
                # NapCat 的历史消息在不同版本中可能只带 ``message_id``。
                # 该值就是 get_group_msg_history 接受的 short id；若只认
                # message_seq 会在第一页提前停止，导致“过去 24h”被截断。
                sequence = str(item.get("message_seq") or "").strip()
                # 该字段常被 NapCat 填为字符串 "0"，语义仍是“未提供游标”，
                # 必须退回到可分页的 message_id，不能把 "0" 再发回去。
                if not sequence or sequence == "0":
                    sequence = str(item.get("message_id") or "").strip()
                if occurred_at is not None and sequence:
                    candidate = (occurred_at, sequence)
                    if oldest_cursor is None or candidate < oldest_cursor:
                        oldest_cursor = candidate

            if progress is not None and (page_index == 0 or (page_index + 1) % 5 == 0 or reached_start):
                await progress(page_index + 1, len(seen_messages))

            if reached_start:
                break
            if len(seen_messages) >= maximum:
                raise RuntimeError(
                    f"QQ 客户端历史在指定周期内超过 {maximum} 条；请提高 GROUP_SUMMARY_MAX_MESSAGES 后重试"
                )
            if oldest_cursor is None:
                raise RuntimeError("QQ 客户端历史缺少可用于分页的消息游标，未使用不完整消息生成报告")
            next_cursor = oldest_cursor[1]
            if not next_cursor or next_cursor in seen_cursors or new_in_page == 0:
                raise RuntimeError("QQ 客户端历史分页游标未向更早消息推进，未使用不完整消息生成报告")
            seen_cursors.add(next_cursor)
            cursor = next_cursor

        if not reached_start and len(matched) >= maximum:
            raise RuntimeError(
                f"QQ 客户端历史未读取到周期起点，已达到 {maximum} 条上限；请提高 GROUP_SUMMARY_MAX_MESSAGES 后重试"
            )
        return sorted(matched, key=lambda item: (_history_event_time(item) or end, str(item.get("message_seq") or "")))

    async def call_action_and_wait(
        self,
        websocket: Any,
        action: str,
        params: dict[str, Any],
        timeout_seconds: float = 8.0,
    ) -> dict[str, Any] | None:
        echo = f"atri-tool-{uuid.uuid4().hex}"
        loop = asyncio.get_running_loop()
        future: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending_actions[echo] = future
        payload = {
            "action": action,
            "params": params,
            "echo": echo,
        }
        try:
            LOGGER.debug("调用并等待 OneBot action=%s timeout=%.1fs", action, timeout_seconds)
            await websocket.send(json.dumps(payload, ensure_ascii=False))
            return await asyncio.wait_for(future, timeout=max(1.0, float(timeout_seconds)))
        finally:
            self._pending_actions.pop(echo, None)

    def _resolve_pending_action(self, event: dict[str, Any]) -> None:
        echo = str(event.get("echo") or "")
        future = self._pending_actions.pop(echo, None)
        if future is not None and not future.done():
            future.set_result(event)

    def _log_task_exception(self, task: asyncio.Task[Any]) -> None:
        with contextlib.suppress(asyncio.CancelledError):
            exc = task.exception()
            if exc is not None:
                LOGGER.error(
                    "消息任务异常：%s",
                    exc,
                    exc_info=(type(exc), exc, exc.__traceback__),
                )
