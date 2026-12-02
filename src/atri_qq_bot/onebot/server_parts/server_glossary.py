"""Optional local terminology hints for the ordinary OneBot reply path."""
from __future__ import annotations

import logging
from typing import Any

from ...helldivers.core.chat_glossary import GlossaryRuntime, VerifiedQuote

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


def glossary_prompt(server: Any, mode: str, event: dict[str, Any], text: str, quote: str) -> str:
    if not text:
        return ""
    try:
        runtime = getattr(server, "_hd2_chat_glossary_runtime", None)
        if runtime is None:
            runtime = GlossaryRuntime()
            runtime.refresh()
            server._hd2_chat_glossary_runtime = runtime
        snapshot = runtime.snapshot
        if snapshot is None:
            return ""
        result = snapshot.resolve(text, quote=VerifiedQuote(quote) if quote else None)
    except Exception as exc:
        LOGGER.warning("hd2_glossary_unavailable error_type=%s", type(exc).__name__)
        return ""
    return result.prompt_hint if mode == "on" else ""
