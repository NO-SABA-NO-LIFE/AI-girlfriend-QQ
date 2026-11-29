from __future__ import annotations

import asyncio
from dataclasses import replace
from types import SimpleNamespace

from atri_qq_bot.onebot.server import OneBotServer, cached_origin_name
from atri_qq_bot.toolbox_parts.request_collection import (
    SENDER_NAME_META_KEY,
    _collect_request,
)

GROUP = "1051645731"
SHIORI_ID = "200001"  # 栞栞
TIANXIN_ID = "200002"  # 天心


def _image_event(user_id: str, nickname: str, file_name: str) -> dict:
    return {
        "message_type": "group",
        "group_id": GROUP,
        "user_id": user_id,
        "message_id": file_name,
        "sender": {"card": nickname, "nickname": nickname},
        "message": [
            {
                "type": "image",
                "data": {
                    "url": f"https://example.com/{file_name}",
                    "file": file_name,
                },
            }
        ],
    }


def _poke_event(user_id: str, nickname: str) -> dict:
    return {
        "message_type": "group",
        "group_id": GROUP,
        "user_id": user_id,
        "sender": {"card": nickname, "nickname": nickname},
        "message": [
            {"type": "text", "data": {"text": "[用户戳了戳亚托莉]"}}
        ],
        "_atri_poke_event": True,
    }


def _server() -> OneBotServer:
    # 绕过 __init__，只装配近期群图功能依赖的最小属性。
    server = object.__new__(OneBotServer)
    server.config = SimpleNamespace(
        group_recent_visual_enabled=True,
        group_recent_visual_ttl_seconds=300,
        group_recent_visual_max=3,
    )
    server._recent_group_visuals = {}
    server._pending_group_visual_events = {}
    return server


def test_other_senders_images_are_not_borrowed_by_default() -> None:
    server = _server()
    server._remember_pending_group_visual(_image_event(SHIORI_ID, "栞栞", "other.png"))
    event = _poke_event(TIANXIN_ID, "天心")
    event["message"] = [{"type": "text", "data": {"text": "刚才那张图里是谁？"}}]
    assert server._event_with_recent_group_visuals(event) is event


def test_legacy_mode_keeps_cross_sender_image_and_hint() -> None:
    server = _server()
    server.config.image_attribution_enabled = False

    # 栞栞发了一张“何伊薇”表情图。
    server._remember_pending_group_visual(
        _image_event(SHIORI_ID, "栞栞", "heyiwei.png")
    )
    # 天心戳一戳，事件本身没有图片，合并近期群图。
    poke = _poke_event(TIANXIN_ID, "天心")
    merged = server._event_with_recent_group_visuals(poke)

    image_segments = [
        seg for seg in merged["message"] if seg.get("type") == "image"
    ]
    assert len(image_segments) == 1
    # 图片段带上了真实发送者标注，且指向栞栞而不是天心。
    assert image_segments[0]["data"][SENDER_NAME_META_KEY] == "栞栞"

    # 下游收集请求时生成明确的归属提示。
    request = _collect_request(merged, "[用户戳了戳亚托莉]", image_attribution=False)
    assert any("图片归属" in hint and "栞栞" in hint for hint in request.share_hints)
    assert request.image_refs, "别人发的图仍作为视觉材料保留"


def test_same_sender_followup_keeps_origin_of_earlier_image() -> None:
    server = _server()

    server._remember_pending_group_visual(
        _image_event(TIANXIN_ID, "天心", "own.png")
    )
    poke = _poke_event(TIANXIN_ID, "天心")
    poke["message"] = [{"type": "text", "data": {"text": "刚才那张图里是谁？"}}]
    merged = server._event_with_recent_group_visuals(poke)

    image_segments = [
        seg for seg in merged["message"] if seg.get("type") == "image"
    ]
    assert len(image_segments) == 1
    request = _collect_request(merged, "刚才那张图里是谁？")
    origin = request.image_refs[0].image_origin
    assert origin.origin == "same_sender_recent"
    assert origin.sender_id == TIANXIN_ID
    assert origin.message_id == "own.png"
    assert not any("图片归属" in hint for hint in request.share_hints)


def test_disabled_feature_keeps_event_unchanged() -> None:
    """功能关闭时不合并任何近期图片，行为退化为原样返回。"""
    server = _server()
    server.config.group_recent_visual_enabled = False

    server._remember_pending_group_visual(
        _image_event(SHIORI_ID, "栞栞", "heyiwei.png")
    )
    poke = _poke_event(SHIORI_ID, "栞栞")
    poke["message"] = [{"type": "text", "data": {"text": "刚才那张图里是谁？"}}]
    merged = server._event_with_recent_group_visuals(poke)

    assert merged is poke
    assert not any(
        seg.get("type") == "image" for seg in merged["message"]
    )


def test_quoted_message_image_is_marked_with_quoted_sender() -> None:
    """路径4：引用别人消息里的图，必须标注被引用者而不是当前用户。"""
    server = _server()
    current = _poke_event(TIANXIN_ID, "天心")
    quoted_segments = [
        {
            "type": "image",
            "data": {"url": "https://example.com/quoted.png", "file": "quoted.png"},
        }
    ]

    merged = server._event_with_quoted_message(
        current, quoted_segments, "栞栞", quoted_message_id="42", quoted_sender_id=SHIORI_ID
    )
    quoted_image = [
        seg for seg in merged["message"] if seg.get("type") == "image"
    ]
    assert len(quoted_image) == 1
    assert quoted_image[0]["data"][SENDER_NAME_META_KEY] == "栞栞"

    # 原始 quoted_segments 不被污染。
    assert SENDER_NAME_META_KEY not in quoted_segments[0]["data"]

    request = _collect_request(merged, "[用户戳了戳亚托莉]")
    origin = request.image_refs[0].image_origin
    assert origin.origin == "quoted"
    assert origin.message_id == "42"
    assert origin.segment_index == 0
    assert origin.sender_id == SHIORI_ID


def test_bare_mention_does_not_read_consumed_pending_image_twice() -> None:
    server = _server()
    server._remember_pending_group_visual(_image_event(TIANXIN_ID, "天心", "first.png"))
    mention = {**_poke_event(TIANXIN_ID, "天心"), "message": [{"type": "at", "data": {"qq": "10001"}}]}
    first = server._event_with_pending_group_visual(mention)
    origin = _collect_request(first, "").image_refs[0].image_origin
    assert origin.origin == "pending"
    assert server._event_with_pending_group_visual(mention)["message"] == first["message"]
    server._mark_pending_group_visual_consumed(mention, [replace(origin, evidence_level="verified")])

    second = server._event_with_pending_group_visual(mention)
    assert server._event_with_recent_group_visuals(second) is mention


def test_acknowledged_reply_preserves_unread_and_new_pending_images() -> None:
    server = _server()
    mention = {**_poke_event(TIANXIN_ID, "天心"), "message": []}
    for filename in ("read.png", "unread.png"):
        server._remember_pending_group_visual(_image_event(TIANXIN_ID, "天心", filename))
    merged = server._event_with_pending_group_visual(mention)
    read, unread = [ref.image_origin for ref in _collect_request(merged, "").image_refs]
    server._remember_pending_group_visual(_image_event(TIANXIN_ID, "天心", "new.png"))

    server._mark_pending_group_visual_consumed(
        mention, [replace(read, evidence_level="verified", origin="quoted"), unread]
    )

    remaining = server._event_with_pending_group_visual(mention)
    assert [ref.image_origin.message_id for ref in _collect_request(remaining, "").image_refs] == [
        "unread.png", "new.png",
    ]


def test_image_from_robot_is_not_added_to_recent_or_pending() -> None:
    server = _server()
    server.config.bot_qq = int(TIANXIN_ID)
    event = {**_image_event(TIANXIN_ID, "亚托莉", "robot.png"), "self_id": int(TIANXIN_ID)}
    server._remember_pending_group_visual(event)
    assert not server._pending_group_visual_events
    assert not server._recent_group_visuals

    event = {**_image_event(SHIORI_ID, "栞栞", "user.png"), "self_id": int(TIANXIN_ID)}
    server._remember_pending_group_visual(event)
    assert set(server._recent_group_visuals[GROUP]) == {SHIORI_ID}


def test_cached_origin_name_helper_distinguishes_sender() -> None:
    """路径5归属判断：别人的图标注、本人的图不标注、旧缓存安全处理。"""
    from atri_qq_bot.onebot.server import cached_origin_name

    # 别人发的图：返回发送者昵称。
    assert cached_origin_name(
        (1.0, "ctx", SHIORI_ID, "栞栞"), TIANXIN_ID
    ) == "栞栞"
    # 本人发的图：无需标注。
    assert cached_origin_name(
        (1.0, "ctx", TIANXIN_ID, "天心"), TIANXIN_ID
    ) == ""
    # 昵称缺失时退回 QQ 号。
    assert cached_origin_name(
        (1.0, "ctx", SHIORI_ID, ""), TIANXIN_ID
    ) == SHIORI_ID
    # 多轮追问里 ID 缺失但有昵称：仍按昵称标注。
    assert cached_origin_name(
        (1.0, "ctx", "", "栞栞"), TIANXIN_ID
    ) == "栞栞"
    # 旧的 2 元组缓存：安全返回空，不猜测成当前人。
    assert cached_origin_name((1.0, "ctx"), TIANXIN_ID) == ""


def test_cached_visual_context_stores_and_marks_origin() -> None:
    """路径5端到端：缓存别人的图，追问时结果带上归属字段。"""
    import dataclasses

    from atri_qq_bot.toolbox_parts.analysis_result import ToolAnalysisResult

    server = _server()
    server._recent_visual_contexts = {}
    original = ToolAnalysisResult(
        category="image",
        style="casual",
        visual_data=b"image-bytes",
        visual_kind="image",
    )
    # 模拟栞栞发图后写入缓存（4 元组，带发送者）。
    server._recent_visual_contexts[f"group:{GROUP}"] = (
        1.0, original, SHIORI_ID, "栞栞"
    )

    cached = server._recent_visual_contexts[f"group:{GROUP}"]
    # 天心追问时，归属判断指向栞栞；直接复用旧结果则 replace 注入归属。
    origin = cached_origin_name(cached, TIANXIN_ID)
    assert origin == "栞栞"
    reused = dataclasses.replace(original, sender_origin_name=origin)
    assert "图片归属" in reused.prompt_context() and "栞栞" in reused.prompt_context()


def test_unrelated_reply_preserves_pending_visual() -> None:
    server = _server()
    server.insights = None
    image = _image_event(SHIORI_ID, "栞栞", "first.png")
    server._remember_pending_group_visual(image)
    mention = {
        **_poke_event(SHIORI_ID, "栞栞"),
        "message": [{"type": "text", "data": {"text": "再说一句"}}],
    }

    async def send_one(websocket, event, message, **kwargs):
        return "ok"

    server._send_one_reply = send_one  # type: ignore[method-assign]

    delivered = asyncio.run(
        server.send_reply(
            object(),
            mention,
            "收到。",
            first_delay=False,
        )
    )

    assert delivered == "收到。"
    merged = server._event_with_pending_group_visual(mention)
    [ref] = _collect_request(merged, "").image_refs
    assert ref.image_origin.message_id == "first.png"
