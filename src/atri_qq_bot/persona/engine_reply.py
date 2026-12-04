from __future__ import annotations

import random
from typing import Any

from ..group_reply_focus import GroupReplyFocus
from ..iteration import judge_correction
from ..voice import (
    detect_explicit_delivery_intent,
    evaluate_reply_voice_choice,
    load_voice_behavior,
)
from .input_helpers import (
    ChatRequestBudget,
    _is_owner_id,
    _parse_affection_set_value,
    _user_id_from_profile_id,
    new_chat_deadline,
)
from .prompt_rules import (
    COMFORT_REPAIR_PROMPT,
    REWRITE_PROMPT,
    TIRED_KEYWORDS,
    _has_current_visual_context,
    _visual_fail_safe_context,
)
from .reply_fallbacks import (
    _looks_incomplete_reply,
    _needs_hard_reality_repair,
    _needs_history_grounding_review,
    _persona_repair_fallback,
    _persona_violations,
    _repair_incomplete_reply,
)
from .reply_rules import (
    _is_distress,
    _is_serious_only_message,
    _looks_like_history_dump,
    _needs_comfort_repair_mode,
    _requests_serious_mode,
    _rewrite_instruction,
    _strip_time_conflict_parts,
    _time_conflict_terms,
    _time_guard_prompt,
    _time_period_fallback,
)


class EngineReplyMixin:
    async def reply(
        self,
        conversation_id: str,
        user_text: str,
        nickname: str | None = None,
        profile_id: str | None = None,
        observed: bool = False,
        tool_context: Any | None = None,
        reply_focus: GroupReplyFocus | None = None,
        extra_system: str | None = None,
        hd2_nl_allowed: bool = False,
        turn_deadline: float | None = None,
        visual_question: str | None = None,
    ) -> str:
        # 主流程遵循“清洗输入 -> 记录记忆 -> 确定性分支/安全兜底
        # -> 组织模型上下文 -> 校验输出”，便于定位每个阶段的责任。
        self._pending_voice_requests.pop(conversation_id, None)
        self._pending_reply_voice_choices.pop(conversation_id, None)
        self._pending_call_requests.pop(conversation_id, None)
        self._pending_poke_requests.pop(conversation_id, None)
        self._pending_reply_failures.pop(conversation_id, None)
        # WebUI 的回复策略（按对象/好感度设定的长度要求）经这里注入，和其它
        # 系统提示合并后一起交给模型，不改变既有的修复/检索分支。
        strategy_system = str(extra_system or "").strip() or None
        clean_text = user_text.strip()
        if not clean_text:
            clean_text = "（用户发来了一条空消息）"

        profile_id = profile_id or conversation_id
        serious_requested = _requests_serious_mode(clean_text)
        if serious_requested:
            self._activate_serious_mode(conversation_id, profile_id)
        actor_id = _user_id_from_profile_id(profile_id)
        is_owner = _is_owner_id(actor_id, self.config.owner_qqs)
        command_reply = self._handle_affection_command(profile_id, clean_text, is_owner)
        if command_reply:
            self._remember(
                conversation_id, clean_text, command_reply, nickname, actor_id=actor_id
            )
            return command_reply

        if not observed:
            self.memory.observe_user(profile_id, clean_text, nickname=nickname, is_owner=is_owner)
            if profile_id != conversation_id:
                self.memory.observe_user(
                    conversation_id,
                    clean_text,
                    nickname=nickname,
                    is_owner=is_owner,
                )
        profile = self.memory.profile(profile_id)
        context_profile = (
            self.memory.profile(conversation_id) if profile_id != conversation_id else None
        )

        if serious_requested and _is_serious_only_message(clean_text):
            serious_reply = "收到，我切回正常中文。抽象梗先收着，后面先按当前话题认真说。"
            self._remember(
                conversation_id, clean_text, serious_reply, nickname, actor_id=actor_id
            )
            return serious_reply

        iteration_decision = judge_correction(clean_text)
        if iteration_decision:
            self.memory.record_iteration_decision(
                profile_id,
                clean_text,
                iteration_decision.action,
                iteration_decision.reason,
            )
            if profile_id != conversation_id:
                self.memory.record_iteration_decision(
                    conversation_id,
                    clean_text,
                    iteration_decision.action,
                    iteration_decision.reason,
                )

        repair_mode = _needs_comfort_repair_mode(clean_text, iteration_decision)
        if repair_mode:
            self._activate_serious_mode(conversation_id, profile_id)

        visual_fail_safe_context = _visual_fail_safe_context(
            tool_context, clean_text if visual_question is None else visual_question,
        )
        if visual_fail_safe_context is not None:
            self._register_reply_failure(
                conversation_id,
                "视觉材料未取得足够可靠的识别结果",
            )
            self._remember_user_context(
                conversation_id, clean_text, nickname, actor_id=actor_id
            )
            # 2026-11-07 改动：视觉失败不再静默。
            # 旧逻辑 `return ""` 会让用户侧完全收不到回应（用户反馈「看不到图片」，
            # 日志里只有 ERROR ... 已保持用户侧静默）。现在给一句降级话术：
            # 承认图片没读清、请对方用文字说，保持亚托莉语气，不编造画面内容。
            fallback = ""
            getter = getattr(visual_fail_safe_context, "visual_failure_reply", None)
            if callable(getter):
                try:
                    fallback = str(getter() or "").strip()
                except Exception:  # noqa: BLE001
                    fallback = ""
            if not fallback:
                fallback = random.choice(
                    (
                        "唔……这张图我这边没看清。你用文字跟我说说是什么吧？",
                        "图我收到了，但好像没加载出来。直接告诉我图里是什么？",
                        "这张我读不出来……高性能机器人也有看不清的时候啦。你打字说说？",
                    )
                )
            return fallback

        if self.config.ai_enabled:
            try:
                # 本轮所有串行子调用（主生成、历史审校、现实/证据修复、重写）
                # 共享同一个单调截止时刻，避免每个调用都按完整预算发起，
                # 模型一慢就层层累积成 ReadTimeout。
                chat_deadline = new_chat_deadline(self.config, turn_deadline)
                request_options = (
                    {"request_budget": ChatRequestBudget(chat_deadline)}
                    if turn_deadline is not None
                    else {}
                )
                voice_policy = load_voice_behavior()
                voice_profile = (
                    context_profile
                    if conversation_id.startswith("group:") and context_profile
                    else profile
                )
                voice_choice = evaluate_reply_voice_choice(
                    conversation_id,
                    voice_profile,
                    voice_policy,
                    explicit_request=detect_explicit_delivery_intent(clean_text) is not None,
                    replying_to_voice=bool(
                        getattr(tool_context, "prefer_voice_reply", False)
                    ),
                    emotional_context=(
                        _is_distress(clean_text)
                        or any(word in clean_text for word in TIRED_KEYWORDS)
                    ),
                )
                allow_reply_voice = (
                    bool(getattr(self.config, "voice_tts_enabled", False))
                    and (
                        not conversation_id.startswith("group:")
                        or bool(getattr(self.config, "voice_group_enabled", False))
                    )
                    and voice_choice.allowed
                )
                self._pending_reply_voice_choices[conversation_id] = allow_reply_voice
                api_reply = await self._reply_with_guarded_api(
                    conversation_id,
                    clean_text,
                    nickname,
                    extra_system="\n\n".join(
                        part
                        for part in (
                            strategy_system,
                            COMFORT_REPAIR_PROMPT if repair_mode else None,
                        )
                        if part
                    )
                    or None,
                    profile_id=profile_id,
                    profile=profile,
                    context_profile=context_profile,
                    iteration_decision=iteration_decision,
                    tool_context=tool_context,
                    reply_focus=reply_focus,
                    allow_reply_voice=allow_reply_voice,
                    chat_deadline=chat_deadline,
                    hd2_nl_allowed=hd2_nl_allowed,
                    **request_options,
                )
                human_pipeline = bool(
                    getattr(self.config, "human_reply_pipeline_enabled", True)
                )
                repeat_like = self._repeats_recent_reply(
                    conversation_id, clean_text, api_reply
                ) or _looks_like_history_dump(api_reply)
                if repeat_like and conversation_id not in self._pending_voice_requests:
                    repeat_prompt = (
                        "你上一条候选回复把之前已经发过的回复原样复述或拼接了。"
                        "现在只回应本轮最新消息，保留当前话题和亚托莉口吻；"
                        "不要重复旧回复里的句子、例子或结论，也不要解释重写过程。\n\n"
                        f"本轮最新消息：{clean_text}\n"
                        f"待重写：{api_reply}"
                    )
                    # 重写失败（超时、连续乱码）不能吞掉已经拿到的回复：
                    # 老版本只有一次调用，失败就发不出去；这里必须降级到裁剪。
                    try:
                        rewritten = await self._reply_with_guarded_api(
                            conversation_id,
                            clean_text,
                            nickname,
                            extra_system="\n\n".join(
                                part for part in (strategy_system, repeat_prompt) if part
                            ),
                            profile_id=profile_id,
                            profile=profile,
                            context_profile=context_profile,
                            iteration_decision=iteration_decision,
                            tool_context=tool_context,
                            reply_focus=reply_focus,
                            allow_reply_voice=False,
                            chat_deadline=chat_deadline,
                            hd2_nl_allowed=hd2_nl_allowed,
                            **request_options,
                        )
                    except Exception:  # noqa: BLE001
                        rewritten = ""
                    if (
                        rewritten
                        and not self._repeats_recent_reply(
                            conversation_id, clean_text, rewritten
                        )
                        and not _looks_like_history_dump(rewritten)
                    ):
                        api_reply = rewritten
                    else:
                        trimmed = self._drop_repeated_reply_parts(
                            conversation_id, api_reply
                        )
                        if (
                            trimmed
                            and not self._repeats_recent_reply(
                                conversation_id, clean_text, trimmed
                            )
                            and not _looks_like_history_dump(trimmed)
                        ):
                            api_reply = trimmed
                        else:
                            api_reply = (
                                "收到。"
                                if conversation_id.startswith("group:")
                                else "嗯，我在听。"
                            )
                time_terms = _time_conflict_terms(api_reply)
                if time_terms and conversation_id not in self._pending_voice_requests:
                    # 小模型会把“早安”直接当成当前是早晨；这里做确定性兜底，
                    # 不能只靠提示词。先让它按真实时刻重写，仍不合格就删掉
                    # 出错的那几句，最差退回一句和当前时段一致的问候。
                    time_prompt = (
                        _time_guard_prompt()
                        + "\n\n候选回复把当前时段判断错了。请按上面的真实时刻重写，"
                        "只回应当前这条消息，不要解释重写过程。"
                        f"\n\n待重写：{api_reply}"
                    )
                    try:
                        repaired = await self._reply_with_guarded_api(
                            conversation_id,
                            clean_text,
                            nickname,
                            extra_system="\n\n".join(
                                part for part in (strategy_system, time_prompt) if part
                            ),
                            profile_id=profile_id,
                            profile=profile,
                            context_profile=context_profile,
                            iteration_decision=iteration_decision,
                            tool_context=tool_context,
                            reply_focus=reply_focus,
                            allow_reply_voice=False,
                            chat_deadline=chat_deadline,
                            hd2_nl_allowed=hd2_nl_allowed,
                            **request_options,
                        )
                    except Exception:  # noqa: BLE001
                        repaired = ""
                    if repaired and not _time_conflict_terms(repaired):
                        api_reply = repaired
                    else:
                        trimmed_time = _strip_time_conflict_parts(api_reply)
                        if len(trimmed_time) >= 6 and not _time_conflict_terms(
                            trimmed_time
                        ):
                            api_reply = trimmed_time
                        else:
                            api_reply = _time_period_fallback()
                recent_messages = (
                    self._recent_conversation_messages(
                        conversation_id,
                        current_user_text=clean_text,
                    )
                    if human_pipeline
                    else []
                )
                if (
                    human_pipeline
                    and not _has_current_visual_context(tool_context)
                    and recent_messages
                    and _needs_history_grounding_review(api_reply)
                    and conversation_id not in self._pending_voice_requests
                ):
                    reviewed_reply = await self._review_history_grounding(
                        clean_text,
                        api_reply,
                        recent_messages,
                        chat_deadline=chat_deadline,
                        **request_options,
                    )
                    if reviewed_reply:
                        api_reply = reviewed_reply
                if (
                    human_pipeline
                    and _needs_hard_reality_repair(api_reply)
                    and conversation_id not in self._pending_voice_requests
                ):
                    reality_prompt = (
                        "上一条候选回复把没有经过工具确认的现实动作、环境或实时状态"
                        "说成了已经发生的事实。请自然重写：保留对用户当前话题的回应，"
                        "但不要假装自己拿过物品、观察过现实环境或知道当前天气。"
                        "需要实时信息时应调用可用工具；本轮不需要实时信息时就删掉该断言。"
                        "不要解释内部检查过程，只输出最终回复。\n\n"
                        f"待修正回复：{api_reply}"
                    )
                    reality_reply = await self._reply_with_guarded_api(
                        conversation_id,
                        clean_text,
                        nickname,
                        extra_system="\n\n".join(
                            part
                            for part in (
                                strategy_system,
                                COMFORT_REPAIR_PROMPT if repair_mode else None,
                                reality_prompt,
                            )
                            if part
                        ),
                        profile_id=profile_id,
                        profile=profile,
                        context_profile=context_profile,
                        iteration_decision=iteration_decision,
                        tool_context=tool_context,
                        reply_focus=reply_focus,
                        allow_reply_voice=False,
                        chat_deadline=chat_deadline,
                        **request_options,
                    )
                    if reality_reply and not _needs_hard_reality_repair(reality_reply):
                        api_reply = reality_reply
                    else:
                        raise RuntimeError("模型连续生成未经证实的现实断言")
                grounding_check = getattr(
                    tool_context,
                    "needs_grounding_repair",
                    None,
                )
                if (
                    human_pipeline
                    and callable(grounding_check)
                    and grounding_check(api_reply)
                    and conversation_id not in self._pending_voice_requests
                ):
                    grounding_prompt = (
                        "上一条候选回复超出了本轮工具实际读取到的材料范围。"
                        "请只依据工具上下文中明确可见的信息重新回复；"
                        "没有读到正文、画面或声音时，不得声称自己看过、听过或读过。"
                        "自然说明信息边界，然后继续回应用户真正关心的内容，"
                        "不要解释内部工具、审核或重写过程。\n\n"
                        f"待修正回复：{api_reply}"
                    )
                    grounded_reply = await self._reply_with_guarded_api(
                        conversation_id,
                        clean_text,
                        nickname,
                        extra_system="\n\n".join(
                            part
                            for part in (
                                strategy_system,
                                COMFORT_REPAIR_PROMPT if repair_mode else None,
                                grounding_prompt,
                            )
                            if part
                        ),
                        profile_id=profile_id,
                        profile=profile,
                        context_profile=context_profile,
                        iteration_decision=iteration_decision,
                        tool_context=tool_context,
                        reply_focus=reply_focus,
                        allow_reply_voice=False,
                        chat_deadline=chat_deadline,
                        **request_options,
                    )
                    if grounded_reply and not grounding_check(grounded_reply):
                        api_reply = grounded_reply
                    else:
                        raise RuntimeError("模型回复超出本轮工具证据范围")
                if not human_pipeline:
                    for _ in range(2):
                        if not self._needs_rewrite(conversation_id, clean_text, api_reply):
                            break
                        violations = _persona_violations(clean_text, api_reply)
                        rewrite_prompt = (
                            f"{REWRITE_PROMPT}\n\n"
                            f"{_rewrite_instruction(clean_text)}\n\n"
                            f"人设校验问题：{'; '.join(violations) if violations else '回复不够具体或有重复风险'}\n\n"
                            f"不合格回复：{api_reply}"
                        )
                        rewritten = await self._reply_with_guarded_api(
                            conversation_id,
                            clean_text,
                            nickname,
                            extra_system="\n\n".join(
                                part
                                for part in (
                                    strategy_system,
                                    COMFORT_REPAIR_PROMPT if repair_mode else None,
                                    rewrite_prompt,
                                )
                                if part
                            ),
                            profile_id=profile_id,
                            profile=profile,
                            context_profile=context_profile,
                            iteration_decision=iteration_decision,
                            tool_context=tool_context,
                            reply_focus=reply_focus,
                            allow_reply_voice=allow_reply_voice,
                            chat_deadline=chat_deadline,
                            **request_options,
                        )
                        if rewritten:
                            api_reply = rewritten
                    if self._needs_rewrite(conversation_id, clean_text, api_reply):
                        violations = _persona_violations(clean_text, api_reply)
                        reason = (
                            "；".join(violations)
                            if violations
                            else "未满足直答、情绪支持、去重或回复结构要求"
                        )
                        raise RuntimeError(f"模型连续 3 次未通过回复质量检查：{reason}")
                if _looks_incomplete_reply(api_reply):
                    repaired_reply = _repair_incomplete_reply(api_reply)
                    if not repaired_reply:
                        fallback_reply = _persona_repair_fallback(
                            clean_text,
                            api_reply,
                            serious_mode=self._serious_mode_active(conversation_id),
                            conversation_id=conversation_id,
                        )
                        repaired_reply = _repair_incomplete_reply(fallback_reply)
                    if repaired_reply:
                        api_reply = repaired_reply
                api_reply = self._finalize_reply(
                    conversation_id,
                    clean_text,
                    api_reply,
                    strict_quality=not human_pipeline,
                    nickname=nickname,
                )
                if api_reply:
                    self._remember(
                        conversation_id,
                        clean_text,
                        api_reply,
                        nickname,
                        actor_id=actor_id,
                    )
                    return api_reply
                raise RuntimeError("模型返回空消息")
            except Exception as exc:
                self._register_reply_failure(
                    conversation_id,
                    f"{type(exc).__name__}: {exc}",
                )
        else:
            self._register_reply_failure(conversation_id, "聊天模型当前未启用")
        self._remember_user_context(
            conversation_id, clean_text, nickname, actor_id=actor_id
        )
        return ""

    def _handle_affection_command(
        self,
        profile_id: str,
        text: str,
        is_owner: bool,
    ) -> str | None:
        lowered = text.strip().lower()
        if not lowered.startswith("/affection"):
            return None
        if not is_owner:
            return "这个指令只给主人用。哼，后台感觉这种东西不能随便给别人拨来拨去。"

        user_id = _user_id_from_profile_id(profile_id)
        target_id = f"private:{user_id}" if user_id is not None else profile_id
        parts = lowered.split()
        action = parts[1] if len(parts) >= 2 else "get"

        if action == "get":
            return self.memory.affection_summary(target_id, is_owner=True)
        if action == "reset":
            return self.memory.reset_affection(target_id, is_owner=True)
        if action == "set":
            value = _parse_affection_set_value(text)
            if value is None:
                return "给我一个能看懂的感觉值啦。比如偏低、普通、偏高，或者用你习惯的设置方式。"
            return self.memory.set_affection(target_id, value, is_owner=True)
        return "我看懂这是调整关系感觉的指令，但这个动作不认识。你可以用查询、调整或重置。"

