"""Optional local terminology hints for the ordinary OneBot reply path."""
from __future__ import annotations

import logging
import time
from dataclasses import replace
from typing import Any

from ...helldivers.core.chat_glossary import (
    GlossaryRuntime,
    GlossaryState,
    VerifiedQuote,
    continues_topic,
    format_glossary_hint,
    is_topic_only_followup,
)
from .glossary_topics import GlossaryTopics
from .helpers import _conversation_id

LOGGER = logging.getLogger("atri.onebot.glossary")


def _qq_id(value: Any) -> int | None:
    if type(value) is int:
        return value if value > 0 else None
    if isinstance(value, str) and len(value) <= 20 and value.isascii() and value.isdecimal():
        return int(value) or None
    return None


def glossary_mode_for(config: Any, event: dict[str, Any]) -> str:
    mode = getattr(config, "hd2_chat_glossary_mode", "off")
    if mode not in {"on", "shadow"}:
        return "off"
    account = _qq_id(getattr(config, "bot_qq", None))
    sender = _qq_id(event.get("user_id"))
    if account is None or sender is None:
        return "off"
    if event.get("self_id") not in (None, "") and _qq_id(event["self_id"]) != account:
        return "off"
    kind = event.get("message_type")
    if kind == "group":
        group = _qq_id(event.get("group_id"))
        allowed = group is not None and group in getattr(config, "hd2_chat_glossary_group_ids", ())
    else:
        allowed = kind == "private" and sender in getattr(config, "owner_qqs", ())
    return mode if allowed else "off"


def glossary_text(message: Any) -> str:
    if isinstance(message, str):
        # CQ strings may include inline media/attachment metadata. Only
        # segmented text is eligible when such markup is present.
        return "" if "[CQ:" in message.upper() else message.strip()
    if not isinstance(message, list):
        return ""
    parts = []
    for segment in message:
        if not isinstance(segment, dict) or segment.get("type") != "text":
            continue
        data = segment.get("data")
        text = data.get("text") if isinstance(data, dict) else None
        if isinstance(text, str) and text.strip() and "[CQ:" not in text.upper():
            parts.append(text.strip())
    return "\n".join(parts)


def verified_glossary_quote(
    config: Any, event: dict[str, Any], message_id: str, payload: dict[str, Any], message: Any
) -> str:
    # The existing OneBot resolver already rejects conflicting payloads; for
    # glossary use, require positive evidence of identity and conversation.
    if not message_id or not any(
        str(payload.get(key) or "") == message_id for key in ("message_id", "id")
    ):
        return ""
    kind = event.get("message_type")
    if kind == "group":
        group = _qq_id(event.get("group_id"))
        if not group or _qq_id(payload.get("group_id")) != group:
            return ""
    elif kind == "private":
        peer = _qq_id(event.get("user_id"))
        account = _qq_id(getattr(config, "bot_qq", None))
        sender_data = payload.get("sender")
        sender = _qq_id(sender_data.get("user_id")) if isinstance(sender_data, dict) else None
        target = _qq_id(payload.get("target_id"))
        matched_pair = account and peer and (sender, target) in {(account, peer), (peer, account)}
        if not peer or (_qq_id(payload.get("peer_id")) != peer and not matched_pair):
            return ""
    else:
        return ""
    return glossary_text(message)


def reset_glossary_topics(server: Any) -> None:
    """Detach previous topic state when runtime configuration is replaced."""
    if getattr(server, "_hd2_chat_glossary_topic_config", None) is not None:
        server._hd2_chat_glossary_topic_config = None
        server._hd2_chat_glossary_topic_mode = None
        server._hd2_chat_glossary_topics = None


def _topic_cache(server: Any, mode: str) -> GlossaryTopics | None:
    config = server.config
    if (
        getattr(server, "_hd2_chat_glossary_topic_config", None) is not config
        or getattr(server, "_hd2_chat_glossary_topic_mode", None) != mode
    ):
        server._hd2_chat_glossary_topic_config = config
        server._hd2_chat_glossary_topic_mode = mode
        server._hd2_chat_glossary_topics = (
            GlossaryTopics()
            if mode in {"shadow", "on"} and getattr(config, "hd2_chat_topic_memory", False)
            else None
        )
    return server._hd2_chat_glossary_topics


def glossary_prompt(server: Any, mode: str, event: dict[str, Any], text: str, quote: str) -> str:
    if mode not in {"shadow", "on"} or not text:
        return ""
    started = time.perf_counter()
    try:
        runtime = getattr(server, "_hd2_chat_glossary_runtime", None)
        if runtime is None:
            runtime = GlossaryRuntime()
            server._hd2_chat_glossary_runtime = runtime
        snapshot = runtime.get_snapshot()
        if snapshot is None:
            return ""
        evidence = VerifiedQuote(quote) if quote else None
        result = snapshot.resolve(text, quote=evidence)
        base_reason = result.reason
        topics = _topic_cache(server, mode)
        account = _qq_id(getattr(server.config, "bot_qq", None))
        sender = _qq_id(event.get("user_id"))
        if topics is not None and account is not None and sender is not None:
            key = (account, _conversation_id(event), sender)
            now = time.monotonic()
            if result.state == GlossaryState.CONFIRMED:
                if result.injected:
                    topics.remember(key, tuple(item.entity_id for item in result.injected), now)
            elif result.reason == "game_conflict":
                topics.discard(key)
            elif continues_topic(text) and (entity_ids := topics.get(key, now)):
                if result.candidates:
                    result = snapshot.resolve(text, quote=evidence, topic_entity_ids=entity_ids)
                elif (
                    result.reason == "no_match"
                    and len(entity_ids) == 1
                    and is_topic_only_followup(text)
                    and (candidate := snapshot.topic_candidate(entity_ids[0])) is not None
                ):
                    hint = format_glossary_hint((candidate,))
                    result = replace(
                        result,
                        state=GlossaryState.CONFIRMED,
                        confirmed=(candidate,),
                        injected=(candidate,) if hint else (),
                        prompt_hint=hint,
                        reason="topic_memory",
                    )
        if mode == "shadow":
            LOGGER.info(
                "hd2_glossary_shadow version=%s candidates=%s confirmed=%s "
                "rendered=%s reason=%s without_memory=%s elapsed_ms=%.3f",
                snapshot.data_version,
                tuple(item.entity_id for item in result.candidates),
                tuple(item.entity_id for item in result.confirmed),
                tuple(item.entity_id for item in result.injected),
                result.reason,
                base_reason,
                (time.perf_counter() - started) * 1000,
            )
    except Exception as exc:
        LOGGER.warning("hd2_glossary_unavailable error_type=%s", type(exc).__name__)
        return ""
    return result.prompt_hint if mode == "on" else ""
