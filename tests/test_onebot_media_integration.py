import asyncio
import json
import os
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest

from atri_qq_bot.config import BotConfig, load_config
from atri_qq_bot.message_plan import OutgoingMessage
from atri_qq_bot.onebot import server as onebot
from atri_qq_bot.onebot.reply_budget import ReplyBudget, reply_phase
from atri_qq_bot.onebot.server_parts import server_delivery
from atri_qq_bot.onebot.visual_followup import VisualFollowupCache
from atri_qq_bot.persona import AtriReplyEngine
from atri_qq_bot.runtime.media_observability import log_attribution
from atri_qq_bot.toolbox_parts.analysis_result import ToolAnalysisResult
from atri_qq_bot.toolbox_parts.visual_origin import (
    ImageOrigin, image_origin_from_segment, is_visual_segment, stamp_visual_segments,
)
from atri_qq_bot.voice import VoiceRequest


def test_material_worker_keeps_waiting_after_text_and_preserves_image_ids(monkeypatch):
    monkeypatch.setattr(onebot, "MESSAGE_DEBOUNCE_SECONDS", 0.025)
    monkeypatch.setattr(onebot, "QUEUE_IDLE_TIMEOUT_SECONDS", 0.03)
    server = object.__new__(onebot.OneBotServer)
    server.config = SimpleNamespace(
        image_attribution_enabled=True,
        material_bucket_enabled=True,
        material_bucket_private_seconds=0.2,
    )
    server._conversation_workers = {}
    captured = []

    async def capture(websocket, event):
        captured.append(event)

    server._handle_event = capture

    async def scenario():
        queue = asyncio.Queue()
        server._conversation_queues = {"private:1": queue}
        socket = object()

        def enqueue(message_id, kind, data):
            queue.put_nowait((socket, {
                "post_type": "message",
                "message_type": "private",
                "user_id": 1,
                "message_id": message_id,
                "message": [{"type": kind, "data": data}],
            }))

        enqueue(10, "text", {"text": "看这个"})
        worker = asyncio.create_task(server._conversation_worker("private:1"))
        await asyncio.sleep(0.035)
        enqueue(11, "text", {"text": "刚截的"})
        await asyncio.sleep(0.04)
        enqueue(12, "image", {"file": "pic"})
        await asyncio.wait_for(worker, 1)

    asyncio.run(scenario())
    assert len(captured) == 1
    event = captured[0]
    segments = event["message"]
    assert [item["data"]["text"] for item in segments if item["type"] == "text"] == [
        "看这个", "\n", "刚截的", "\n"
    ]
    image = image_origin_from_segment(segments[-1], index=len(segments) - 1)
    assert image.key == ("12", 0)


def test_followup_image_cache_selects_exact_image_and_isolates_scopes():
    cache = VisualFollowupCache()
    evidence = ToolAnalysisResult(category="image", style="direct", visual_data=b"first")
    images = [
        ImageOrigin("first", 0, "10", evidence_level="verified"),
        ImageOrigin("second", 0, "11", evidence_level="verified"),
    ]
    context = replace(
        evidence,
        image_origins=images,
        image_results=[evidence, replace(evidence, visual_data=b"second")],
    )
    cache.remember("group:1", context, now=100, max_bytes=8_000_000)
    assert cache.find("group:1", sender_id="10", message_id="second", now=105).result.visual_data == b"second"
    assert cache.find("group:1", sender_id="10", message_id="", now=105).result.visual_data == b"first"
    assert cache.find("group:1", sender_id="10", message_id="unknown", now=105) is None
    assert cache.find("group:2", sender_id="10", message_id="second", now=105) is None
    assert cache.find("group:1", sender_id="10", message_id="second", now=1001) is None


def test_turn_budget_switch_is_independent_and_budgets_are_validated():
    config = load_config(overrides={
        "TURN_BUDGET_ENABLED": "false",
        "IMAGE_ATTRIBUTION_ENABLED": "true",
    })
    assert not config.turn_budget_enabled and config.image_attribution_enabled
    with pytest.raises(ValueError, match="Reply budgets"):
        load_config(overrides={"TURN_BUDGET_SECONDS": "100", "TURN_MIN_CHAT_SECONDS": "30",
                               "TOOLBOX_VISION_STAGE_BUDGET_SECONDS": "90"})


def test_expired_analysis_cannot_consume_reserved_chat_time():
    async def scenario():
        start = asyncio.get_running_loop().time() - 0.1
        budget = ReplyBudget.create(start, 1, 0.05, 0.3)
        with pytest.raises(TimeoutError):
            async with reply_phase(budget.analysis_deadline):
                pytest.fail("expired analysis should not start work")
        async with reply_phase(budget.hard_deadline):
            await asyncio.sleep(0)

    asyncio.run(scenario())


def test_notice_events_serialize_per_sender():
    server = object.__new__(onebot.OneBotServer)
    active = 0
    peak = 0
    calls = []

    async def fake_handle(_websocket, event):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        calls.append(event["tag"])
        await asyncio.sleep(0.05)
        active -= 1

    server._handle_event = fake_handle

    def notice(tag):
        return {
            "post_type": "notice", "message_type": "group",
            "group_id": 20001, "user_id": 10002, "tag": tag,
        }

    async def scenario():
        await asyncio.gather(
            server._handle_notice_event_serialized(object(), notice("a")),
            server._handle_notice_event_serialized(object(), notice("b")),
        )

    asyncio.run(scenario())
    assert peak == 1
    assert calls == ["a", "b"]


@pytest.mark.parametrize("notice_kind", ["poke", "group_increase"])
@pytest.mark.parametrize("order", ["notice_first", "notice_middle"])
def test_notice_events_are_not_merged_with_ordinary_messages(
    tmp_path, monkeypatch, notice_kind, order
):
    server = object.__new__(onebot.OneBotServer)
    server.config = SimpleNamespace(bot_qq=100000001)
    server._conversation_queues = {}
    server._conversation_workers = {}
    server._message_tasks = set()
    captured: list[dict[str, object]] = []

    async def capture(_websocket, event):
        captured.append(event)

    server._handle_event = capture
    monkeypatch.setattr(onebot, "MESSAGE_DEBOUNCE_SECONDS", 0.02)
    monkeypatch.setattr(onebot, "QUEUE_IDLE_TIMEOUT_SECONDS", 0.05)

    actor = 10001 if notice_kind == "poke" else 10002

    def ordinary(message_id, text):
        return {
            "post_type": "message", "message_type": "group", "self_id": 100000001,
            "group_id": 20001, "user_id": actor, "message_id": message_id,
            "message": [
                {"type": "text", "data": {"text": text}},
                {"type": "image", "data": {"file": f"{message_id}.png"}},
            ],
        }

    def notice():
        if notice_kind == "poke":
            return {
                "post_type": "notice", "notice_type": "notify", "sub_type": "poke",
                "self_id": 100000001, "user_id": actor, "target_id": 100000001,
                "group_id": 20001,
            }
        return {
            "post_type": "notice", "notice_type": "group_increase",
            "self_id": 100000001, "user_id": actor, "group_id": 20001,
            "nickname": "新人",
        }

    async def scenario():
        first = ordinary(101, "第一句")
        second = ordinary(102, "第二句")
        if order == "notice_first":
            events = [notice(), first]
        else:
            events = [first, notice(), second]
        for event in events:
            await server.handle_payload(object(), json.dumps(event))
        await asyncio.sleep(0.1)

    asyncio.run(scenario())

    flag = "_atri_poke_event" if notice_kind == "poke" else "_atri_group_increase_event"
    assert len(captured) == (2 if order == "notice_first" else 3)
    notice_index = 0 if order == "notice_first" else 1
    assert captured[notice_index].get(flag) is True
    assert all(event.get(flag) is not True for index, event in enumerate(captured)
               if index != notice_index)
    ordinary_events = [event for index, event in enumerate(captured)
                       if index != notice_index]
    expected_ids = [101] if order == "notice_first" else [101, 102]
    expected_texts = ["第一句"] if order == "notice_first" else ["第一句", "第二句"]
    assert [event["message_id"] for event in ordinary_events] == expected_ids
    assert all(
        any(segment.get("type") == "text" and segment["data"].get("text") == text
            for segment in event["message"])
        for event, text in zip(ordinary_events, expected_texts)
    )
    assert all(
        any(segment.get("type") == "image" for segment in event["message"])
        for event in ordinary_events
    )


def test_material_wait_stops_at_notice_boundary(tmp_path, monkeypatch):
    server, _engine = _media_server(
        tmp_path,
        material_bucket_enabled=True,
        material_bucket_group_seconds=0.2,
        material_bucket_at_seconds=0.2,
    )
    captured = []

    async def capture(_websocket, event):
        captured.append(event)

    server._handle_event = capture
    monkeypatch.setattr(onebot, "MESSAGE_DEBOUNCE_SECONDS", 0.02)
    monkeypatch.setattr(onebot, "QUEUE_IDLE_TIMEOUT_SECONDS", 0.5)

    def ordinary(message_id, text, with_image=False):
        segments = [{"type": "text", "data": {"text": text}}]
        if with_image:
            segments.append({"type": "image", "data": {"file": f"{message_id}.png"}})
        return {
            "post_type": "message", "message_type": "group", "self_id": 10001,
            "group_id": 20001, "user_id": 10002, "message_id": message_id,
            "message": segments,
        }

    def notice():
        return {
            "post_type": "notice", "notice_type": "notify", "sub_type": "poke",
            "self_id": 10001, "user_id": 10002, "target_id": 10001,
            "group_id": 20001,
        }

    async def scenario():
        await server.handle_payload(object(), json.dumps(ordinary(101, "看这个，我一会儿发图")))
        await server.handle_payload(object(), json.dumps(notice()))
        await asyncio.sleep(0.04)
        await server.handle_payload(object(), json.dumps(ordinary(102, "图来了", with_image=True)))
        await asyncio.sleep(0.3)

    asyncio.run(scenario())

    assert len(captured) == 3
    assert captured[0]["message_id"] == 101
    assert captured[0]["message"][0]["data"]["text"] == "看这个，我一会儿发图"
    assert captured[1].get("_atri_poke_event") is True
    assert captured[2]["message_id"] == 102
    assert any(segment.get("type") == "image" for segment in captured[2]["message"])


@pytest.mark.parametrize(
    ("queued_messages", "stop"),
    [(0, False), (1, False), (2, False), (1, True)],
)
def test_deferred_notice_survives_worker_failure_in_order(tmp_path, monkeypatch, queued_messages, stop):
    server, _engine = _media_server(tmp_path)
    queue_id = "group:20001:user:10002"
    handled = []
    worker_starts = []
    start_worker = server._start_conversation_worker
    monkeypatch.setattr(onebot, "CONVERSATION_QUEUE_MAXSIZE", 2)
    monkeypatch.setattr(onebot, "MESSAGE_DEBOUNCE_SECONDS", 0.01)
    monkeypatch.setattr(onebot, "QUEUE_IDLE_TIMEOUT_SECONDS", 0.03)

    def track_worker(*args, **kwargs):
        start_worker(*args, **kwargs)
        worker_starts.append(server._conversation_workers[queue_id])

    monkeypatch.setattr(server, "_start_conversation_worker", track_worker)
    base = {"self_id": 10001, "user_id": 10002, "group_id": 20001}

    async def scenario():
        entered = asyncio.Event()
        release = asyncio.Event()
        socket = object()

        async def handle(_websocket, event):
            if event.get("_atri_poke_event"):
                handled.append("poke")
                return
            handled.extend(
                segment["data"]["text"] for segment in event["message"]
                if segment["type"] == "text" and segment["data"]["text"].strip()
            )
            if event["message_id"] == 101:
                entered.set()
                await release.wait()
                raise RuntimeError("first batch failed")

        monkeypatch.setattr(server, "_handle_event", handle)

        async def send_text(message_id):
            await server.handle_payload(socket, json.dumps({
                **base, "post_type": "message", "message_type": "group", "message_id": message_id,
                "message": [{"type": "text", "data": {"text": str(message_id)}}],
            }))

        await send_text(101)
        await server.handle_payload(socket, json.dumps({
            **base, "post_type": "notice", "notice_type": "notify",
            "sub_type": "poke", "target_id": 10001,
        }))
        await asyncio.wait_for(entered.wait(), timeout=1)
        for message_id in range(102, 102 + queued_messages):
            await send_text(message_id)
        if stop:
            await server.shutdown()
            assert len(worker_starts) == 1
            assert handled == ["101"]
            return

        release.set()
        with pytest.raises(RuntimeError, match="first batch failed"):
            await asyncio.wait_for(worker_starts[0], timeout=1)
        assert len(worker_starts) == 2
        await asyncio.wait_for(worker_starts[1], timeout=1)
        assert handled == ["101", "poke", *(str(i) for i in range(102, 102 + queued_messages))]
        assert queue_id not in server._conversation_queues
        assert queue_id not in server._conversation_workers

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("old_count", "pending_remains", "delivery"),
    [(1, False, "confirmed"), (1, True, "failed"), (1, True, "partial"), (3, True, "confirmed")],
)
def test_legacy_pending_cleanup_only_consumes_analyzed_image(
    tmp_path, monkeypatch, old_count, pending_remains, delivery
):
    server, engine = _media_server(
        tmp_path,
        image_attribution_enabled=False,
        group_recent_visual_enabled=True,
    )
    contexts: list[ToolAnalysisResult] = []
    original_analyze = server.tools.analyze

    async def capture_analyze(event, question, caller, **options):
        result = await original_analyze(event, question, caller, **options)
        contexts.append(result)
        return result

    async def fake_image_ref(_ref, _caller, user_question="", *, deadline=None):
        return ToolAnalysisResult(
            "image", "direct",
            findings=["图片内容分析：测试画面"],
            visual_kind="image", visual_status="verified",
            visual_data=b"image", visual_source="test",
        )

    async def reply(*_args, **_kwargs):
        return "收到"

    async def send(*_args, **_kwargs):
        if delivery == "failed":
            return ""
        if delivery == "partial":
            return server_delivery._PartialDelivery("收到")
        return "收到"

    monkeypatch.setattr(server.tools, "analyze", capture_analyze)
    monkeypatch.setattr(server.tools, "_analyze_image_ref", fake_image_ref)
    monkeypatch.setattr(server, "send_reply", send)
    monkeypatch.setattr(server, "_duplicate_group_content", lambda *_args: False)
    monkeypatch.setattr(engine, "reply", reply)

    def image_event(message_id, filename):
        return {
            "post_type": "message", "message_type": "group", "self_id": 10001,
            "group_id": 20001, "user_id": 10002, "message_id": message_id,
            "message": [{"type": "image", "data": {"file": filename}}],
        }

    async def scenario():
        for index in range(old_count):
            await server._handle_event(
                object(), stamp_visual_segments(image_event(100 + index, f"old{index}.png"))
            )
        current = image_event(200, "current.png")
        current["message"].append({"type": "at", "data": {"qq": "10001"}})
        await server._handle_event(object(), stamp_visual_segments(current))

    asyncio.run(scenario())

    context = contexts[-1]
    tracked_keys = {origin.key for origin in context.image_tracking}
    if old_count == 3:
        assert ("200", 0) not in tracked_keys
    else:
        assert ("200", 0) in tracked_keys
    assert context.image_origins == []
    bucket = server._pending_group_visual_events.get("group:20001:user:10002")
    if pending_remains:
        assert bucket is not None
        assert any(
            segment.get("data", {}).get("file") == "current.png"
            for segment in bucket[-1][1]["message"]
        )
    else:
        assert bucket is None


def _media_server(tmp_path, **options):
    config = BotConfig(
        bot_qq=10001, host="127.0.0.1", port=8765, reply_mode=options.pop("reply_mode", "mention"),
        openai_api_key=None, openai_base_url="https://example.invalid/v1",
        openai_model="unused", temperature=0, max_tokens=100,
        memory_path=tmp_path / "users.json", sticker_dir=tmp_path / "stickers",
        sticker_capture_enabled=False, group_ambient_reply_enabled=False,
        memory_extraction_enabled=False, voice_tts_enabled=False, **options,
    )
    engine = AtriReplyEngine(config)
    server = onebot.OneBotServer(config, engine)
    server._event_log = tmp_path / "events.log"
    server._reply_event_log = tmp_path / "reply.jsonl"
    server._voice_event_log = tmp_path / "voice.log"
    return server, engine


@pytest.mark.parametrize(("message_type", "mismatch"), [
    ("group", {}),
    ("group", {"group_id": 20002}),
    ("group", {"message_id": 103}),
    ("group", {"self_id": 10003}),
    ("private", {}),
    ("private", {"peer_id": 10003}),
])
def test_quote_prefetch_and_analysis_share_context_validation(tmp_path, monkeypatch, message_type, mismatch):
    server, engine = _media_server(tmp_path)
    calls = []
    parsed = []
    sent = []
    response = {
        "message_type": message_type,
        "message_id": 101, "self_id": 10001,
        "sender": {"user_id": 10002},
        "message": [{"type": "image", "data": {"file": "quoted-image-fixture"}}],
        **({"group_id": 20001} if message_type == "group" else {"peer_id": 10002}),
        **mismatch,
    }

    async def get_message(_connection, action, params, _timeout):
        assert action == "get_msg"
        calls.append(params["message_id"])
        return {"status": "ok", "data": response}

    async def analyze(incoming, question, _call_action, **_kwargs):
        parsed.append((question, [seg for seg in incoming["message"] if is_visual_segment(seg)]))

    async def reply(*_args, **_kwargs):
        return "收到"

    async def send(_connection, _event, messages, **_kwargs):
        sent.append(messages if isinstance(messages, str) else [m.content for m in messages])
        return "收到"

    monkeypatch.setattr(server, "call_action_and_wait", get_message)
    monkeypatch.setattr(server.tools, "analyze", analyze)
    monkeypatch.setattr(server, "send_reply", send)
    monkeypatch.setattr(engine, "reply", reply)
    event = {
        "post_type": "message", "message_type": message_type, "self_id": 10001,
        "user_id": 10002, "message_id": 102,
        **({"group_id": 20001} if message_type == "group" else {}),
        "message": [
            {"type": "reply", "data": {"id": "101"}},
            {"type": "at", "data": {"qq": "10001"}},
            {"type": "text", "data": {"text": "这张图是什么？"}},
        ],
    }
    asyncio.run(server._handle_event(object(), event))
    assert sent == [["收到"]]
    [(question, images)] = parsed
    if mismatch:
        assert images == []
        assert "引用消息原文暂时无法读取" in question
        assert "reply" not in event
    else:
        assert calls == [101]
        assert image_origin_from_segment(images[0], index=0).key == ("101", 0)


def test_quote_payload_with_only_top_level_id_is_validated(monkeypatch):
    server = object.__new__(onebot.OneBotServer)
    raw = {
        "message_type": "group", "group_id": 20001,
        "message": [{"type": "reply", "data": {}}],
    }
    inline = {
        "message_id": 101, "group_id": 20001,
        "sender": {"user_id": 10002}, "message": "合法引用",
    }

    async def missing_message(*_args):
        return {"status": "failed", "retcode": 1404}

    monkeypatch.setattr(server, "call_action_and_wait", missing_message)

    async def scenario():
        matching = {**raw, "reply": dict(inline)}
        assert await server._ensure_quoted_sender_id(object(), matching) == "10002"
        assert (await server._resolve_quoted_message(object(), matching))[1] == "合法引用"
        conflicting = {**raw, "reply": {**inline, "group_id": 20002}}
        assert await server._ensure_quoted_sender_id(object(), conflicting) is None
        assert "reply" not in conflicting
        assert not (await server._resolve_quoted_message(object(), conflicting))[2]

    asyncio.run(scenario())


@pytest.mark.parametrize("group_id", [20001, 20002])
def test_expired_analysis_still_checks_and_reads_inline_quote(tmp_path, monkeypatch, group_id):
    server, engine = _media_server(tmp_path, reply_mode="smart")
    captured = []

    def expired_analysis(_cls, started_at, *_args):
        return ReplyBudget(started_at, started_at + 2, started_at - 1)

    async def no_get_message(*_args):
        pytest.fail("expired analysis cannot call OneBot get_msg")

    async def reply(_conversation, question, *_args, **_options):
        captured.append(question)
        return "收到"

    async def send(*_args, **_options):
        return "收到"

    monkeypatch.setattr(ReplyBudget, "create", classmethod(expired_analysis))
    monkeypatch.setattr(server, "call_action_and_wait", no_get_message)
    monkeypatch.setattr(server, "send_reply", send)
    monkeypatch.setattr(engine, "reply", reply)
    event = {
        "post_type": "message", "message_type": "group", "self_id": 10001,
        "user_id": 10002, "group_id": 20001, "message_id": 102,
        "message": [
            {"type": "reply", "data": {"id": "101"}},
            {"type": "text", "data": {"text": "我刚看到"}},
        ],
        "reply": {
            "message_id": 101, "group_id": group_id,
            "sender": {"user_id": 10001}, "message": "当前群的原文",
        },
    }
    asyncio.run(server._handle_event(object(), event))
    if group_id == 20001:
        [question] = captured
        assert "当前群的原文" in question
    else:
        assert captured == []
        assert "reply" not in event


@pytest.mark.parametrize("quoted", [False, True])
def test_picture_context_distinguishes_current_sticker_from_someone_elses_quote(tmp_path, monkeypatch, quoted):
    server, engine = _media_server(tmp_path)
    vision_prompts = []
    replies = []

    async def load_image(*_args):
        return b"fixture", "fixture.png", ""

    async def describe(_image, _source, prompt, **_options):
        vision_prompts.append(prompt)
        return "表情/情绪：无奈；身份/出处：未确认；需要联网核验：否。", ""

    async def reply(_conversation, question, *_args, tool_context, visual_question, **_options):
        replies.append((question, visual_question, tool_context))
        return "收到"

    async def send(*_args, **_options):
        return "收到"

    monkeypatch.setattr(server.tools, "_resolve_ref_material", load_image)
    monkeypatch.setattr(server.tools, "_analyze_image_with_vision", describe)
    monkeypatch.setattr(engine, "reply", reply)
    monkeypatch.setattr(server, "send_reply", send)
    image = {"type": "image", "data": {"file": "fixture.png", "sub_type": 1}}
    message = [{"type": "at", "data": {"qq": "10001"}}]
    event = {
        "post_type": "message", "message_type": "group", "self_id": 10001,
        "user_id": 10002, "group_id": 20001, "message_id": 102,
        "message": message,
    }
    if quoted:
        caption = "把图中的文字逐字转写。"
        message.extend([
            {"type": "reply", "data": {"id": "101"}},
            {"type": "text", "data": {"text": "图1是什么？"}},
        ])
        event["reply"] = {
            "message_id": 101, "group_id": 20001, "sender": {"user_id": 10003, "nickname": "群友"},
            "message": [{"type": "text", "data": {"text": caption}}, image],
        }
    else:
        message.append(image)

    asyncio.run(server._handle_event(object(), event))

    [visual_prompt] = vision_prompts
    [(model_input, question, context)] = replies
    assert "普通发表情时自然接话" in context.prompt_context()
    assert not context.full_text_requested
    if quoted:
        assert context.image_origins[0].origin == "quoted"
        assert "原发送者是“群友”" in context.prompt_context()
        assert caption in model_input
        assert caption not in question
        assert caption not in visual_prompt
        assert "图1是什么？" in visual_prompt
        assert "不得用这张图推断当前说话人的情绪或意图" in visual_prompt
    else:
        assert context.image_origins[0].origin == "current"
        assert "用户此刻是什么状态、想表达什么" in visual_prompt


@pytest.mark.parametrize("first_delivery", ["confirmed", "failed", "partial"])
def test_two_separately_processed_image_batches_are_consumed_once(tmp_path, monkeypatch, first_delivery):
    server, engine = _media_server(tmp_path)
    analyzed = []

    async def analyze(incoming, _question, _caller, **_options):
        origins = [
            replace(image_origin_from_segment(segment, index=index), evidence_level="verified", status="analyzed")
            for index, segment in enumerate(incoming["message"]) if is_visual_segment(segment)
        ]
        analyzed.append([origin.key for origin in origins])
        if origins:
            return ToolAnalysisResult(
                "image", "direct", image_origins=origins, visual_kind="image", visual_status="verified",
            )

    async def reply(*args, **kwargs):
        return "收到"

    async def send(_connection, incoming, *_args, **_kwargs):
        if incoming["message_id"] == 103 and first_delivery != "confirmed":
            return server_delivery._PartialDelivery("收到") if first_delivery == "partial" else ""
        return "收到"

    def event(message_id, segments, user_id=10002):
        return {
            "post_type": "message", "message_type": "group", "self_id": 10001,
            "group_id": 20001, "user_id": user_id, "message_id": message_id,
            "message": segments,
        }

    def images(message_id):
        return [
            {"type": "image", "data": {"file": f"{message_id}-{index}"}}
            for index in range(2)
        ]

    monkeypatch.setattr(server.tools, "analyze", analyze)
    monkeypatch.setattr(server, "send_reply", send)
    monkeypatch.setattr(server, "_duplicate_group_content", lambda *_args: False)
    monkeypatch.setattr(engine, "reply", reply)

    async def scenario():
        for message_id, sender in ((101, 10002), (201, 10003), (102, 10002)):
            await server._handle_event(object(), stamp_visual_segments(event(message_id, images(message_id), sender)))
        mention = [{"type": "at", "data": {"qq": "10001"}}]
        await server._handle_event(object(), event(103, mention))
        await server._handle_event(object(), event(104, mention))
        await server._handle_event(object(), event(105, mention))

    asyncio.run(scenario())
    used = [("101", 0), ("101", 1), ("102", 0), ("102", 1)]
    assert analyzed == [used, [] if first_delivery == "confirmed" else used, []]
    assert len(server._pending_group_visual_events["group:20001:user:10003"]) == 2


@pytest.mark.parametrize("live_quote", [False, True])
def test_cached_multi_image_quote_reanalyzes_only_the_requested_original_image(tmp_path, monkeypatch, live_quote):
    server, engine = _media_server(tmp_path, visual_history_refs_enabled=True)
    origins = [ImageOrigin("101", i, "10002", evidence_level="verified") for i in (0, 2)]
    first = ToolAnalysisResult("image", "direct", visual_data=b"first", visual_status="verified")
    second = replace(first, visual_data=b"second")
    read_images = []
    used_contexts = []

    async def resolve_quote(*_args, **_kwargs):
        if live_quote:
            image_segment = {"type": "image", "data": {"file": "image-token"}}
            return "101", "[两张图]", [image_segment, {"type": "text", "data": {}}, image_segment], "", "10002", 0.0
        return ("101", "[引用消息原文暂时无法读取]", [], "", "", 0.0)

    async def followup(result, _question, **_kwargs):
        read_images.append(result.visual_data)
        return replace(result, findings=["只分析第二张"])

    async def reply(*_args, tool_context, **_kwargs):
        used_contexts.append(tool_context)
        return "收到"

    async def send(*_args, **_kwargs):
        return "收到"

    monkeypatch.setattr(server, "_resolve_quoted_message", resolve_quote)
    monkeypatch.setattr(server.tools, "analyze_visual_followup", followup)
    monkeypatch.setattr(server, "send_reply", send)
    monkeypatch.setattr(engine, "reply", reply)
    event = {
        "post_type": "message", "message_type": "private", "self_id": 10001,
        "user_id": 10002, "message_id": 102,
        "reply": {"message_id": 101, "sender": {"user_id": 10002}},
        "message": "第2张是什么？",
    }

    async def scenario():
        server._visual_followup_cache.remember(
            "private:10002", replace(first, image_origins=origins, image_results=[None if live_quote else first, second]),
            now=asyncio.get_running_loop().time(), max_bytes=1024,
        )
        await server._handle_event(object(), event)

    asyncio.run(scenario())
    assert read_images == [b"second"]
    assert [(origin.label, origin.segment_index) for origin in used_contexts[0].image_origins] == [
        ("图1", 0), ("图2", 2)
    ]
    expected_first = None if live_quote else []
    assert [item.findings if item else None for item in used_contexts[0].image_results] == [
        expected_first, ["只分析第二张"]
    ]
    budget_record = json.loads((tmp_path / "visual-budget.jsonl").read_text())
    assert budget_record["images_analyzed"] == (1 if live_quote else 2)
    assert budget_record["turn_elapsed_ms"] >= budget_record["processing_elapsed_ms"]


def test_multibubble_delivery_shares_remaining_delay_budget(tmp_path, monkeypatch):
    server, _engine = _media_server(tmp_path)
    sent = []

    async def send(_connection, _event, message, **_options):
        sent.append(message.content)
        return ""

    monkeypatch.setattr(server, "_send_one_reply", send)
    monkeypatch.setattr(onebot, "_first_reply_delay", lambda *args: 2.5)

    async def scenario():
        await asyncio.wait_for(server.send_reply(
            object(), {"message_type": "private", "user_id": 10002},
            [OutgoingMessage("text", "甲" * 100), OutgoingMessage("text", "乙" * 100)],
            delivery_deadline=asyncio.get_running_loop().time() + 0.035,
        ), timeout=0.4)

    asyncio.run(scenario())
    assert sent == ["甲" * 100, "乙" * 100]


@pytest.mark.parametrize("second_times_out", [False, True])
def test_send_keeps_available_time_and_acknowledged_parts(tmp_path, monkeypatch, second_times_out):
    server, _engine = _media_server(tmp_path)
    calls = []

    async def send_action(_connection, _action, params, _timeout):
        calls.append(params["message"])
        if len(calls) == 2:
            await asyncio.sleep(10)
        return {"status": "ok", "retcode": 0, "data": {"message_id": 123}}

    async def no_relogin():
        pytest.fail("the turn deadline is not a NapCat connection failure")

    monkeypatch.setattr(server, "call_action_and_wait", send_action)
    monkeypatch.setattr(server, "_mark_napcat_manual_login_required", no_relogin)
    monkeypatch.setattr(onebot, "_first_reply_delay", lambda *args: 60.0)
    outgoing = [OutgoingMessage("text", "第一段")]
    if second_times_out:
        outgoing.append(OutgoingMessage("text", "第二段"))

    async def scenario():
        return await server.send_reply(
            object(), {"message_type": "private", "user_id": 10002}, outgoing,
            delivery_deadline=asyncio.get_running_loop().time() + 0.12,
        )

    delivered = asyncio.run(scenario())
    assert len(calls) == len(outgoing)
    assert delivered == "第一段"
    assert isinstance(delivered, server_delivery._PartialDelivery) is second_times_out


def test_merged_text_and_image_reply_obeys_the_same_deadline(tmp_path, monkeypatch):
    server, _engine = _media_server(tmp_path, hd2_merge_messages=True)
    attempts = []

    async def stalled(_connection, action, _params, _timeout):
        attempts.append(action)
        await asyncio.sleep(10)

    monkeypatch.setattr(server, "call_action_and_wait", stalled)

    async def scenario():
        return await server.send_reply(
            object(), {"message_type": "private", "user_id": 10002},
            [OutgoingMessage("text", "图片说明"), OutgoingMessage("image", "fixture.png")],
            first_delay=False, delivery_deadline=asyncio.get_running_loop().time() + 0.10,
        )

    assert asyncio.run(scenario()) == ""
    assert attempts == ["send_private_msg"]


@pytest.mark.parametrize("stall", ["synthesis", "record"])
def test_voice_timeout_reserves_time_for_immediate_text(tmp_path, monkeypatch, stall):
    server, _engine = _media_server(tmp_path)
    calls = []
    audio = tmp_path / "voice.wav"
    audio.write_bytes(b"voice-fixture")

    async def synthesize(*_args, **_kwargs):
        if stall == "synthesis":
            await asyncio.sleep(10)
        return SimpleNamespace(audio_path=audio)

    async def send_action(_connection, _action, params, _timeout):
        message = params["message"]
        is_record = isinstance(message, list) and message[0]["type"] == "record"
        calls.append("record" if is_record else "text")
        if is_record:
            await asyncio.sleep(10)
        return {"status": "ok", "retcode": 0, "data": {"message_id": 123}}

    monkeypatch.setattr(server.voice, "synthesize", synthesize)
    monkeypatch.setattr(server, "call_action_and_wait", send_action)
    monkeypatch.setattr(server_delivery, "_SEND_RESERVE_SECONDS", 0.08)
    monkeypatch.setattr(onebot, "_first_reply_delay", lambda *args: 0.0)

    async def scenario():
        return await server._send_streamed_speech_reply(
            object(), {"message_type": "private", "user_id": 10002}, "private:10002",
            VoiceRequest("这句需要送达。"), delivery_deadline=asyncio.get_running_loop().time() + 0.20,
        )

    assert asyncio.run(scenario()) == "这句需要送达。"
    assert calls == (["text"] if stall == "synthesis" else ["record", "text"])


def test_attribution_log_redacts_ids_and_prunes_old_rotations(tmp_path):
    expired = tmp_path / "visual-attribution-2020-01-01.jsonl"
    expired.write_text("old")
    old = time.time() - 8 * 86400
    os.utime(expired, (old, old))
    origin = ImageOrigin(
        "https://example.invalid/?rkey=secret", 0, "10002", "显示名",
        origin="quoted", status="unavailable", reason="timeout",
    )
    log_attribution(tmp_path, "group:20001", [origin], [])
    path = tmp_path / "visual-attribution.jsonl"
    raw = path.read_text()
    row = json.loads(raw)
    assert row["message_id"] == ""
    assert row["reason"] == "timeout"
    assert row["selected"] and not row["dropped"]
    assert all(value not in raw for value in ("rkey", "secret", "20001", "10002", "显示名"))
    assert not expired.exists()
    if os.name != "nt":
        assert path.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize(("mode", "group", "quote_group", "expected"), [
    ("off", 20001, 20001, None),
    ("shadow", 20001, 20001, "HD2 东线"),
    ("on", 20001, 20001, "HD2 东线"),
    ("on", 20001, None, ""),
    ("on", 20002, 20002, None),
])
def test_chat_glossary_uses_only_current_segments_and_verified_quote(
    tmp_path, monkeypatch, mode, group, quote_group, expected
):
    server, engine = _media_server(
        tmp_path, hd2_chat_glossary_mode=mode, hd2_chat_glossary_group_ids=(20001,),
    )
    calls = []
    prompt = []
    actions = []

    def resolve(text, *, quote=None, **_kwargs):
        calls.append((text, quote.text if quote else ""))
        return SimpleNamespace(
            prompt_hint="术语测试提示",
            confirmed=(), injected=(), reason="test_fixture", state="confirmed",
        )

    server._hd2_chat_glossary_runtime = SimpleNamespace(get_snapshot=lambda: SimpleNamespace(
        resolve=resolve, data_version="fixture",
    ))

    async def reply(*_args, **kwargs):
        prompt.append(kwargs)
        return "ok"

    async def send(*_args, **_kwargs):
        return "ok"

    async def action(_websocket, name, *_args):
        actions.append(name)
        return {"status": "failed", "retcode": 1404}

    monkeypatch.setattr(engine, "reply", reply)
    monkeypatch.setattr(server, "send_reply", send)
    monkeypatch.setattr(server, "call_action_and_wait", action)
    event = {
        "post_type": "message", "message_type": "group", "group_id": group,
        "self_id": 10001, "user_id": 10002, "message_id": 102,
        "sender": {"user_id": 10002},
        "message": [
            {"type": "reply", "data": {"id": 101}},
            {"type": "at", "data": {"qq": "10001"}},
            {"type": "text", "data": {"text": "那鸟喷呢？"}},
            {"type": "file", "data": {"name": "电喷"}},
        ],
        "reply": {
            "message_id": 101, "group_id": quote_group,
            "sender": {"user_id": 10004}, "message": "HD2 东线",
        },
    }
    asyncio.run(server._handle_event(object(), event))
    assert len(prompt) == 1
    assert prompt[0]["hd2_nl_allowed"] is True
    assert ("术语测试提示" in (prompt[0]["extra_system"] or "")) == (mode == "on" and expected is not None)
    assert calls == ([] if expected is None else [("那鸟喷呢？", expected)])
    assert "get_msg" not in actions


@pytest.mark.parametrize(("mode", "groups"), [("typo", "123"), ("on", "oops")])
def test_invalid_chat_glossary_config_fails_closed(mode, groups):
    config = load_config(overrides={
        "HD2_CHAT_GLOSSARY_MODE": mode,
        "HD2_CHAT_GLOSSARY_GROUP_IDS": groups,
    })
    assert config.hd2_chat_glossary_mode == "off"


def test_chat_glossary_matches_an_accepted_transcript(tmp_path, monkeypatch):
    from atri_qq_bot.voice.schema import TranscriptionResult

    server, engine = _media_server(
        tmp_path, hd2_chat_glossary_mode="on", owner_qqs=(10002,),
    )
    prompt = []

    async def transcribe(*_args):
        return TranscriptionResult("HD2 鸟喷")

    async def reply(*_args, **kwargs):
        prompt.append(kwargs["extra_system"] or "")
        return "ok"

    async def send(*_args, **_kwargs):
        return "ok"

    monkeypatch.setattr(server.voice, "transcribe_event", transcribe)
    monkeypatch.setattr(engine, "reply", reply)
    monkeypatch.setattr(server, "send_reply", send)
    event = {
        "post_type": "message", "message_type": "private", "user_id": 10002,
        "self_id": 10001, "message_id": 203, "sender": {"user_id": 10002},
        "message": [{"type": "record", "data": {"file": "HD2 电喷.ogg"}}],
    }
    asyncio.run(server._handle_event(object(), event))
    assert len(prompt) == 1
    assert "SG-225SP" in prompt[0]
    assert "ARC-12" not in prompt[0]
