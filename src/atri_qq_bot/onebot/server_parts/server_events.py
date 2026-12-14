from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
import random
import time
import uuid
from dataclasses import replace
from ipaddress import ip_address
from typing import Any

from ...application import ConversationTurnRequest
from ...group_reply_focus import (  # type: ignore[import-not-found]
    _looks_like_end_conversation,
    _strip_placeholder_text,
    relative_time_label,
)
from ...insights import EvaluationSample, context_from_tool_context
from ...llm_tools.hd2_intent import (
    detect_hd2_command_hint,
    detect_hd2_entity_hint,
    hd2_prefetch_target,
)
from ...memory.image_history import build_image_refs
from ...message_plan import OutgoingMessage, build_outgoing_messages
from ...persona.reply_rules import _group_speaker_label
from ...runtime.media_observability import log_attribution, log_visual_budget, message_key
from ...runtime.reply_strategy import (  # type: ignore[import-not-found]
    ReplyDecision,
    evaluate_reply,
    forced_event_block_reason,
    load_reply_strategy,
    object_requires_mention,
    record_reply,
)
from ...toolbox_parts.analysis_result import ToolAnalysisResult, _image_numbers
from ...toolbox_parts.visual_origin import ImageOrigin, is_visual_segment
from ...voice import (
    VoicePromptContext,
    build_autonomous_voice_fallback,
    build_explicit_voice_fallback,
    find_record_segments,
    load_voice_behavior,
    sanitize_voice_request,
    stabilize_explicit_voice_request,
)
from .. import server as _server
from ..message_parser import (  # type: ignore[import-not-found]
    extract_plain_text,
    group_increase_text,
)
from ..reply_policy import (  # type: ignore[import-not-found]
    _as_int,
    _at_segment_targets,
    _has_reply_segment,
    _quoted_sender_is_bot,
    is_bot_mentioned,
    poke_command_target,
    should_reply,
)
from ..reply_budget import ReplyBudget, reply_phase
from ..visual_followup import CachedImage, referenced_message_id
from .helpers import (
    _compose_model_input,
    _conversation_id,
    _event_has_visual_material,
    _nickname,
    _pending_visual_key,
    _profile_id,
    _quoted_payload_matches,
    _quoted_response_data,
    _should_reuse_cached_visual,
)
from .server_connection import _note_hd2_turn_text, _record_hd2_msg_ids
from .server_glossary import (
    glossary_mode_for,
    glossary_prompt,
    glossary_text,
    reset_glossary_topics,
    verified_glossary_quote,
)
from .server_delivery import _PartialDelivery, cached_origin_name

LOGGER = logging.getLogger("atri.onebot")


def _is_local_onebot_peer(websocket: Any) -> bool:
    peer = getattr(websocket, "remote_address", None)
    if not isinstance(peer, tuple) or not peer or not isinstance(peer[0], str):
        return False
    try:
        address = ip_address(peer[0])
    except ValueError:
        return False
    return address.is_loopback or bool(
        getattr(address, "ipv4_mapped", None) and address.ipv4_mapped.is_loopback
    )


# 戳一戳动作（指令戳人或被戳回戳）已由系统完成、但配套文字生成超时时，用
# 这些确定性话术兜底：明确“戳已经成功”，不调用模型、不会再超时，也避免用户
# 误以为戳失败而重复发指令。
_POKE_DONE_FALLBACK_REPLIES = (
    "哼，戳都戳了，还想怎样？",
    "好啦，戳到了戳到了，别再戳了啊。",
    "戳一下而已，我可没那么大反应。",
)

# 上游网关 5xx/断连时不能说“我想太久”：模型根本没过脑子，是中转站挂了。
# 这种时候给一句诚实的降级话术，并用两条轮换，避免连续三条一模一样。
_UPSTREAM_OUTAGE_FALLBACK_REPLIES = (
    "唔……我这边接口抽了一下，没接住。等会儿再喊我一声？",
    "……先等一下，我这边线路抖了一下。过会儿再叫我。",
)
_UPSTREAM_OUTAGE_MARKERS = (
    "HTTPStatusError",
    "Server error",
    "ConnectError",
    "RemoteProtocolError",
    "Upstream",
)


def _is_upstream_outage_failure(reason: str) -> bool:
    text = str(reason or "")
    return any(marker in text for marker in _UPSTREAM_OUTAGE_MARKERS)


# 主动搭话的「认领」有效期：从通过模型门到真正发出这段时间，同一群不允许再开第二次
# 判定。正常发送成功/明确失败都会立刻结束认领；这里只兜住异常路径，防止永久占位。
_AMBIENT_CLAIM_TTL_SECONDS = 180.0
# 搭话被判通过、却因为去重/回复策略/生成或发送失败没发出去时，只让本群退避这么久，
# 而不是把整段 120 秒冷却记上——既不浪费机会，也不至于下一条消息立刻再烧一次判定。
_AMBIENT_RETRY_BACKOFF_SECONDS = 30.0

# 群里有人明确表示“不聊了”时，回一句再收尾：确定性、不调模型，既尊重对方
# 想停的意愿，又不至于完全静默。
_END_CONVERSATION_FALLBACK_REPLIES = (
    "哼，不聊就不聊，谁稀罕。",
    "好啊，那本机就不奉陪了。",
    "行吧，到此为止，我还乐得清静。",
)


class OneBotEventMixin:
    def reset_hd2_glossary_topics(self) -> None:
        reset_glossary_topics(self)

    async def _resolve_group_increase_name(
        self, websocket: Any, event: dict[str, Any]
    ) -> dict[str, Any]:
        """入群通知不带昵称，额外问一次 QQ 内核；失败就退回 QQ 号。

        纯增益步骤：拿不到昵称也必须照常欢迎，所以这里把所有异常都吞掉。
        群名片优先于昵称——群里显示的就是群名片。
        """
        info = dict(event.get("_atri_group_increase_member") or {})
        group_id = info.get("group_id") or event.get("group_id")
        user_id = info.get("user_id") or event.get("user_id")
        name = str(info.get("nickname") or "").strip()

        if not name and group_id is not None and user_id is not None:
            try:
                result = await self.call_action_and_wait(
                    websocket,
                    "get_group_member_info",
                    {
                        "group_id": int(group_id),
                        "user_id": int(user_id),
                        "no_cache": False,
                    },
                    5.0,
                )
                data = result.get("data") if isinstance(result, dict) else None
                if isinstance(data, dict):
                    name = str(data.get("card") or data.get("nickname") or "").strip()
            except Exception as exc:
                LOGGER.debug("读取新成员昵称失败，改用 QQ 号：%s", exc)

        # 无论名字来自通知还是刚查到的，都用**同一个格式函数**重写文本。
        # 不这样做的话，"通知自带昵称"这条路径会依赖归一化阶段生成的文本，
        # 形成一处看不见的耦合（测试抓到过）。
        text = group_increase_text(name, user_id)
        enriched = dict(event)
        enriched["message"] = [{"type": "text", "data": {"text": text}}]
        enriched["raw_message"] = text
        enriched["_atri_group_increase_member"] = {**info, "nickname": name}
        return enriched

    async def _handle_event(self, websocket: Any, event: dict[str, Any]) -> None:
        """执行一次完整的入站消息决策和回复流程。"""
        started_at = asyncio.get_running_loop().time()
        # 排队期间可能已切号。先复核身份，再进入确定性指令和普通回复。
        event_self_id = _as_int(event.get("self_id"))
        if event_self_id is not None and event_self_id != self.config.bot_qq:
            return
        # 补昵称要在抽取纯文本之前——否则回复链路拿到的还是"QQ 号"版本。
        if event.get("_atri_group_increase_event"):
            event = await self._resolve_group_increase_name(websocket, event)

        plain_text = extract_plain_text(event.get("message"))

        guides = getattr(self, "_hd2_public_guides", None)
        if guides is not None and guides.enabled and event.get("post_type") == "message":
            sender_id = _as_int(event.get("user_id"))
            is_verified_message = (
                event_self_id == self.config.bot_qq
                and _is_local_onebot_peer(websocket)
                and self._verified_onebot_accounts.get(websocket) == event_self_id
                and sender_id is not None
                and sender_id > 0
                and sender_id != event_self_id
                and event.get("message_type") in {"group", "private"}
                and not (event.get("_atri_poke_event") or event.get("_atri_group_increase_event"))
            )
            guide_reply = guides.command_reply(
                plain_text,
                account_id=event_self_id if is_verified_message else None,
                session_key=_conversation_id(event),
            )
            if guide_reply is not None:
                if guide_reply:
                    await self.send_reply(
                        websocket, event, [OutgoingMessage("text", guide_reply)],
                        first_delay=False, group_quote=False,
                    )
                return

        # Helldivers 指令守卫：命中以 / 开头的情报命令时，直接取情报并发送后
        # return，绕开回复策略与 LLM。因此群里无需 @ 机器人也能触发情报查询。
        helldivers = getattr(self, "helldivers", None)
        if helldivers is not None:
            # 传入会话标识，订阅/退订命令据此记录要推送到哪个群/私聊。
            hd2_session_key = _conversation_id(event)
            hd2_messages = await helldivers.handle(
                plain_text, hd2_session_key
            )
            if hd2_messages is not None:
                # 确定性查询命令：用 first_delay=False 跳过拟人打字停顿，响应更快；
                # group_quote=False 让情报返图不引用、不 @ 发令者。
                await self.send_reply(
                    websocket,
                    event,
                    hd2_messages,
                    first_delay=False,
                    group_quote=False,
                )
                return

        # 指令戳人：“亚托莉戳一下 @某人”，先执行戳人动作，再让正常流程配一句话。
        poke_target = poke_command_target(event, self.config.bot_qq)
        poke_command_hit = poke_target is not None
        poke_action_done = False
        if poke_command_hit:
            poke_action_done = await self._send_group_poke(
                websocket, event.get("group_id"), poke_target
            )

        poke_event = bool(event.get("_atri_poke_event"))
        # 入群通知归一化后也是普通群消息，但和戳一戳一样**强制回复**——
        # 否则群聊默认策略不会理一条没有 @ 的消息，欢迎就发不出去。
        join_event = bool(event.get("_atri_group_increase_event"))
        push_event = poke_event or join_event
        is_message = (
            event.get("post_type") == "message"
            and _as_int(event.get("user_id")) != self.config.bot_qq
            and _as_int(event.get("self_id")) in {None, self.config.bot_qq}
        )
        budget = None
        if (
            is_message
            and not (push_event or poke_command_hit)
            and getattr(self.config, "turn_budget_enabled", False)
        ):
            budget = ReplyBudget.create(
                started_at,
                self.config.turn_budget_seconds,
                self.config.toolbox_vision_stage_budget_seconds,
                self.config.turn_min_chat_seconds,
            )
        analysis_deadline = budget.analysis_deadline if budget is not None else None
        image_attribution = getattr(self.config, "image_attribution_enabled", True)
        visual_history = getattr(self.config, "visual_history_refs_enabled", False)

        # 被戳时先回戳对方（再走下面的文字回复），像真人互相戳着玩。
        # 回戳用独立短冷却：连续戳都能回戳，只防秒级狂戳。
        poke_back_done = False
        if poke_event and self._allow_poke_back(event):
            poke_back_done = await self._send_group_poke(
                websocket, event.get("group_id"), event.get("user_id")
            )

        # 文字回复用独立长冷却：冷却期内只回戳、不生成大段文字，避免文字刷屏。
        if poke_event and not self._allow_poke_text(event):
            LOGGER.info(
                "戳一戳文字回复进入冷却：conversation=%s user=%s",
                _conversation_id(event),
                event.get("user_id"),
            )
            return

        # 触发判断前先确定被引用者：能补齐 event.reply 时，后续"引用了谁"的
        # 判断就是确定值，而不是在信息缺失时盲目抢答。
        if is_message and _has_reply_segment(event):
            await self._ensure_quoted_sender_id(websocket, event, deadline=analysis_deadline)

        # 群里有人明确表示“不聊了”：结束该成员会话，回一句确定性俏皮话后直接
        # 收尾，不再打开/续期会话，也不走模型与随机搭话，避免对方已经想停却还在接话。
        if (
            is_message
            and event.get("message_type") == "group"
            and not push_event
            and _looks_like_end_conversation(plain_text)
        ):
            self._group_reply_focus.close_session(event)
            # 进入两小时休眠：之后只认 @ 或引用，关键词一律不触发。
            self._group_reply_focus.suppress_after_end(event)
            try:
                await self.send_reply(
                    websocket,
                    event,
                    random.choice(_END_CONVERSATION_FALLBACK_REPLIES),
                    model_type="chat",
                    first_delay=False,
                    group_quote=False,
                )
            except Exception as send_exc:  # noqa: BLE001
                LOGGER.warning("结束会话兜底消息发送失败：%s", send_exc)
            return

        # “不聊了”后的休眠期：该成员只有 @ 或引用机器人才会被回复。
        group_suppressed = bool(
            is_message
            and event.get("message_type") == "group"
            and not push_event
            and self._group_reply_focus.is_suppressed(event)
        )

        preliminary_reply = push_event or poke_command_hit or should_reply(
            event,
            self.config.bot_qq,
            self.config.reply_mode,
            self.config.owner_qqs,
        )
        active_group_continuation = False
        proactive_ambient = False
        explicit_group_mention = bool(
            is_message
            and event.get("message_type") == "group"
            and not push_event
            and not group_suppressed
            and is_bot_mentioned(event, self.config.bot_qq, plain_text)
        )
        if explicit_group_mention:
            # 「仅 @ 回复」的群不存在"续聊"：会话一旦打开，该成员之后的表情和插话
            # 都会被当成续聊（is_continuation）绕过 @ 检查，而且每次命中还会滑动续期。
            # 这里直接不打开会话，让"每轮都要 @ "的语义从源头成立。
            if not object_requires_mention(
                scope="group",
                user_id=str(event.get("user_id") or ""),
                group_id=str(event.get("group_id") or ""),
            ):
                self._group_reply_focus.open_session(
                    event,
                    nickname=_nickname(event) or "",
                )
        elif is_message and event.get("message_type") == "group" and not push_event:
            if not group_suppressed:
                active_group_continuation = False
                # 文本启发式只判断"像不像续聊"，但分不清"你"在对谁说话。
                # 这里先做非侵入的候选判断，再把最终决定权交给带近期群聊上下文的
                # 模型门：模型确认是在对机器人说话才续期并回复，否则不抢答。
                continuation_gate_checked = False
                if self._group_reply_focus.continuation_candidate(
                    event,
                    plain_text,
                ):
                    continuation_gate_checked = True
                    group_context = self._format_ambient_group_context(event)
                    confirmed = False
                    with contextlib.suppress(TimeoutError):
                        async with reply_phase(analysis_deadline):
                            confirmed = await self._llm_ambient_gate_should_reply(
                                plain_text,
                                group_context,
                                speaker_name=_nickname(event) or "",
                            )
                    if confirmed:
                        self._group_reply_focus.renew_continuation(event)
                        active_group_continuation = True
                preliminary_reply = preliminary_reply or active_group_continuation
                # 没有任何明确触发、且续聊门没有裁决过时，普通群聊由模型按内容判断
                # 是否搭话（带冷却）。硬上限刚触发冷却时也不得再走随机搭话。
                if (
                    not preliminary_reply
                    and not continuation_gate_checked
                    and not self._group_reply_focus.is_suppressed(event)
                ):
                    with contextlib.suppress(TimeoutError):
                        async with reply_phase(analysis_deadline):
                            proactive_ambient = await self._maybe_ambient_group_reply(
                                event, plain_text
                            )
                    preliminary_reply = preliminary_reply or proactive_ambient
        # 休眠期内只放行 @ 或引用机器人：关键词、续聊、随机搭话一律不回。
        if group_suppressed:
            at_bot, _at_other = _at_segment_targets(event, self.config.bot_qq)
            quotes_bot = (
                _has_reply_segment(event)
                and _quoted_sender_is_bot(event, self.config.bot_qq) is True
            )
            # 冷却期重新裁决：仅 @ 或引用可回复，其余一律压回 False
            # （覆盖前面 should_reply 因身份关键词等给出的 True）。
            # 不提前 return：消息继续向下完成上下文与记忆记录，
            # 仅在统一发送门处被拦下，避免冷却期丢失该成员的上下文。
            preliminary_reply = bool(at_bot or quotes_bot)
        voice_transcript = None
        voice_error: Exception | None = None
        if is_message and (event.get("message_type") == "private" or preliminary_reply):
            try:
                async with reply_phase(analysis_deadline):
                    voice_transcript = await self.voice.transcribe_event(
                        event,
                        lambda action, params: self.call_action_and_wait(
                            websocket,
                            action,
                            params,
                            self.config.voice_service_timeout_seconds,
                        ),
                    )
            except Exception as exc:
                voice_error = exc
                print(f"[onebot] Voice transcription skipped: {exc}")
        if voice_transcript is not None:
            plain_text = voice_transcript.text

        if is_message:
            with contextlib.suppress(Exception):
                async with reply_phase(analysis_deadline):
                    await self.stickers.capture_from_event(
                        event,
                        plain_text,
                        self.config.sticker_capture_enabled,
                        self.config.sticker_capture_max_bytes,
                    )

        should_send_reply = preliminary_reply
        conversation_id = _conversation_id(event)
        # 记下本轮用户原话：HD2 执行器据此区分“要新的/想再看”和“只是对着图吐槽”。
        _note_hd2_turn_text(self, conversation_id, plain_text)
        if is_message:
            self._remember_pending_group_visual(event)
        # 入群事件**刻意绕开下面三道限流**（用户明确要求"入群必回"）：
        # 群内 75 秒冷却、blocked 档案、回复策略的**频率**门控。语义上它是一次"事件"
        # 而不是一次群聊插话——同一批人陆续进群时不该因为刚回过话就漏掉欢迎。
        # 唯一的例外是对象级模式（禁止回复 / 只记录 / 仅 @ 回复）：那表达的是"这个对象
        # 不该被主动搭话"，优先级高于"入群必回"，在下面单独判定。
        if (
            should_send_reply
            and not active_group_continuation
            and not join_event
            and not self._smart_group_reply_allowed(
                event,
                conversation_id,
                plain_text,
            )
        ):
            should_send_reply = False
        # 群内重复内容去重：多个成员发送意思相同的消息时，窗口内只回复一次；
        # 入群/戳一戳等事件（push_event）不参与去重。
        if (
            should_send_reply
            and not active_group_continuation
            and not push_event
            and self._duplicate_group_content(event, conversation_id, plain_text)
        ):
            should_send_reply = False
        profile_id = _profile_id(event)
        nickname = _nickname(event)
        is_owner = _as_int(event.get("user_id")) in set(self.config.owner_qqs)
        trust_tier = getattr(self.reply_engine.memory, "trust_tier", None)
        if (
            is_message
            and not join_event
            and not is_owner
            and callable(trust_tier)
            and trust_tier(profile_id) == "blocked"
        ):
            should_send_reply = False
        if should_send_reply and join_event:
            # 入群欢迎没有 @、也不构成续聊，因此不会被下面的策略门控拦住。对象级模式
            # 必须在这里单独生效，否则"只记录"和"仅 @ 回复"的群会继续收到入群欢迎
            # ——实测 19:16 的那条欢迎就是在 quiet（只记录）模式下发出去的。
            # （戳一戳不需要在这里判：它没被排除在下面的门控之外，已经受对象策略约束。）
            forced_block = forced_event_block_reason(
                scope="group" if event.get("message_type") == "group" else "private",
                user_id=str(event.get("user_id") or ""),
                group_id=str(event.get("group_id") or ""),
                is_owner=is_owner,
            )
            if forced_block:
                LOGGER.info(
                    "强制事件被对象策略拦截：conversation=%s user=%s group=%s reason=%s",
                    conversation_id,
                    event.get("user_id"),
                    event.get("group_id"),
                    forced_block,
                )
                should_send_reply = False
        # 回复策略（按对象/好感度/活跃度的门控与频率上限）在策略启用时才生效；
        # strategy_limits 同时承载本轮的长度策略，None 表示策略未启用。
        strategy_limits: dict[str, Any] | None = None
        if is_message and should_send_reply and not join_event:
            decision = self._evaluate_reply_strategy(
                event,
                profile_id=profile_id,
                plain_text=plain_text,
                is_owner=is_owner,
                is_continuation=active_group_continuation,
            )
            if not decision.allowed:
                LOGGER.info(
                    "回复策略拦截：conversation=%s user=%s group=%s reason=%s",
                    conversation_id,
                    event.get("user_id"),
                    event.get("group_id"),
                    decision.reason,
                )
                should_send_reply = False
            elif decision.strategy:
                strategy_limits = decision.strategy
        addressed_to_bot = (
            event.get("message_type") == "private"
            or push_event
            or (
                event.get("message_type") == "group"
                and (should_send_reply or is_bot_mentioned(event, self.config.bot_qq, plain_text))
            )
        )
        group_reply_focus = None
        if is_message and event.get("message_type") == "group" and not push_event:
            group_reply_focus = self._group_reply_focus.resolve(
                event,
                plain_text,
                nickname=nickname or "",
                addressed_to_bot=addressed_to_bot,
            )
            if active_group_continuation and group_reply_focus is not None:
                group_reply_focus = replace(group_reply_focus, source="active_session")
            elif proactive_ambient and group_reply_focus is not None:
                # 主动插话：换成"先分清谁对谁说话"的语境，避免按"强制回复焦点"
                # 把别人之间的问题当成问自己。
                group_reply_focus = replace(group_reply_focus, source="proactive_ambient")
            if not addressed_to_bot:
                self._group_reply_focus.remember(
                    event,
                    plain_text,
                    nickname=nickname or "",
                    addressed_to_bot=False,
                )

        if is_message:
            self._log_message_decision(event, plain_text, should_send_reply)
            LOGGER.info(
                "消息决策：conversation=%s reply=%s mode=%s",
                conversation_id,
                should_send_reply,
                self.config.reply_mode,
            )

        if is_message:
            message_id = str(event.get("message_id") or "") or None
            history_options: dict[str, Any] = (
                {"image_refs": build_image_refs(event)} if visual_history else {}
            )
            if event.get("message_type") == "group":
                if visual_history:
                    history_options["event_id"] = message_id
                self.reply_engine.observe_group_incoming(
                    event.get("group_id"),
                    event.get("user_id"),
                    plain_text,
                    nickname,
                    runtime_context=(
                        self.config.group_context_enabled and not should_send_reply
                    ),
                    addressed_to_bot=addressed_to_bot,
                    is_owner=is_owner,
                    remember_targets=True,
                    **history_options,
                )
            else:
                self.reply_engine.remember_target(conversation_id, event)
                if profile_id != conversation_id:
                    self.reply_engine.remember_target(profile_id, event)
                self.reply_engine.observe_incoming(
                    conversation_id,
                    plain_text,
                    nickname,
                    actor_id=event.get("user_id"),
                    runtime_context=False,
                    profile_id=profile_id,
                    event_id=message_id,
                    **history_options,
                )

        if not should_send_reply:
            # 主动搭话在模型门通过后被去重/策略/信任层拦下：释放认领、不记冷却，
            # 让群里下一条值得接的话仍能马上尝试。
            if proactive_ambient:
                self._finish_ambient_claim(event, delivered=False)
            return

        # 常见点歌表达在聊天模型之前处理。它们只读取 data/music 直属的成品，
        # 不受模型工具调用、TTS 开关或群聊提示词影响，也不会用文字假装唱歌。
        turn_id = str(event.get("message_id") or uuid.uuid4().hex)
        singing_decision = self.singing.resolve(profile_id, plain_text)
        if singing_decision.handled and not _server.is_event_modality_allowed(event, "voice"):
            # 点歌属于语音模型能力；未授权时回到普通文本回复，不读取或发送音频。
            LOGGER.info("语音白名单拒绝点歌：user=%s group=%s", event.get("user_id"), event.get("group_id"))
            singing_decision = replace(singing_decision, handled=False)
        if singing_decision.handled:
            if self.cognition_shadow is not None:
                self.cognition_shadow.submit(
                    ConversationTurnRequest(
                        turn_id=turn_id,
                        conversation_id=conversation_id,
                        profile_id=profile_id,
                        kind="group" if event.get("message_type") == "group" else "private",
                        user_text=plain_text,
                        nickname=nickname,
                        actor_id=str(event.get("user_id") or "") or None,
                        addressed_to_bot=addressed_to_bot,
                    ),
                    profile=self.reply_engine.profile_for(profile_id),
                )
            outgoing, fallback_text = self._singing_outgoing(
                event,
                plain_text,
                singing_decision,
            )
            delivered_text = await self.send_reply(
                websocket,
                event,
                outgoing,
                fallback_text=fallback_text or None,
                first_delay=False,
                model_type="voice",
                model_name=self._delivery_model_name("voice"),
                delivery_deadline=budget.delivery_deadline if budget is not None else None,
            )
            if outgoing and not delivered_text:
                self._record_reply_failure(
                    event,
                    turn_id=turn_id,
                    conversation_id=conversation_id,
                    user_text=plain_text,
                    model_reply=singing_decision.reply_text,
                    reason="歌曲语音或文本发送失败",
                    model_type="voice",
                    model_name=self._delivery_model_name("voice"),
                )
                if proactive_ambient:
                    self._finish_ambient_claim(event, delivered=False)
                return
            recorded_reply = delivered_text
            if self.cognition_shadow is not None:
                self.cognition_shadow.record_live_outcome(
                    turn_id,
                    reply_text=singing_decision.reply_text,
                    delivered_text=recorded_reply,
                    voice_mode="singing" if singing_decision.song else "",
                )
            self._mark_smart_group_reply(event, conversation_id, plain_text)
            self._remember_group_reply_key(event, conversation_id, plain_text)
            self.reply_engine.record_bot_reply(
                conversation_id,
                recorded_reply,
                False,
                profile_id=profile_id,
            )
            self._log_reply_event(
                event,
                conversation_id=conversation_id,
                user_text=plain_text,
                model_reply="",
                delivered_reply=recorded_reply,
                voice_mode="singing" if singing_decision.song else "",
                reply_focus_source=str(getattr(group_reply_focus, "source", "") or ""),
                reply_focus_text=str(getattr(group_reply_focus, "focus_text", "") or ""),
            )
            # 点歌回复已经发出：若是主动搭话接的这轮，按「已送达」记冷却。
            if proactive_ambient:
                self._finish_ambient_claim(event, delivered=True)
            return

        requested_quote_id = referenced_message_id(event)
        legacy_pending_visual = None
        if (image_attribution or visual_history) and requested_quote_id:
            # An explicit reference fixes the target. Unrelated pending and
            # recent images must not stand in for a missing quoted message.
            analysis_event = event
        else:
            focus_event = (
                group_reply_focus.analysis_event
                if group_reply_focus is not None and group_reply_focus.source == "previous_same_sender"
                else None
            )
            analysis_event = self._event_with_pending_group_visual(event, focus_event=focus_event)
            if not image_attribution and not requested_quote_id and focus_event is None:
                bucket = self._pending_group_visual_events.get(_pending_visual_key(event))
                if bucket and bucket.maxlen == 1 and _event_has_visual_material(analysis_event):
                    legacy_pending_visual = bucket[-1][1]
        vision_allowed = _server.is_event_modality_allowed(event, "vision")
        history_quote_refs = []
        if visual_history and vision_allowed and requested_quote_id:
            history_quote_refs = self.reply_engine.memory.history_image_refs(
                conversation_id, requested_quote_id
            )
        glossary_config = self.config
        glossary_mode = glossary_mode_for(glossary_config, event) if is_message else "off"
        glossary_quote = ""
        quote_options: dict[str, Any] = {}
        if glossary_mode != "off" and requested_quote_id:
            def capture_glossary_quote(message_id, payload, message):
                nonlocal glossary_quote
                glossary_quote = verified_glossary_quote(
                    glossary_config, event, message_id, payload, message
                )
            quote_options["on_resolved"] = capture_glossary_quote
        (
            quoted_message_id,
            quoted_text,
            quoted_segments,
            quoted_sender_name,
            quoted_sender_id,
            quoted_sent_at,
        ) = await self._resolve_quoted_message(
            websocket, event, deadline=analysis_deadline, **quote_options
        )

        cached_images: list[CachedImage] = []
        cache = getattr(self, "_visual_followup_cache", None) if visual_history else None
        user_image_followup = _should_reuse_cached_visual(analysis_event, plain_text)
        incoming_segments = event.get("message")
        has_other_material = isinstance(incoming_segments, list) and any(
            isinstance(item, dict) and item.get("type") in {"file", "video"}
            for item in incoming_segments
        )
        if (
            cache is not None
            and vision_allowed
            and not _event_has_visual_material(analysis_event)
            and not has_other_material
            and "://" not in plain_text
            and "://" not in quoted_text
            and (user_image_followup or quoted_message_id)
        ):
            if quoted_message_id:
                matched = cache.find_message(conversation_id, quoted_message_id, now=started_at)
                if any(item.result is not None for item in matched):
                    by_index = {item.origin.segment_index: item for item in matched}
                    if quoted_segments:
                        live_indices = [
                            index for index, item in enumerate(quoted_segments) if is_visual_segment(item)
                        ]
                        targets = _image_numbers(plain_text, len(live_indices))
                        needed = live_indices if not targets else [
                            index for number, index in enumerate(live_indices, 1) if number in targets
                        ]
                        if needed and (not targets or len(needed) == len(targets)) and all(
                            index in by_index and by_index[index].result is not None for index in needed
                        ):
                            cached_images = [
                                by_index.get(index) or CachedImage(ImageOrigin(
                                    message_id=quoted_message_id, segment_index=index,
                                    sender_id=quoted_sender_id, sender_name=quoted_sender_name,
                                    origin="quoted",
                                ), None)
                                for index in live_indices
                            ]
                    else:
                        for ref in history_quote_refs:
                            index = ref["segment_index"]
                            by_index.setdefault(index, CachedImage(ImageOrigin(
                                message_id=quoted_message_id, segment_index=index,
                                sender_id=ref["sender_id"], sender_name=ref["sender_name"],
                                origin="quoted", reason="download_failed",
                            ), None))
                        cached_images = [by_index[index] for index in sorted(by_index)]
            else:
                latest = cache.find(
                    conversation_id,
                    sender_id=str(event.get("user_id") or ""),
                    message_id="",
                    now=started_at,
                )
                if latest is not None:
                    cached_images = [latest]
        if not cached_images and not ((image_attribution or visual_history) and quoted_message_id):
            analysis_event = self._event_with_recent_group_visuals(analysis_event)
        if quoted_segments:
            quote_origin = (
                {
                    "quoted_message_id": quoted_message_id,
                    "quoted_sender_id": quoted_sender_id,
                    "quoted_sent_at": quoted_sent_at,
                }
                if image_attribution else {}
            )
            analysis_event = self._event_with_quoted_message(
                analysis_event,
                quoted_segments,
                quoted_sender_name,
                **quote_origin,
            )
        # 给模型补上引用的客观来源（谁发的、多久以前、什么类型、是不是刚发的
        # 情报图）。模型据此判断“这是我自己刚发的战线图”，不必每次重查。
        model_input_text = _compose_model_input(
            plain_text,
            quoted_text,
            provenance=self._quoted_provenance(
                quoted_sender_name,
                quoted_sender_id,
                quoted_sent_at,
                quoted_text,
                quoted_segments,
                conversation_id,
                quoted_message_id,
            ),
        )
        if poke_action_done:
            # 明确告诉模型戳人动作已经完成，避免它回复“我不能操作”。
            model_input_text = (
                f"{model_input_text}\n\n"
                "【系统动作反馈】你已经成功戳了一下对方，这个戳一戳动作已经由系统完成，"
                "对方能看到。请自然地确认这件事，简短回应一句即可，不要说自己做不到、"
                "不能操作、只能喊一声之类的话。"
            )
        elif poke_back_done:
            # 被戳后已经回戳；回戳只是个小动作，引导模型自由接话，不要每次都确认它。
            model_input_text = (
                f"{model_input_text}\n\n"
                "【系统动作反馈】你刚刚已经回戳了对方一下，这个小动作对方已经看到，"
                "不必再描述或确认它。被戳之后想说什么都行，像真人朋友打闹那样："
                "可以傲娇嫌弃、吐槽、反问、撒娇，也可以不接这个梗、直接聊点别的。"
                "回复短一点、口语化，别每次都围着“回戳/扯平”说，也不要说自己做不到、"
                "不能操作。下面只是方向，学感觉、每次换着来，不要照抄："
                "“戳我干嘛啦，无聊。”“你是不是闲的？”“哼，我大人有大量，不跟你计较。”"
                "“就这？没吃饭吗。”“别戳别戳，再戳要收费了啊。”“怎么，想我了？”"
            )
        voice_only_text = plain_text.replace("@群友", "").strip()
        if (
            voice_error is not None
            and find_record_segments(event.get("message"))
            and voice_only_text == "[语音]"
        ):
            self._record_reply_failure(
                event,
                turn_id=turn_id,
                conversation_id=conversation_id,
                user_text=model_input_text,
                model_reply="",
                reason=f"语音识别失败：{voice_error}",
                model_type="voice",
                model_name=self._delivery_model_name("voice"),
            )
            if budget is not None and isinstance(voice_error, TimeoutError):
                try:
                    await self.send_reply(
                        websocket,
                        event,
                        "唔……这条语音我没能及时听清。你再说一遍，或者发文字给我？",
                        model_type="chat",
                        first_delay=False,
                        group_quote=False,
                        delivery_deadline=budget.delivery_deadline,
                    )
                except Exception as exc:
                    LOGGER.warning("语音识别超时的文字兜底未发送：%s", exc)
            if proactive_ambient:
                self._finish_ambient_claim(event, delivered=False)
            return

        has_current_visual = _event_has_visual_material(analysis_event)
        if has_current_visual:
            self._recent_visual_contexts.pop(conversation_id, None)

        tool_context = None
        analyze_options: dict[str, Any] = {"allow_vision": vision_allowed}
        if budget is not None:
            analyze_options["deadline"] = analysis_deadline
        if image_attribution:
            analyze_options["image_refs_max"] = getattr(self.config, "toolbox_image_refs_max", 4)
            analyze_options["visual_question"] = plain_text
        try:
            async with reply_phase(budget.hard_deadline if budget is not None else None):
                if cached_images:
                    tool_context = await self._analyze_cached_images(
                        cached_images, plain_text, bool(quoted_message_id), analysis_deadline
                    )
                if tool_context is None:
                    tool_context = await self.tools.analyze(
                        analysis_event,
                        model_input_text,
                        lambda action, params: self.call_action_and_wait(
                            websocket,
                            action,
                            params,
                            self.config.toolbox_timeout_seconds,
                        ),
                        **analyze_options,
                    )
        except Exception as exc:
            LOGGER.warning("多模态/工具分析跳过：conversation=%s error=%s", conversation_id, exc)
        if (
            tool_context is None and history_quote_refs
            and not _event_has_visual_material(event)
        ):
            tool_context = ToolAnalysisResult(
                category="image",
                style="direct",
                read_level="metadata_only",
                visual_kind="image",
                visual_status="unavailable",
                image_origins=[
                    ImageOrigin(
                        message_id=ref["message_id"],
                        segment_index=ref["segment_index"],
                        sender_id=ref["sender_id"],
                        sender_name=ref["sender_name"],
                        origin="quoted",
                        label=f"图{index}",
                        reason="download_failed",
                    )
                    for index, ref in enumerate(history_quote_refs, 1)
                ],
            )
        if tool_context is not None and not cached_images and conversation_id.startswith("private:"):
            try:
                from ...knowledge.ingestion import archive_analysis

                knowledge = getattr(self.reply_engine.memory, "knowledge", None)
                if knowledge is not None:
                    archive_analysis(knowledge, conversation_id, tool_context,
                                     event_id=str(event.get("message_id") or ""), occurred_at=event.get("time"))
            except Exception as exc:
                LOGGER.warning("资料存档失败：conversation=%s error=%s", conversation_id, exc)
        if (
            vision_allowed
            and tool_context is None
            and not ((image_attribution or visual_history) and quoted_message_id)
            and _should_reuse_cached_visual(analysis_event, model_input_text)
        ):
            cached = self._recent_visual_contexts.get(conversation_id)
            if (
                cached and (image_attribution or visual_history)
                and event.get("message_type") == "group"
                and (len(cached) < 3 or cached[2] != str(event.get("user_id") or ""))
            ):
                cached = None
            if cached and time.time() - cached[0] <= _server.VISUAL_CONTEXT_TTL_SECONDS:
                # 兼容旧的 2 元组缓存：缺失发送者时留空，按“非本人”处理而不猜测。
                cached_context = cached[1]
                # 别人发的图才标注归属；本人发的图返回空串。
                origin_name = cached_origin_name(
                    cached, str(event.get("user_id") or "")
                )
                try:
                    if getattr(cached_context, "visual_data", None):
                        async with reply_phase(analysis_deadline):
                            followup = await self.tools.analyze_visual_followup(
                                cached_context,
                                model_input_text,
                                **(
                                    {"deadline": analysis_deadline}
                                    if analysis_deadline is not None else {}
                                ),
                                allow_vision=vision_allowed,
                            )
                        if followup is not None and origin_name:
                            # 追问生成的是新结果，用 replace 补上归属字段。
                            tool_context = dataclasses.replace(
                                followup, sender_origin_name=origin_name
                            )
                        else:
                            tool_context = followup
                except Exception as exc:
                    LOGGER.warning("图片追问分析失败：conversation=%s error=%s", conversation_id, exc)
                if tool_context is None:
                    # 直接复用旧结果时同样补上归属字段。
                    tool_context = (
                        dataclasses.replace(
                            cached_context, sender_origin_name=origin_name
                        )
                        if origin_name
                        else cached_context
                    )
            elif cached:
                self._recent_visual_contexts.pop(conversation_id, None)
        if cache is not None and not cached_images and isinstance(tool_context, ToolAnalysisResult):
            cache.remember(
                conversation_id,
                tool_context,
                now=asyncio.get_running_loop().time(),
                max_bytes=getattr(self.config, "toolbox_vision_max_bytes", 8_000_000),
            )
        attributed_images = getattr(tool_context, "image_origins", ())
        tracked_images = getattr(tool_context, "image_tracking", ()) or attributed_images
        if (
            getattr(tool_context, "visual_kind", "") not in {"image", "sticker"}
            or getattr(tool_context, "visual_status", "") not in {"verified", "ocr_only", "metadata_only"}
        ):
            legacy_pending_visual = None
        dropped_images = getattr(tool_context, "dropped_images", ())
        legacy_cache_safe = not attributed_images or (
            len(attributed_images) == 1
            and attributed_images[0].sender_id == str(event.get("user_id") or "")
        )
        if tool_context is not None and not cached_images and legacy_cache_safe and (
            has_current_visual or getattr(tool_context, "visual_data", None)
        ):
            # 确定图片真实发送者：当前事件带图则是当前人；复用别人图的结果
            # 已带 sender_origin_name，沿用其归属，避免在多轮追问里被当前人认领。
            if getattr(tool_context, "sender_origin_name", ""):
                store_sender_id = ""
                store_sender_name = str(tool_context.sender_origin_name)
            else:
                store_sender_id = str(event.get("user_id") or "")
                store_sender_name = str(
                    _nickname(event) or store_sender_id
                )
            self._recent_visual_contexts[conversation_id] = (
                time.time(),
                tool_context,
                store_sender_id,
                store_sender_name,
            )
            if len(self._recent_visual_contexts) > 256:
                oldest = min(
                    self._recent_visual_contexts,
                    key=lambda key: self._recent_visual_contexts[key][0],
                )
                self._recent_visual_contexts.pop(oldest, None)
        if voice_transcript is not None:
            tool_context = VoicePromptContext(
                voice_transcript,
                material_context=tool_context,
                prefer_voice_reply=bool(self.config.voice_reply_to_voice),
            )

        if self.cognition_shadow is not None:
            request = ConversationTurnRequest(
                turn_id=turn_id,
                conversation_id=conversation_id,
                profile_id=profile_id,
                kind="group" if event.get("message_type") == "group" else "private",
                user_text=model_input_text,
                nickname=nickname,
                actor_id=str(event.get("user_id") or "") or None,
                quoted_text=quoted_text,
                reply_focus_source=str(getattr(group_reply_focus, "source", "") or ""),
                reply_focus_text=str(getattr(group_reply_focus, "focus_text", "") or ""),
                addressed_to_bot=addressed_to_bot,
            )
            profile_snapshot = self.reply_engine.profile_for(profile_id)
            self.cognition_shadow.submit(
                request,
                _server.evidence_from_tool_context(tool_context),
                profile=profile_snapshot,
            )

        # 自然语言 HD2 触发门：私聊直接放行；群聊仅当本轮明确 @ 了机器人。
        # 斜杠命令在更前面的守卫已处理，这里只影响 query_helldivers 工具是否可用。
        mentioned_in_group = event.get("message_type") == "group" and is_bot_mentioned(
            event, self.config.bot_qq, plain_text
        )
        hd2_nl_allowed = event.get("message_type") == "private" or mentioned_in_group
        # 这行是排障用的证据：allowed=False 说明工具压根没给模型，allowed=True
        # 却看不到 nl tool 日志，才是模型自己没调用。没有它只能靠猜。
        LOGGER.info(
            "[HD2] nl gate scope=%s mentioned=%s allowed=%s",
            event.get("message_type"),
            mentioned_in_group,
            hd2_nl_allowed,
        )

        extra_system = self._reply_strategy_system_prompt(strategy_limits)
        if hd2_nl_allowed:
            # 确定性命令提示：用户提到强命令词/缩写时，明确告诉模型对应的规范
            # 命令，提高 NL 召回；只提示不强制，模型仍结合上下文判断是否调用。
            hinted_command = detect_hd2_command_hint(plain_text)
            hinted_entity = detect_hd2_entity_hint(plain_text)
            # 命中具体条目、或命中无需参数的无参强命令时，先由程序查好：
            # 卡片直接进待发队列，模型只负责配一句引导语。群聊里模型常常
            # 嘴上说“已发”却根本没调用工具，这类无参命令尤其容易翻车，
            # 交给程序比交给模型靠谱。
            prefetch = hd2_prefetch_target(plain_text)
            verified_intel = ""
            prefetch_label = ""
            if prefetch is not None:
                prefetch_command, prefetch_argument = prefetch
                prefetch_label = prefetch_argument or prefetch_command
                try:
                    verified_intel = await self._hd2_nl_executor(
                        conversation_id,
                        prefetch_command,
                        prefetch_argument,
                        internal=False,
                    )
                except Exception as exc:  # noqa: BLE001
                    LOGGER.warning("[HD2] auto intel failed: %s", exc)
                    verified_intel = ""
                if verified_intel.startswith(
                    ("Helldivers 情报获取失败", "该命令没有返回情报")
                ):
                    verified_intel = ""
                LOGGER.info(
                    "[HD2] auto intel command=%s target=%s ok=%s",
                    prefetch_command,
                    prefetch_label,
                    bool(verified_intel),
                )
            if verified_intel:
                prefix = f"{extra_system}\n" if extra_system else ""
                extra_system = (
                    prefix
                    + f"已针对“{prefetch_label}”查好情报，会随本轮回复一起发出。"
                    "请严格依据下面这份回执用一句自然的话引导，不要再次调用查询工具，"
                    "也不要凭记忆改写装备名或数值：\n"
                    + verified_intel
                )
            elif hinted_command or hinted_entity:
                command = hinted_command or "hd2data"
                mentioned = hinted_entity or hinted_command
                prefix = f"{extra_system}\n" if extra_system else ""
                if command == "wiki":
                    extra_system = (
                        prefix
                        + "用户在问《Helldivers 2》的维基条目，这对应"
                        " query_helldivers 工具的 command=\"wiki\"。若确认是在查"
                        "游戏内容，请直接调用该工具，argument 填用户要查的条目名；"
                        "与游戏无关则正常对话。"
                    )
                elif command == "hd2data":
                    extra_system = (
                        prefix
                        + f"用户提到了“{mentioned}”，这对应 query_helldivers"
                        f" 工具的 command=\"{command}\"。若确认是在询问"
                        "《Helldivers 2》某件装备或敌人的数据，请直接调用该工具，"
                        "argument 填具体条目名；判断不出是哪个条目时先反问一句，"
                        "不要空着 argument 调用；与游戏无关则正常对话。"
                    )
                else:
                    extra_system = (
                        prefix
                        + f"用户提到了“{mentioned}”，这对应 query_helldivers"
                        f" 工具的 command=\"{command}\"。若确认是在询问"
                        "《Helldivers 2》情报，请直接调用该工具；"
                        "与游戏无关则正常对话。"
                    )

        if glossary_mode != "off" and self.config is glossary_config:
            current_glossary_text = (
                voice_transcript.text if voice_transcript is not None
                else glossary_text(event.get("message"))
            )
            glossary_hint = glossary_prompt(
                self, glossary_mode, event, current_glossary_text, glossary_quote
            )
            if glossary_hint:
                extra_system = f"{extra_system}\n{glossary_hint}" if extra_system else glossary_hint

        generation_deadline = budget.hard_deadline if budget is not None else None
        generation_options = (
            {"turn_deadline": generation_deadline} if budget is not None else {}
        )
        if attributed_images:
            generation_options["visual_question"] = plain_text
        chat_started_at = asyncio.get_running_loop().time()
        chat_expired = False
        try:
            async with reply_phase(generation_deadline):
                reply_text = await self.reply_engine.reply(
                    conversation_id,
                    model_input_text,
                    nickname,
                    profile_id=profile_id,
                    observed=True,
                    tool_context=tool_context,
                    reply_focus=group_reply_focus,
                    extra_system=extra_system,
                    hd2_nl_allowed=hd2_nl_allowed,
                    **generation_options,
                )
        except TimeoutError:
            LOGGER.warning("对话处理预算耗尽：scope=%s", event.get("message_type"))
            reply_text = ""
            failure_reason = "对话处理截止时间已到"
            chat_expired = True
        except Exception as exc:
            LOGGER.exception("回复引擎异常：conversation=%s", conversation_id)
            reply_text = ""
            failure_reason = f"{type(exc).__name__}: {exc}"
        else:
            consume_failure = getattr(self.reply_engine, "consume_reply_failure", None)
            failure_reason = (
                str(consume_failure(conversation_id) or "").strip()
                if callable(consume_failure)
                else ""
            )
        generated_at = asyncio.get_running_loop().time()

        def record_media_turn() -> None:
            directory = self._event_log.parent
            log_attribution(directory, conversation_id, attributed_images, dropped_images)
            if budget is None:
                return
            end = asyncio.get_running_loop().time()
            material_ms = max(0, _as_int(event.get("_atri_material_elapsed_ms")) or 0)
            processing_ms = round((generated_at - budget.started_at) * 1000)
            phase = ""
            if chat_expired or generated_at >= budget.hard_deadline or "TimeoutError" in failure_reason:
                phase = "chat"
            elif chat_started_at >= budget.analysis_deadline:
                phase = "analysis"
            log_visual_budget(directory, {
                "message_id": message_key(event.get("message_id")),
                "images_total": len(attributed_images) + len(dropped_images),
                "images_analyzed": sum(image.evidence_level != "none" for image in attributed_images),
                "images_unavailable": sum(image.status == "unavailable" for image in attributed_images),
                "images_skipped": sum(image.status == "skipped" for image in attributed_images),
                "analysis_elapsed_ms": round((chat_started_at - budget.started_at) * 1000),
                "chat_elapsed_ms": round((generated_at - chat_started_at) * 1000),
                "processing_elapsed_ms": processing_ms,
                "material_elapsed_ms": material_ms,
                "delivery_elapsed_ms": round((end - generated_at) * 1000),
                "turn_elapsed_ms": material_ms + round((end - budget.started_at) * 1000),
                "budget_exhausted_stage": phase,
                "chat_deadline_source": "turn_deadline",
            })
        if not str(reply_text or "").strip():
            reason = failure_reason or "回复引擎返回空结果"
            self._record_reply_failure(
                event,
                turn_id=turn_id,
                conversation_id=conversation_id,
                user_text=model_input_text,
                model_reply="",
                reason=reason,
                tool_context=tool_context,
                reply_focus=group_reply_focus,
                quoted_message_id=quoted_message_id,
                model_type=("vision" if has_current_visual or getattr(tool_context, "visual_data", None) else "chat"),
                model_name=self._delivery_model_name("vision" if has_current_visual or getattr(tool_context, "visual_data", None) else "chat"),
            )
            # 2026-11-07 改动：回复失败不再完全静默。
            # 旧逻辑记录后直接 return，用户侧收不到任何东西（表现为“AI 卡住”，
            # 日志只有 ReadTimeout）。现在发一句降级话术，让用户知道这轮没接住、
            # 可以再说一次，而不是干等。只发文字，不带引用、不延迟，避免二次阻塞。
            # 戳一戳动作本身已成功、只是配套文字超时的情况下，回一句不误导的确定性
            # 俏皮话，而不是让用户以为戳失败而重复发指令。
            if poke_action_done or poke_back_done:
                fallback_text = random.choice(_POKE_DONE_FALLBACK_REPLIES)
            elif _is_upstream_outage_failure(reason):
                fallback_text = random.choice(_UPSTREAM_OUTAGE_FALLBACK_REPLIES)
            else:
                fallback_text = "唔……这轮我想太久，脑袋卡了一下。你再说一遍？"
            try:
                await self.send_reply(
                    websocket,
                    event,
                    fallback_text,
                    model_type="chat",
                    first_delay=False,
                    group_quote=False,
                    delivery_deadline=budget.delivery_deadline if budget is not None else None,
                )
            except Exception as send_exc:  # noqa: BLE001
                LOGGER.warning("失败兜底消息发送失败：%s", send_exc)
            record_media_turn()
            # 即使文字回复为空，HD2 工具可能已成功取到情报，仍把情报发出，避免白查。
            await self._send_pending_hd2_nl(
                websocket,
                event,
                conversation_id,
                delivery_deadline=budget.delivery_deadline if budget is not None else None,
            )
            if self.cognition_shadow is not None:
                self.cognition_shadow.record_live_outcome(
                    turn_id,
                    reply_text="",
                    delivered_text="",
                    voice_mode="",
                )
            # 这轮只发了"想太久"降级话术，不算一次成功的主动搭话：释放认领，
            # 让下一句值得接的话还能尝试（不当成已搭话而锁两分钟）。
            if proactive_ambient:
                self._finish_ambient_claim(event, delivered=False)
            return
        voice_request = self.reply_engine.consume_voice_request(conversation_id)
        consume_reply_voice_choice = getattr(
            self.reply_engine,
            "consume_reply_voice_choice",
            None,
        )
        autonomous_voice_selected = bool(
            consume_reply_voice_choice(conversation_id)
            if callable(consume_reply_voice_choice)
            else False
        )
        if voice_request is not None:
            voice_request = stabilize_explicit_voice_request(
                plain_text,
                voice_request,
                max_chars=int(self.config.voice_max_chars),
            )
            voice_request = sanitize_voice_request(
                voice_request,
                max_chars=int(self.config.voice_max_chars),
            )
            if voice_request.mode == "speech" and not voice_request.text:
                # 只有动作/思考、没有可朗读正文时，宁可回普通文本也不把空内容送进 TTS。
                voice_request = None
        if voice_request is None and bool(self.config.voice_tts_enabled):
            policy = load_voice_behavior()
            profile = self.reply_engine.profile_for(profile_id)
            guarded_request = build_explicit_voice_fallback(
                plain_text,
                reply_text,
                max_chars=int(self.config.voice_max_chars),
            )
            if (
                guarded_request is not None
                and bool(policy.get("explicit_delivery_guard_enabled", True))
                and (
                    event.get("message_type") != "group"
                    or bool(self.config.voice_group_enabled)
                )
                and _server.evaluate_voice_request(
                    conversation_id,
                    profile,
                    guarded_request.reason,
                    policy,
                ).allowed
            ):
                voice_request = guarded_request
            if voice_request is None and autonomous_voice_selected:
                autonomous_request = build_autonomous_voice_fallback(
                    plain_text,
                    reply_text,
                    max_chars=int(self.config.voice_max_chars),
                    reason="voice_reply" if voice_transcript is not None else "autonomous",
                )
                if (
                    autonomous_request is not None
                    and (
                        event.get("message_type") != "group"
                        or bool(self.config.voice_group_enabled)
                    )
                    and _server.evaluate_voice_request(
                        conversation_id,
                        profile,
                        autonomous_request.reason,
                        policy,
                    ).allowed
                ):
                    voice_request = autonomous_request
        # 点歌只允许上面的固定会话入口；模型工具和旧请求不能绕过歌单确认。
        if voice_request is not None and voice_request.mode != "speech":
            voice_request = None
        if voice_request is not None and not _server.is_event_modality_allowed(event, "voice"):
            # 保留本轮文字回复，但不进入 TTS，避免未授权用户消耗语音服务资源。
            LOGGER.info("语音白名单拒绝 TTS：user=%s group=%s", event.get("user_id"), event.get("group_id"))
            voice_request = None
        consume_call = getattr(self.reply_engine, "consume_call_request", None)
        call_request = consume_call(conversation_id) if callable(consume_call) else None
        if call_request is not None and not _server.is_event_modality_allowed(event, "voice"):
            LOGGER.info("语音白名单拒绝通话邀请：user=%s group=%s", event.get("user_id"), event.get("group_id"))
            call_request = None
        # 模型在对话中因情绪自主决定要戳当前对话者，这里取出后在回复发送成功时执行。
        consume_poke = getattr(self.reply_engine, "consume_poke_request", None)
        poke_requested = consume_poke(conversation_id) if callable(consume_poke) else False
        spoken_text = ""
        voice_streamed = False
        delivered_text = ""
        if call_request is not None:
            policy = load_voice_behavior()
            session = self.voice_calls.create(
                conversation_id,
                call_request.topic,
                int(policy["call_expiry_minutes"]),
                int(policy["call_max_minutes"]),
            )
            call_url = f"{str(policy['call_base_url']).rstrip('/')}/voice-call?token={session.token}"
            topic_text = f"想继续聊聊“{call_request.topic}”。" if call_request.topic else "想和你继续说说话。"
            outgoing = [
                OutgoingMessage(
                    "text",
                    f"{topic_text}点这里接通语音：{call_url}\n邀请 {policy['call_expiry_minutes']} 分钟内有效。",
                )
            ]
        elif voice_request is not None:
            spoken_text = voice_request.text
            delivered_text = await self._send_streamed_speech_reply(
                websocket,
                event,
                conversation_id,
                voice_request,
                delivery_deadline=budget.delivery_deadline if budget is not None else None,
            )
            outgoing = []
            voice_streamed = True
        else:
            profile = self.reply_engine.profile_for(profile_id)
            emotion_label = self.reply_engine.consume_emotion_label(conversation_id)
            outgoing = build_outgoing_messages(
                reply_text,
                plain_text,
                self.stickers,
                self.config,
                profile,
                emotion_label=emotion_label,
            )
        delivery_model_type = (
            "voice"
            if voice_transcript is not None or voice_request is not None or voice_streamed
            else "vision"
            if has_current_visual or getattr(tool_context, "visual_data", None)
            else "chat"
        )
        delivery_model_name = self._delivery_model_name(delivery_model_type)
        last_choice = getattr(self.stickers, "last_choice", None)
        # Emoji-only choices produce plain text segments but still represent a
        # sticker event, so they must engage the cooldown bookkeeping.
        light_emoji_sent = bool(
            last_choice
            and last_choice.emoji_text
            and not last_choice.face_id
            and not last_choice.file_url
        )
        sent_sticker = (
            any(message.kind in {"image", "sticker", "face"} for message in outgoing)
            or light_emoji_sent
        )
        if not voice_streamed:
            delivery_options = {"delivery_deadline": budget.delivery_deadline} if budget is not None else {}
            delivered_text = await self.send_reply(
                websocket,
                event,
                outgoing,
                fallback_text=spoken_text or None,
                model_type=delivery_model_type,
                model_name=delivery_model_name,
                **delivery_options,
            )
        record_media_turn()
        if (voice_streamed or outgoing) and not delivered_text:
            self._record_reply_failure(
                event,
                turn_id=turn_id,
                conversation_id=conversation_id,
                user_text=model_input_text,
                model_reply=reply_text,
                reason="OneBot 未确认消息发送成功",
                tool_context=tool_context,
                reply_focus=group_reply_focus,
                quoted_message_id=quoted_message_id,
                model_type=delivery_model_type,
                model_name=delivery_model_name,
            )
            if self.cognition_shadow is not None:
                self.cognition_shadow.record_live_outcome(
                    turn_id,
                    reply_text=reply_text,
                    delivered_text="",
                    voice_mode=getattr(voice_request, "mode", "") if voice_request else "",
                )
            if proactive_ambient:
                self._finish_ambient_claim(event, delivered=False)
            return
        if isinstance(delivered_text, _PartialDelivery):
            sent_sticker = False
        elif delivered_text:
            self._mark_pending_group_visual_consumed(
                event, attributed_images, legacy_pending_visual, tracked_images
            )
        if proactive_ambient:
            # 主回复已确认发出：这时才把主动搭话的冷却时间落账。
            self._finish_ambient_claim(event, delivered=True)
        self._mark_smart_group_reply(event, conversation_id, plain_text)
        self._remember_group_reply_key(event, conversation_id, plain_text)
        # 主回复已发出，再把本轮自然语言 HD2 工具产出的情报（图片/文本卡片）发出。
        await self._send_pending_hd2_nl(
            websocket,
            event,
            conversation_id,
            delivery_deadline=budget.delivery_deadline if budget is not None else None,
        )
        if poke_requested and event.get("message_type") == "group":
            # 回复已成功发出，再执行模型自主决定的戳一戳；戳的是当前对话者。
            try:
                await self._send_group_poke(
                    websocket, event.get("group_id"), event.get("user_id")
                )
            except Exception as exc:
                LOGGER.warning(
                    "对话中主动戳人失败 user=%s group=%s: %s",
                    event.get("user_id"),
                    event.get("group_id"),
                    exc,
                )
        if strategy_limits is not None:
            # 只在真正把消息发出去之后才计数，失败/空回复不消耗配额。
            record_reply(
                scope="group" if event.get("message_type") == "group" else "private",
                user_id=str(event.get("user_id") or ""),
                group_id=str(event.get("group_id") or ""),
            )
        recorded_reply = delivered_text
        if self.cognition_shadow is not None:
            self.cognition_shadow.record_live_outcome(
                turn_id,
                reply_text=reply_text,
                delivered_text=recorded_reply,
                voice_mode=getattr(voice_request, "mode", "") if voice_request else "",
            )
        self.reply_engine.record_bot_reply(
            conversation_id,
            recorded_reply,
            sent_sticker,
            profile_id=profile_id,
        )
        self._log_reply_event(
            event,
            conversation_id=conversation_id,
            user_text=plain_text,
            model_reply=reply_text,
            delivered_reply=recorded_reply,
            voice_mode=getattr(voice_request, "mode", "") if voice_request else "",
            material_read_level=str(getattr(tool_context, "read_level", "") or ""),
            reply_focus_source=str(getattr(group_reply_focus, "source", "") or ""),
            reply_focus_text=str(getattr(group_reply_focus, "focus_text", "") or ""),
            quoted_message_id=quoted_message_id,
        )
        if self.insights is not None:
            # submit 只创建一个后台持久化任务；SQLite、向量模型和 DeepSeek
            # 都在独立 worker 中执行，不延长本轮 QQ 回复耗时。
            self.insights.submit_evaluation(
                EvaluationSample(
                    turn_id=turn_id,
                    conversation_id=conversation_id,
                    group_id=str(event.get("group_id") or ""),
                    question=model_input_text,
                    answer=reply_text,
                    context=context_from_tool_context(tool_context),
                    model_type=delivery_model_type,
                    model_name=delivery_model_name,
                )
            )

    async def _analyze_cached_images(
        self, images: list[CachedImage], question: str, quoted: bool, deadline: float | None
    ) -> ToolAnalysisResult:
        targets = _image_numbers(question, len(images)) or ({1} if len(images) == 1 else set())
        origins = []
        results = []
        for number, cached in enumerate(images, 1):
            result = cached.result
            origin = replace(cached.origin, origin="quoted" if quoted else "same_sender_recent", label=f"图{number}")
            if result is not None:
                fresh = None
                if number in targets and result.visual_data:
                    image_deadline = deadline
                    if deadline is not None:
                        image_deadline = min(
                            deadline, asyncio.get_running_loop().time()
                            + getattr(self.config, "toolbox_vision_image_budget_seconds", 45.0)
                        )
                    with contextlib.suppress(TimeoutError):
                        async with reply_phase(image_deadline):
                            fresh = await self.tools.analyze_visual_followup(result, question, deadline=image_deadline)
                if fresh is not None and fresh.visual_status in {"verified", "ocr_only", "metadata_only"}:
                    result = fresh
                    origin = replace(origin, evidence_level=fresh.visual_status,
                                     status="metadata_only" if fresh.visual_status == "metadata_only" else "analyzed")
                else:
                    result = replace(
                        result,
                        limitations=[*result.limitations, "只使用先前保存的分析，未重新读取这张图片。"],
                    )
            else:
                origin = replace(origin, evidence_level="none", status="unavailable")
            origins.append(origin)
            results.append(result)
        first = next(result for result in results if result is not None)
        levels = {origin.evidence_level for origin in origins}
        return replace(
            first,
            findings=[text for result in results if result is not None for text in result.findings],
            visual_status="partial" if len(levels) > 1 else next(iter(levels)),
            read_level=first.read_level if len(levels) == 1 else "partial_content",
            image_origins=origins,
            image_results=results,
            full_text_requested=any(result and result.full_text_requested for result in results),
        )

    async def _ensure_quoted_sender_id(
        self,
        websocket: Any,
        event: dict[str, Any],
        *,
        deadline: float | None = None,
    ) -> str | None:
        """在触发判断前确定被引用消息的发送者 QQ。

        优先使用 NapCat 顶层附带的 reply 对象；若缺失则用 reply 段里的消息
        ID 调 get_msg 拉取，并把 sender 回填到 event["reply"]，让后续判断函数
        读到确定值。任何失败都返回 None，绝不根据 ID 猜测。
        """
        message_id = referenced_message_id(event)
        bot_qq = getattr(getattr(self, "config", None), "bot_qq", None)
        existing = event.get("reply")
        if isinstance(existing, dict):
            if _quoted_payload_matches(event, message_id, existing, bot_qq):
                sender = existing.get("sender")
                if isinstance(sender, dict) and sender.get("user_id") not in (None, ""):
                    return str(sender.get("user_id"))
            else:
                event.pop("reply")
                existing = None

        if not message_id:
            return None
        request_id = int(message_id) if str(message_id).isdigit() else message_id
        try:
            async with reply_phase(deadline):
                result = await self.call_action_and_wait(
                    websocket,
                    "get_msg",
                    {"message_id": request_id},
                    3.0,
                )
        except Exception:
            LOGGER.debug("get_msg 拉取被引用消息失败", exc_info=True)
            return None
        data = _quoted_response_data(event, message_id, result, bot_qq)
        if data is None:
            return None
        sender = data.get("sender")
        if not isinstance(sender, dict) or sender.get("user_id") in (None, ""):
            return None
        # 回填 event["reply"]，让现有 _quoted_sender_is_bot 逻辑复用确定值。
        reply_obj = dict(existing) if isinstance(existing, dict) else {}
        reply_obj["sender"] = sender
        reply_obj["message_id"] = message_id
        for key in ("message_type", "group_id", "self_id", "peer_id", "target_id", "time"):
            if key in data:
                reply_obj[key] = data[key]
        if data.get("message") is not None:
            reply_obj["message"] = data.get("message")
        event["reply"] = reply_obj
        return str(sender.get("user_id"))

    async def _maybe_ambient_group_reply(
        self,
        event: dict[str, Any],
        plain_text: str,
    ) -> bool:
        """普通群聊里由模型按内容判断是否主动搭话，带冷却；只对有真实文字的普通消息生效。

        冷却只在**真正发出**后记账（见 ``_finish_ambient_claim``）：通过模型门后若被
        去重/回复策略/发送失败拦下，不会白白吃掉两分钟的搭话机会。
        """
        if not getattr(self.config, "group_ambient_reply_enabled", True):
            return False
        if event.get("message_type") != "group":
            return False
        # 引用回复、戳一戳、@别人都有各自的处理路径，不走随机搭话。
        if _has_reply_segment(event) or event.get("_atri_poke_event"):
            return False
        _, at_other = _at_segment_targets(event, self.config.bot_qq)
        if at_other:
            return False
        # 纯图片/表情等占位消息不搭话，必须有真实文字。
        if not _strip_placeholder_text(str(plain_text or "")):
            return False
        group_id = str(event.get("group_id") or "")
        if not group_id:
            return False
        # 「仅 @ 回复」的群永远不会接普通消息：提前返回，避免每条普通消息都白跑一次
        # 模型判定（该判定之后必然被回复策略拦掉）。策略文件损坏时按"不跳过"处理，
        # 绝不能因为读策略失败而打断消息处理。
        try:
            requires_mention = object_requires_mention(
                scope="group",
                user_id=str(event.get("user_id") or ""),
                group_id=group_id,
            )
        except Exception:  # noqa: BLE001
            LOGGER.debug("主动搭话读取群模式失败，按未要求 @ 处理", exc_info=True)
            requires_mention = False
        if requires_mention:
            return False
        now = time.time()
        cooldown = max(
            0,
            int(getattr(self.config, "group_ambient_reply_cooldown_seconds", 300)),
        )
        if now - float(self._last_ambient_group_reply_at.get(group_id, 0.0)) < cooldown:
            return False
        not_before = self._ambient_not_before_store()
        if now < float(not_before.get(group_id, 0.0)):
            # 本群已有一次搭话正在判定或生成（或上次失败后的退避期未到）：让开。
            # 检查与占位之间没有 await，是原子的；两条不同成员的消息并发时
            # 只有一条能进入模型判定。
            return False
        # 先认领、再等模型。旧实现把占位放在模型判定之后，跨成员并发时挡不住双发。
        not_before[group_id] = now + _AMBIENT_CLAIM_TTL_SECONDS
        # 不再随机掷骰子：交给模型结合聊天内容判断这句话值不值得接。
        # 传入近期群聊上下文，让模型能分辨这条消息是不是别人之间的对话。
        group_context = self._format_ambient_group_context(event)
        if not await self._llm_ambient_gate_should_reply(
            plain_text,
            group_context,
            speaker_name=_nickname(event) or "",
        ):
            # 模型说不接：立刻释放认领，下一条消息可以马上再判定（不占冷却）。
            self._ambient_not_before_store().pop(group_id, None)
            return False
        return True

    def _ambient_not_before_store(self) -> dict[str, float]:
        """每个群「下次允许做主动搭话判定」的时间点；单进程事件循环内共享，无需加锁。"""
        store = getattr(self, "_ambient_group_not_before", None)
        if not isinstance(store, dict):
            store = {}
            self._ambient_group_not_before = store
        return store

    def _finish_ambient_claim(self, event: dict[str, Any], *, delivered: bool) -> None:
        """结束一次主动搭话的认领：真正发出才记冷却，没发出则只做短暂退避。

        ``delivered=True``：本轮确实发给了群，记下 120 秒冷却；
        ``delivered=False``：被策略/去重拦下、生成失败或发送失败——不记冷却，
        只让本群退避 ``_AMBIENT_RETRY_BACKOFF_SECONDS``，避免下一条消息立刻
        再烧一次模型判定，同时不把整段冷却白白吃掉。
        """
        group_id = str(event.get("group_id") or "")
        if not group_id:
            return
        store = self._ambient_not_before_store()
        if delivered:
            store.pop(group_id, None)
            self._last_ambient_group_reply_at[group_id] = time.time()
        else:
            store[group_id] = time.time() + _AMBIENT_RETRY_BACKOFF_SECONDS

    def _format_ambient_group_context(
        self,
        event: dict[str, Any],
        limit: int = 8,
    ) -> str:
        """格式化近期群聊记录（带说话人昵称），供接话判断理解对话对象。

        当前消息在后续流程才写入历史，因此这里取到的都是它之前的记录，
        无需排除当前消息。任何读取失败都返回空串，退化为只看单条文本。
        """
        group_id = str(event.get("group_id") or "")
        if not group_id:
            return ""
        try:
            entries = self.reply_engine.memory.recent_history(
                f"group:{group_id}", limit=limit
            )
        except Exception:
            LOGGER.debug("读取近期群聊上下文失败", exc_info=True)
            return ""
        lines: list[str] = []
        current_now = time.time()
        for entry in entries:
            text = str(entry.get("text") or "").strip()
            if not text:
                continue
            if entry.get("role") == "assistant":
                speaker = "亚托莉"
            else:
                # 同样用 QQ 号身份锚点，保证接话门也能分清说话人。
                speaker = _group_speaker_label(
                    entry.get("nickname"), entry.get("actor_id")
                )
            label = relative_time_label(entry.get("at"), current_now)
            prefix = f"[{label}] " if label else ""
            lines.append(f"{prefix}{speaker}: {text[:120]}")
        return "\n".join(lines)

    async def _llm_ambient_gate_should_reply(
        self,
        plain_text: str,
        group_context: str = "",
        speaker_name: str = "",
    ) -> bool:
        """调用模型判断当前这条群消息是否值得接话。

        走一次很轻的 chat 调用（只要求回答“接/不接”，max_tokens 极小）。
        若有近期群聊记录则一并提供，帮助模型判断这条消息是不是别人之间的
        对话；当前消息也带上发言人昵称，便于模型分辨这句话是谁说的。
        任何网络、模型或解析异常都保守返回 False（默认不接），只记日志，
        绝不让接话判断的故障影响主消息链路。
        """
        try:
            import httpx

            from ...prompting import load_prompt

            system_prompt = load_prompt("ambient_gate")
            new_message = str(plain_text or "")[:500]
            speaker = str(speaker_name or "").strip()
            if speaker:
                new_message = f"{speaker}：{new_message}"
            if group_context:
                user_content = (
                    "近期群聊记录：\n"
                    f"{group_context}\n\n"
                    "现在收到的新消息（没有艾特你）：\n"
                    f"{new_message}"
                )
            else:
                user_content = new_message
            payload = {
                "model": self.config.openai_model,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_content},
                ],
                "max_tokens": 10,
                "temperature": 0.2,
            }
            headers = {"Authorization": f"Bearer {self.config.openai_api_key}"}
            url = f"{self.config.openai_base_url}/chat/completions"
            async with httpx.AsyncClient(
                timeout=float(getattr(self.config, "chat_request_timeout_seconds", 25.0)),
            ) as client:
                response = await client.post(url, headers=headers, json=payload)
                response.raise_for_status()
                data = response.json()
            content = str(
                data["choices"][0].get("message", {}).get("content") or ""
            ).strip()
            # 明确“不接”优先；否则只要结论里含“接”即视为接话。
            if "不接" in content:
                return False
            return "接" in content
        except Exception:
            LOGGER.exception("接话判断模型调用失败，默认不接话")
            return False

    async def _send_pending_hd2_nl(
        self,
        websocket: Any,
        event: dict[str, Any],
        conversation_id: str,
        *,
        delivery_deadline: float | None = None,
    ) -> None:
        """发送本轮自然语言 HD2 工具暂存的情报；无待发内容则直接返回。

        best-effort：发送失败只记日志，不影响已成功的主回复，也不向上抛出。
        """
        intel = self._pending_hd2_nl.pop(conversation_id, None)
        if not intel:
            return
        try:
            # 与斜杠守卫一致：不引用、不 @、不打拟人停顿，情报返图直接发出。
            image_ids: list[str] = []
            await self.send_reply(
                websocket,
                event,
                intel,
                first_delay=False,
                group_quote=False,
                collect_ids=image_ids,
                delivery_deadline=delivery_deadline,
            )
            # 记下实际发出的 message_id：下一轮用户引用这张图时能精确认出来。
            _record_hd2_msg_ids(self, conversation_id, image_ids)
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("[HD2] 自然语言情报发送失败：%s", exc)

    def _evaluate_reply_strategy(
        self,
        event: dict[str, Any],
        *,
        profile_id: str,
        plain_text: str,
        is_owner: bool,
        is_continuation: bool,
    ) -> ReplyDecision:
        """读取好感度/群活跃度后交给回复策略判定。

        策略文件由 WebUI 写入；策略未启用、或记忆层读不到数据时一律放行，
        保证"策略坏了也不会让亚托莉突然不理人"。
        """

        policy = load_reply_strategy()
        if not policy.get("enabled"):
            return ReplyDecision(True, "策略未启用", {})
        scope = "group" if event.get("message_type") == "group" else "private"
        group_id = str(event.get("group_id") or "") if scope == "group" else ""
        user_id = str(event.get("user_id") or "")
        affection: float | None = None
        activity: float | None = None
        active_days: float | None = None
        message_count: int | None = None
        memory = getattr(self.reply_engine, "memory", None)
        now = time.time()
        try:
            if memory is not None:
                user_state = memory.proactive_state(profile_id, is_owner)
                affection = float(user_state.get("affection_score") or 0.0)
                message_count = int(user_state.get("message_count") or 0)
                last_user_at = float(user_state.get("last_user_at") or 0.0)
                if scope == "private" and last_user_at:
                    active_days = max(0.0, (now - last_user_at) / 86400.0)
                if scope == "group":
                    # 群门槛看群自己的活跃度/消息量/沉默天数，而不是某个成员的。
                    group_state = memory.proactive_state(f"group:{group_id}")
                    activity = float(group_state.get("group_activity_score") or 0.0)
                    message_count = int(group_state.get("message_count") or 0)
                    group_last_at = float(group_state.get("last_user_at") or 0.0)
                    if group_last_at:
                        active_days = max(0.0, (now - group_last_at) / 86400.0)
        except Exception as exc:  # 记忆读取失败只降级为"不作门槛判断"
            LOGGER.debug("回复策略读取记忆失败：%s", exc)
        return evaluate_reply(
            scope=scope,
            user_id=user_id,
            group_id=group_id,
            affection=affection,
            activity=activity,
            active_days=active_days,
            message_count=message_count,
            is_mention=is_bot_mentioned(event, self.config.bot_qq, plain_text),
            is_owner=is_owner,
            is_continuation=is_continuation,
            policy=policy,
            now=now,
        )

    def _reply_strategy_system_prompt(
        self, strategy_limits: dict[str, Any] | None
    ) -> str | None:
        """把对象策略里的长度要求转成一条系统提示。

        已回退：不再把「总长 X 字 / 最多 Y 条」作为**死命令**注入系统提示词——那会
        与人设的长回复风格冲突，导致内容偏移、截断、甚至把工具调用 JSON 当正文发出。
        长度与详略交给人格系统提示词 + 模型的"约 N 字"软引导，投递层再用拆分上限兜底。
        """

        return None


