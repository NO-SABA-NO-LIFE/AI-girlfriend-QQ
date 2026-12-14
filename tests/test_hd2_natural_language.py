"""自然语言触发 Helldivers（query_helldivers 工具）的单元测试。

覆盖四层：
1. hd2_intent：参数归一、校验、斜杠重建；
2. schema：工具仅在触发门 + 配置开关同时满足时提供；
3. 引擎 _execute_context_tool：路由到注入执行器及各失败分支；
4. server _hd2_nl_executor：重建斜杠、暂存情报、异常兜底。

异步用例统一用 asyncio.run 包裹（本项目无 pytest-asyncio）。
"""

from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace
from typing import Any

import pytest

from atri_qq_bot.config import BotConfig
from atri_qq_bot.llm_tools.hd2_intent import (
    HD2_ARGUMENT_COMMANDS,
    HD2_CANONICAL_COMMANDS,
    HD2_FRESHNESS_VALUES,
    HD2IntentError,
    build_hd2_slash,
    detect_hd2_command_hint,
    detect_hd2_entity_hint,
    detect_hd2_redisplay_hint,
    detect_hd2_refresh_hint,
    has_explicit_hd2_freshness,
    hd2_prefetch_target,
    has_hd2_capability_contradiction,
    normalize_hd2_arguments,
    hd2_entity_label,
    normalize_hd2_entity,
    normalize_hd2_freshness,
)
from atri_qq_bot.llm_tools.schema import available_tool_schemas
from atri_qq_bot.onebot.server_parts.server_connection import OneBotConnectionMixin
from atri_qq_bot.onebot.server import OneBotServer
from atri_qq_bot.persona import AtriReplyEngine


# ---------------------------------------------------------------------------
# 1. 意图归一
# ---------------------------------------------------------------------------


def test_normalize_accepts_valid_command_with_argument() -> None:
    assert normalize_hd2_arguments(
        {"command": " Planet ", "argument": " 富源 "}
    ) == ("planet", "富源")


def test_normalize_command_is_case_insensitive() -> None:
    assert normalize_hd2_arguments({"command": "DASHBOARD"}) == ("dashboard", "")


def test_normalize_argument_commands_require_argument() -> None:
    for command in HD2_ARGUMENT_COMMANDS:
        with pytest.raises(HD2IntentError):
            normalize_hd2_arguments({"command": command})


def test_normalize_non_argument_commands_discard_argument() -> None:
    # 无参功能即便带了实体也静默清空，不报错、不把闲聊拼进命令。
    assert normalize_hd2_arguments(
        {"command": "hd2ping", "argument": "随便"}
    ) == ("hd2ping", "")


def test_normalize_rejects_unknown_command() -> None:
    with pytest.raises(HD2IntentError):
        normalize_hd2_arguments({"command": "not_a_command"})


def test_normalize_rejects_non_dict_and_missing_command() -> None:
    with pytest.raises(HD2IntentError):
        normalize_hd2_arguments("oops")  # type: ignore[arg-type]
    with pytest.raises(HD2IntentError):
        normalize_hd2_arguments({})


def test_normalize_rejects_overlong_argument() -> None:
    with pytest.raises(HD2IntentError):
        normalize_hd2_arguments({"command": "planet", "argument": "x" * 250})


def test_build_hd2_slash_with_and_without_argument() -> None:
    assert build_hd2_slash("planet", "富源") == "/planet 富源"
    assert build_hd2_slash("dashboard") == "/dashboard"


def test_canonical_commands_count_and_unique() -> None:
    assert len(HD2_CANONICAL_COMMANDS) == 22
    assert len(set(HD2_CANONICAL_COMMANDS)) == 22


# ---------------------------------------------------------------------------
# 1b. 矛盾文本检测与命令提示
# ---------------------------------------------------------------------------


def test_capability_contradiction_detects_incapability_claims() -> None:
    assert has_hd2_capability_contradiction("我手头又没连着面板，查不到 DSS 在哪")
    assert has_hd2_capability_contradiction("这个我做不到哦")
    assert has_hd2_capability_contradiction("无法连接实时数据")


def test_capability_contradiction_ignores_normal_guide() -> None:
    assert not has_hd2_capability_contradiction("卡片来啦，自己看一眼吧")
    assert not has_hd2_capability_contradiction("")


def test_detect_hint_maps_english_abbreviation_with_word_boundary() -> None:
    assert detect_hd2_command_hint("看看 dss 的状态") == "dss"
    assert detect_hd2_command_hint("DSS now") == "dss"
    # 词边界：dss 不应命中包含它的更长单词。
    assert detect_hd2_command_hint("discuss this") is None


def test_detect_hint_maps_chinese_aliases_with_specific_first() -> None:
    assert detect_hd2_command_hint("民主空间站现在什么情况") == "dss"
    assert detect_hd2_command_hint("帮我看看战况总览") == "dashboard"
    assert detect_hd2_command_hint("军需簿里有啥") == "hd2data"


def test_detect_hint_maps_weapon_stat_questions_to_hd2data() -> None:
    assert detect_hd2_command_hint("鸟喷的穿甲几级") == "hd2data"
    assert detect_hd2_command_hint("这枪射速和弹匣怎么样") == "hd2data"
    assert detect_hd2_command_hint("电弧发射器数据") == "hd2data"
    assert detect_hd2_command_hint("伤害多少") is None


def test_prefetch_target_covers_entityless_commands() -> None:
    # 群聊里模型会嘴硬「已发」却不调用工具，无参强命令改由程序先查好。
    assert hd2_prefetch_target("看看dss") == ("dss", "")
    assert hd2_prefetch_target("民主空间站什么情况") == ("dss", "")
    # 多义词仍交给模型判断，不自动换卡。
    assert hd2_prefetch_target("这个月总览给我") is None
    assert hd2_prefetch_target("空间站好玩吗") is None
    assert hd2_prefetch_target("order") is None


def test_prefetch_target_prefers_entity_lookup() -> None:
    assert hd2_prefetch_target("电狗怎么样") == ("hd2data", "电狗")
    # 维基要模型自己挑条目名，程序不猜。
    assert hd2_prefetch_target("百科，制导手枪") is None


def test_detect_hint_requires_context_for_ambiguous_words() -> None:
    assert detect_hd2_command_hint("这单 order 了吗") is None
    assert detect_hd2_command_hint("map 函数怎么写") is None
    assert detect_hd2_command_hint("Steam 最近打折吗") is None
    assert detect_hd2_command_hint("帮我诊断一下网络") is None
    # 整句就是命令词，或句子里有 HD2 锚点时仍然认。
    assert detect_hd2_command_hint("order") == "order"
    assert detect_hd2_command_hint("诊断") == "hd2ping"
    assert detect_hd2_command_hint("Steam 上 HD2 打折吗") == "steam"


def test_detect_hint_maps_chinese_map_phrases() -> None:
    assert detect_hd2_command_hint("银河战争地图") == "map"
    assert detect_hd2_command_hint("银河地图") == "map"
    assert detect_hd2_command_hint("看看星图") == "map"
    assert detect_hd2_command_hint("银河星图") == "map"
    # 泛指的“地图”不再当作星图命令。
    assert detect_hd2_command_hint("看看地图") is None
    assert detect_hd2_command_hint("地图炮") is None


def test_detect_hint_requires_wiki_target() -> None:
    assert detect_hd2_command_hint("wiki 电弧发射器") == "wiki"
    assert detect_hd2_command_hint("维基 鸟喷") == "wiki"
    assert detect_hd2_command_hint("百科 电弧发射器") == "wiki"
    assert detect_hd2_command_hint("鸟喷百科") == "wiki"
    assert detect_hd2_command_hint("wiki") is None
    assert detect_hd2_command_hint("百科") is None
    assert detect_hd2_command_hint("百度百科怎么说") is None


def test_detect_hint_accepts_wiki_for_unofficial_names() -> None:
    # 新债卷条目不在本地词典里，命令式说法也要认成 wiki，不能落到数据卡。
    assert detect_hd2_command_hint("百科，制导手枪") == "wiki"
    assert detect_hd2_command_hint("百科 制导手枪") == "wiki"
    assert detect_hd2_command_hint("wiki P-33") == "wiki"
    # 制导手枪进俗称表后，数据问法也要能确定性命中。
    assert detect_hd2_entity_hint("制导手枪数据") == "制导手枪"
    # 只是提到百科、没有条目名的句子不算。
    assert detect_hd2_command_hint("维基百科上怎么说") is None
    assert detect_hd2_command_hint("维基百科") is None
    assert detect_hd2_command_hint("百科全书里写的") is None
    assert detect_hd2_command_hint("我查了百度百科") is None


def test_detect_hint_maps_wiki_official_names_of_weapons() -> None:
    # 2026-12-08 补齐的官方名/型号，问数据时必须有确定性命中。
    assert detect_hd2_entity_hint("野狼数据") == "野狼"
    assert detect_hd2_entity_hint("LIFT-850 喷射背包数据") == "LIFT-850 喷射背包"
    assert detect_hd2_entity_hint("千发百中“破裂者”面板") == "千发百中“破裂者”"
    assert detect_hd2_entity_hint("G-123 铝热弹数据") == "G-123 铝热弹"
    assert detect_hd2_entity_hint("中折式霰弹枪数据") == "中折式霰弹枪"
    assert detect_hd2_entity_hint("盾雷数据") == "盾雷"
    # 反坦克步枪等没有前缀的型号也能直接认（M7S/MA5C 不在原正则前缀里）。
    assert detect_hd2_entity_hint("M7S数据") == "M7S"


def test_detect_hint_two_char_official_names_need_anchor() -> None:
    # 两字官方名是日常词，单独问“怎么样”不认，避免误触。
    assert detect_hd2_entity_hint("野狼怎么样") is None
    assert detect_hd2_entity_hint("主宰怎么样") is None
    # 同一句话里带游戏锚点（打虫）才认。
    assert detect_hd2_entity_hint("野狼打虫怎么样") == "野狼"
    assert detect_hd2_entity_hint("主宰数据") == "主宰"


def test_detect_hint_every_keyword_resolves_to_its_command() -> None:
    from atri_qq_bot.llm_tools.hd2_intent import (
        HD2_CANONICAL_COMMANDS,
        _HD2_KEYWORD_HINTS,
    )

    for keyword, command in _HD2_KEYWORD_HINTS:
        assert detect_hd2_command_hint(keyword) == command
    assert {command for _, command in _HD2_KEYWORD_HINTS} <= set(
        HD2_CANONICAL_COMMANDS
    )


def test_detect_hint_returns_none_for_unrelated_text() -> None:
    assert detect_hd2_command_hint("今天天气真好") is None
    assert detect_hd2_command_hint("") is None


# ---------------------------------------------------------------------------
# 2. schema 门控
# ---------------------------------------------------------------------------


def _base_config(**overrides: Any) -> SimpleNamespace:
    values = dict(
        llm_tools_enabled=True,
        web_search_enabled=False,
        voice_tts_enabled=False,
        llm_agent_protocol_enabled=False,
        hd2_natural_language_enabled=True,
        max_tokens=1200,
    )
    values.update(overrides)
    return SimpleNamespace(**values)


def test_schema_exposes_tool_only_when_gate_open() -> None:
    names_closed = {
        t["function"]["name"]
        for t in available_tool_schemas(_base_config(), hd2_nl_allowed=False)
    }
    names_open = {
        t["function"]["name"]
        for t in available_tool_schemas(_base_config(), hd2_nl_allowed=True)
    }
    assert "query_helldivers" not in names_closed
    assert "query_helldivers" in names_open


def test_schema_hidden_when_config_disabled() -> None:
    names = {
        t["function"]["name"]
        for t in available_tool_schemas(
            _base_config(hd2_natural_language_enabled=False),
            hd2_nl_allowed=True,
        )
    }
    assert "query_helldivers" not in names


def test_schema_enum_matches_canonical_commands() -> None:
    tool = next(
        t
        for t in available_tool_schemas(_base_config(), hd2_nl_allowed=True)
        if t["function"]["name"] == "query_helldivers"
    )
    params = tool["function"]["parameters"]
    assert params["properties"]["command"]["enum"] == list(HD2_CANONICAL_COMMANDS)
    assert params["required"] == ["command"]


def test_schema_description_guides_loadout_reasoning() -> None:
    tool = next(
        t
        for t in available_tool_schemas(_base_config(), hd2_nl_allowed=True)
        if t["function"]["name"] == "query_helldivers"
    )
    description = tool["function"]["description"]
    # 配装/适用阵营问题：引导用 internal 静默查证真实数据、可连续调用，而非凭记忆
    assert "配装" in description
    assert "internal" in description
    assert "穿甲等级" in description
    # 名称纪律：禁止自造描述名，给出雷霆/电喷反例，并覆盖追问场景
    assert "名称纪律" in description
    assert "雷霆" in description
    assert "电弧散弹枪" in description


# ---------------------------------------------------------------------------
# 3. 引擎上下文工具路由
# ---------------------------------------------------------------------------


def _engine() -> AtriReplyEngine:
    config = BotConfig(
        bot_qq=100000001,
        host="127.0.0.1",
        port=8765,
        reply_mode="mention",
        openai_api_key="test-key",
        openai_base_url="https://example.com/v1",
        openai_model="test-model",
        temperature=0.6,
        max_tokens=350,
        chat_stream_enabled=False,
    )
    return AtriReplyEngine(config)


def test_engine_routes_query_to_injected_executor() -> None:
    engine = _engine()
    seen: list[tuple[str, str, str, str, bool, bool]] = []

    async def executor(
        conversation_id: str,
        command: str,
        argument: str,
        freshness: str = "auto",
        explicit: bool = True,
        internal: bool = False,
    ) -> str:
        seen.append(
            (conversation_id, command, argument, freshness, explicit, internal)
        )
        return "情报已就绪。"

    engine.set_hd2_tool_executor(executor)
    result = asyncio.run(
        engine._execute_context_tool(
            "private:1",
            "query_helldivers",
            {"command": "planet", "argument": "富源"},
            engine.config,
        )
    )
    assert result == "情报已就绪。"
    # 没传 freshness：标为“未表态”，由执行器按用户原话兜底；internal 默认 false。
    assert seen == [("private:1", "planet", "富源", "auto", False, False)]

    seen.clear()
    asyncio.run(
        engine._execute_context_tool(
            "private:1",
            "query_helldivers",
            {"command": "warfront", "argument": "终结族", "freshness": "latest"},
            engine.config,
        )
    )
    assert seen == [("private:1", "warfront", "终结族", "latest", True, False)]


def test_engine_reports_when_executor_missing() -> None:
    engine = _engine()  # 默认未注入执行器
    result = asyncio.run(
        engine._execute_context_tool(
            "private:1", "query_helldivers", {"command": "dashboard"}, engine.config
        )
    )
    assert "未启用" in result


def test_engine_reports_invalid_arguments() -> None:
    engine = _engine()

    async def executor(*_: Any) -> str:
        raise AssertionError("invalid args must not reach executor")

    engine.set_hd2_tool_executor(executor)
    result = asyncio.run(
        engine._execute_context_tool(
            "private:1", "query_helldivers", {"command": "planet"}, engine.config
        )
    )
    assert "参数无效" in result


def test_engine_reports_executor_exception() -> None:
    engine = _engine()

    async def executor(*_: Any) -> str:
        raise RuntimeError("boom")

    engine.set_hd2_tool_executor(executor)
    result = asyncio.run(
        engine._execute_context_tool(
            "private:1",
            "query_helldivers",
            {"command": "dashboard"},
            engine.config,
        )
    )
    assert "获取失败" in result


def test_contradiction_text_after_ready_card_is_rejected(monkeypatch) -> None:
    import httpx

    posts: list[dict[str, Any]] = []

    class FakeResponse:
        def __init__(self, payload: dict[str, Any]) -> None:
            self._payload = payload

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return self._payload

    def _tool_call_response() -> FakeResponse:
        return FakeResponse(
            {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": "call-hd2",
                                    "type": "function",
                                    "function": {
                                        "name": "query_helldivers",
                                        "arguments": json.dumps({"command": "dss"}),
                                    },
                                }
                            ],
                        },
                        "finish_reason": "tool_calls",
                    }
                ]
            }
        )

    def _text_response(text: str) -> FakeResponse:
        return FakeResponse(
            {
                "choices": [
                    {
                        "message": {"role": "assistant", "content": text},
                        "finish_reason": "stop",
                    }
                ]
            }
        )

    class FakeAsyncClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            return None

        async def __aenter__(self) -> "FakeAsyncClient":
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def post(
            self, url: str, headers: dict[str, str], json: dict[str, Any],
            timeout: Any = None,
        ) -> FakeResponse:
            posts.append(json)
            if len(posts) == 1:
                return _tool_call_response()
            if len(posts) == 2:
                return _text_response("查不到 DSS 现在停在哪")
            return _text_response("卡片来啦，自己看一眼")

    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)
    engine = _engine()

    async def executor(*_: Any) -> str:
        return "Helldivers 情报已就绪，会随本轮回复一起发出。"

    engine.set_hd2_tool_executor(executor)
    reply = asyncio.run(
        engine._reply_with_api("private:1", "看看 dss 的状态", None)
    )

    # 第 2 次的"查不到"被拒，第 3 次的正确引导才作为最终回复。
    assert reply == "卡片来啦，自己看一眼"
    assert len(posts) == 3


def test_metadata_only_reply_is_regenerated_with_real_content(monkeypatch) -> None:
    import httpx

    posts: list[dict[str, Any]] = []

    class FakeResponse:
        def __init__(self, text: str) -> None:
            self._text = text

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return {
                "choices": [
                    {
                        "message": {"role": "assistant", "content": self._text},
                        "finish_reason": "stop",
                    }
                ]
            }

    class FakeAsyncClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            return None

        async def __aenter__(self) -> "FakeAsyncClient":
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def post(
            self, url: str, headers: dict[str, str], json: dict[str, Any],
            timeout: Any = None,
        ) -> FakeResponse:
            posts.append(json)
            # 第 1 次：只有 @称呼/括号/时间标签的空壳回复；第 2 次：真正的问候。
            if len(posts) == 1:
                return FakeResponse("@天心 (steam好友码:46109848) [27分钟前]。")
            return FakeResponse("早呀，今天也要元气满满")

    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)
    engine = _engine()
    # 空内容的重试发生在 guarded_api 层（而非 runner 内部），故驱动该方法。
    reply = asyncio.run(engine._reply_with_guarded_api("private:1", "早呀", None))

    # 第 1 次空壳回复被拒，第 2 次重新生成出真实问候。
    assert reply == "早呀，今天也要元气满满"
    assert len(posts) == 2


# ---------------------------------------------------------------------------
# 4. server 执行器
# ---------------------------------------------------------------------------


def _server_harness(messages: Any) -> SimpleNamespace:
    async def handle(text: str, session_key: str) -> Any:
        handle.called_with = (text, session_key)  # type: ignore[attr-defined]
        return messages

    return SimpleNamespace(
        helldivers=SimpleNamespace(handle=handle),
        _pending_hd2_nl={},
    )


def test_server_executor_stores_intel_and_returns_guidance() -> None:
    outgoing = [SimpleNamespace(kind="image", content="/tmp/a.png")]
    harness = _server_harness(outgoing)
    result = asyncio.run(
        OneBotConnectionMixin._hd2_nl_executor(
            harness, "private:1", "planet", "富源"
        )
    )
    # 斜杠命令被正确重建并传给 bridge。
    assert harness.helldivers.handle.called_with == (  # type: ignore[attr-defined]
        "/planet 富源",
        "private:1",
    )
    assert harness._pending_hd2_nl == {"private:1": outgoing}
    assert "情报已就绪" in result


def test_server_executor_handles_empty_result() -> None:
    harness = _server_harness(None)
    result = asyncio.run(
        OneBotConnectionMixin._hd2_nl_executor(
            harness, "private:1", "dashboard", ""
        )
    )
    assert harness._pending_hd2_nl == {}
    assert "没有返回情报" in result


def test_server_executor_handles_bridge_exception() -> None:
    async def raise_handle(text: str, session_key: str) -> Any:
        raise RuntimeError("network down")

    harness = SimpleNamespace(
        helldivers=SimpleNamespace(handle=raise_handle),
        _pending_hd2_nl={},
    )
    result = asyncio.run(
        OneBotConnectionMixin._hd2_nl_executor(
            harness, "private:1", "dashboard", ""
        )
    )
    assert harness._pending_hd2_nl == {}
    assert "获取失败" in result


def _fact_harness(fact_text: str, messages: Any) -> SimpleNamespace:
    async def handle(text: str, session_key: str) -> Any:
        return messages

    async def get_arsenal_fact_text(query: str) -> str:
        get_arsenal_fact_text.called_with = query  # type: ignore[attr-defined]
        return fact_text

    service = SimpleNamespace(get_arsenal_fact_text=get_arsenal_fact_text)
    return SimpleNamespace(
        helldivers=SimpleNamespace(handle=handle, service=service),
        _pending_hd2_nl={},
    )


def test_hd2data_receipt_includes_arsenal_fact_text() -> None:
    outgoing = [SimpleNamespace(kind="image", content="/tmp/a.png")]
    fact = "【装备事实】主武器 · 野狼\n伤害 75 · 穿甲 中型"
    harness = _fact_harness(fact, outgoing)
    result = asyncio.run(
        OneBotConnectionMixin._hd2_nl_executor(
            harness, "private:1", "hd2data", "野狼"
        )
    )
    # service 以原始 argument 被调用
    assert (
        harness.helldivers.service.get_arsenal_fact_text.called_with  # type: ignore[attr-defined]
        == "野狼"
    )
    assert "本条目真实数据如下" in result
    assert fact in result
    # 数据已文本化，不再要求模型"不要复述"
    assert "不要复述卡片里的数据" not in result


def test_hd2data_fact_block_guides_faction_reasoning() -> None:
    outgoing = [SimpleNamespace(kind="image", content="/tmp/a.png")]
    fact = "【装备事实】主武器 · 磁轨炮\n穿甲 重型"
    harness = _fact_harness(fact, outgoing)
    result = asyncio.run(
        OneBotConnectionMixin._hd2_nl_executor(
            harness, "private:1", "hd2data", "磁轨炮"
        )
    )
    assert "本条目真实数据如下" in result
    # 配装/阵营推理引导：穿甲对照护甲、伤害类型对照阵营特点
    assert "穿甲等级对照敌人护甲等级" in result
    assert "伤害类型对照阵营特点" in result
    assert fact in result


def test_non_hd2data_command_skips_fact_text() -> None:
    outgoing = [SimpleNamespace(kind="image", content="/tmp/a.png")]
    harness = _fact_harness("不该出现", outgoing)
    result = asyncio.run(
        OneBotConnectionMixin._hd2_nl_executor(
            harness, "private:1", "planet", "富源"
        )
    )
    assert "本条目真实数据如下" not in result
    assert "不该出现" not in result


def test_hd2data_without_service_degrades_gracefully() -> None:
    # 旧替身没有 service 属性：fact 为空，情报回执仍正常
    outgoing = [SimpleNamespace(kind="image", content="/tmp/a.png")]
    harness = _server_harness(outgoing)
    result = asyncio.run(
        OneBotConnectionMixin._hd2_nl_executor(
            harness, "private:1", "hd2data", "野狼"
        )
    )
    assert "情报已就绪" in result
    assert "本条目真实数据如下" not in result


def test_hd2data_fact_failure_degrades_gracefully() -> None:
    async def handle(text: str, session_key: str) -> Any:
        return [SimpleNamespace(kind="image", content="/tmp/a.png")]

    async def broken_fact(query: str) -> str:
        raise RuntimeError("boom")

    harness = SimpleNamespace(
        helldivers=SimpleNamespace(
            handle=handle,
            service=SimpleNamespace(get_arsenal_fact_text=broken_fact),
        ),
        _pending_hd2_nl={},
    )
    result = asyncio.run(
        OneBotConnectionMixin._hd2_nl_executor(
            harness, "private:1", "hd2data", "野狼"
        )
    )
    # fact 拉取失败不影响情报图，回执降级为普通引导
    assert "情报已就绪" in result
    assert "本条目真实数据如下" not in result


# ---------------------------------------------------------------------------
# 5. freshness：默认复用、explicit latest 重抓
# ---------------------------------------------------------------------------


def test_normalize_hd2_freshness_falls_back_to_auto() -> None:
    assert normalize_hd2_freshness({"command": "warfront"}) == "auto"
    assert normalize_hd2_freshness({"freshness": ""}) == "auto"
    assert normalize_hd2_freshness({"freshness": "LATEST"}) == "latest"
    assert normalize_hd2_freshness({"freshness": 1}) == "auto"
    assert normalize_hd2_freshness({"freshness": "whatever"}) == "auto"
    assert "latest" in HD2_FRESHNESS_VALUES


def _reuse_harness(messages: Any) -> SimpleNamespace:
    calls: list[tuple[str, str, dict[str, Any]]] = []

    async def handle(text: str, session_key: str, *, realtime: bool = False) -> Any:
        calls.append((text, session_key, {"realtime": realtime}))
        return messages

    harness = SimpleNamespace(
        helldivers=SimpleNamespace(handle=handle),
        _pending_hd2_nl={},
        _hd2_intel_cache={},
        config=SimpleNamespace(hd2_intel_reuse_seconds=300),
    )
    harness.handle_calls = calls  # type: ignore[attr-defined]
    return harness


def test_executor_reuses_recent_result_without_refetch(tmp_path) -> None:
    image = tmp_path / "warfront.png"
    image.write_bytes(b"png")
    outgoing = [SimpleNamespace(kind="image", content=str(image))]
    harness = _reuse_harness(outgoing)

    first = asyncio.run(
        OneBotConnectionMixin._hd2_nl_executor(
            harness, "private:1", "warfront", "终结族", "auto"
        )
    )
    assert "情报已就绪" in first
    assert len(harness.handle_calls) == 1  # type: ignore[attr-defined]

    second = asyncio.run(
        OneBotConnectionMixin._hd2_nl_executor(
            harness, "private:1", "warfront", "终结族", "auto"
        )
    )
    # 复用：不重新抓取，但依旧把同一份结果挂到待发队列，用户看得到图。
    assert len(harness.handle_calls) == 1  # type: ignore[attr-defined]
    assert "已复用" in second
    assert harness._pending_hd2_nl == {"private:1": outgoing}


def test_executor_skips_echo_when_user_quotes_own_intel(tmp_path) -> None:
    """引用着机器人刚发的图时，复用命中也不该再补发同一张图。"""
    image = tmp_path / "warfront.png"
    image.write_bytes(b"png")
    outgoing = [SimpleNamespace(kind="image", content=str(image))]
    harness = _reuse_harness(outgoing)

    first = asyncio.run(
        OneBotConnectionMixin._hd2_nl_executor(
            harness, "private:1", "warfront", "终结族", "auto"
        )
    )
    assert "情报已就绪" in first

    # 上一轮结束时事件流程已经把待发情报消费掉（_send_pending_hd2_nl 会 pop）。
    harness._pending_hd2_nl.clear()

    # 这一轮用户在引用那张图（server_delivery 已打标记）。
    harness._quoted_own_intel_at = {"private:1": time.time()}
    echoed = asyncio.run(
        OneBotConnectionMixin._hd2_nl_executor(
            harness, "private:1", "warfront", "终结族", "auto"
        )
    )
    assert len(harness.handle_calls) == 1  # type: ignore[attr-defined]
    assert "不要重复发图" in echoed
    assert harness._pending_hd2_nl == {}

    # 用户明确要刷新时依旧真抓真发。
    refreshed = asyncio.run(
        OneBotConnectionMixin._hd2_nl_executor(
            harness, "private:1", "warfront", "终结族", "latest"
        )
    )
    assert len(harness.handle_calls) == 2  # type: ignore[attr-defined]
    assert "情报已就绪" in refreshed
    assert harness._pending_hd2_nl == {"private:1": outgoing}


def test_executor_echo_guard_expires_without_quote(tmp_path) -> None:
    """引用标记过期（或已清掉）后，复用照常把同一份结果发出去。"""
    image = tmp_path / "warfront.png"
    image.write_bytes(b"png")
    outgoing = [SimpleNamespace(kind="image", content=str(image))]
    harness = _reuse_harness(outgoing)

    asyncio.run(
        OneBotConnectionMixin._hd2_nl_executor(
            harness, "private:1", "warfront", "终结族", "auto"
        )
    )
    harness._quoted_own_intel_at = {"private:1": time.time() - 200}
    second = asyncio.run(
        OneBotConnectionMixin._hd2_nl_executor(
            harness, "private:1", "warfront", "终结族", "auto"
        )
    )
    assert len(harness.handle_calls) == 1  # type: ignore[attr-defined]
    assert "已复用" in second
    assert harness._pending_hd2_nl == {"private:1": outgoing}


def test_executor_refresh_hint_beats_auto_reuse(tmp_path) -> None:
    """引用着旧图却说“发张新的”：不能复用旧图，必须真抓一次。"""
    image = tmp_path / "warfront.png"
    image.write_bytes(b"png")
    outgoing = [SimpleNamespace(kind="image", content=str(image))]
    harness = _reuse_harness(outgoing)

    asyncio.run(
        OneBotConnectionMixin._hd2_nl_executor(
            harness, "private:1", "warfront", "终结族", "auto"
        )
    )
    harness._pending_hd2_nl.clear()

    harness._quoted_own_intel_at = {"private:1": time.time()}
    harness._hd2_turn_text = {"private:1": "这张太旧了，发张新的"}
    refreshed = asyncio.run(
        OneBotConnectionMixin._hd2_nl_executor(
            harness, "private:1", "warfront", "终结族", "auto", False
        )
    )
    assert len(harness.handle_calls) == 2  # type: ignore[attr-defined]
    assert harness.handle_calls[-1][2] == {"realtime": True}  # type: ignore[attr-defined]
    assert "情报已就绪" in refreshed
    assert harness._pending_hd2_nl == {"private:1": outgoing}


def test_executor_respects_explicit_auto_from_model(tmp_path) -> None:
    """模型显式说了 auto：不再用关键词改它的主意，照旧复用不发新图。"""
    image = tmp_path / "warfront.png"
    image.write_bytes(b"png")
    outgoing = [SimpleNamespace(kind="image", content=str(image))]
    harness = _reuse_harness(outgoing)

    asyncio.run(
        OneBotConnectionMixin._hd2_nl_executor(
            harness, "private:1", "warfront", "终结族", "auto", False
        )
    )
    harness._pending_hd2_nl.clear()

    harness._hd2_turn_text = {"private:1": "发张新的"}
    reused = asyncio.run(
        OneBotConnectionMixin._hd2_nl_executor(
            harness, "private:1", "warfront", "终结族", "auto", True
        )
    )
    assert len(harness.handle_calls) == 1  # type: ignore[attr-defined]
    assert "已复用" in reused
    assert harness._pending_hd2_nl == {"private:1": outgoing}


def test_executor_redisplay_hint_delivers_reused_image(tmp_path) -> None:
    """引用着图但明确说“再看一眼”：复用命中时图要发出来，不能被吞掉。"""
    image = tmp_path / "warfront.png"
    image.write_bytes(b"png")
    outgoing = [SimpleNamespace(kind="image", content=str(image))]
    harness = _reuse_harness(outgoing)

    asyncio.run(
        OneBotConnectionMixin._hd2_nl_executor(
            harness, "private:1", "warfront", "终结族", "auto"
        )
    )
    harness._pending_hd2_nl.clear()

    harness._quoted_own_intel_at = {"private:1": time.time()}
    harness._hd2_turn_text = {"private:1": "就刚才那张再看一眼"}
    again = asyncio.run(
        OneBotConnectionMixin._hd2_nl_executor(
            harness, "private:1", "warfront", "终结族", "auto"
        )
    )
    assert len(harness.handle_calls) == 1  # type: ignore[attr-defined]
    assert "已复用" in again
    assert harness._pending_hd2_nl == {"private:1": outgoing}


def test_has_explicit_hd2_freshness() -> None:
    assert not has_explicit_hd2_freshness({"command": "warfront", "argument": "终结族"})
    assert not has_explicit_hd2_freshness({"freshness": "  "})
    assert has_explicit_hd2_freshness({"freshness": "auto"})
    assert has_explicit_hd2_freshness({"freshness": "latest"})


def test_hd2_refresh_and_redisplay_hints() -> None:
    assert detect_hd2_refresh_hint("发张新的")
    assert detect_hd2_refresh_hint("刷新一下，要最新的")
    assert not detect_hd2_refresh_hint("都打完了又不打了，只剩8500人")
    assert detect_hd2_redisplay_hint("就刚才那张再看一眼")
    assert detect_hd2_redisplay_hint("再发一张")
    assert not detect_hd2_redisplay_hint("这数据真难看")


def test_executor_treats_faction_aliases_as_same_request(tmp_path) -> None:
    """终结族 / Terminids 是同一个阵营：第二次不该换写法就重抓一张。"""
    image = tmp_path / "warfront.png"
    image.write_bytes(b"png")
    outgoing = [SimpleNamespace(kind="image", content=str(image))]
    harness = _reuse_harness(outgoing)

    asyncio.run(
        OneBotConnectionMixin._hd2_nl_executor(
            harness, "private:1", "warfront", "终结族", "auto"
        )
    )
    harness._pending_hd2_nl.clear()

    second = asyncio.run(
        OneBotConnectionMixin._hd2_nl_executor(
            harness, "private:1", "warfront", "Terminids", "auto"
        )
    )
    assert len(harness.handle_calls) == 1  # type: ignore[attr-defined]
    assert "已复用" in second
    assert harness._pending_hd2_nl == {"private:1": outgoing}


def test_executor_suppresses_echo_even_when_it_would_refetch(tmp_path) -> None:
    """缓存过期/写法不同也不会绕过拦截：引用着那张图吐槽时一律不再补图。"""
    image = tmp_path / "warfront.png"
    image.write_bytes(b"png")
    outgoing = [SimpleNamespace(kind="image", content=str(image))]
    harness = _reuse_harness(outgoing)

    asyncio.run(
        OneBotConnectionMixin._hd2_nl_executor(
            harness, "private:1", "warfront", "终结族", "auto"
        )
    )
    harness._pending_hd2_nl.clear()
    # 缓存作废：正常情况这里会真抓一次并补一张新图。
    harness._hd2_intel_cache.clear()

    harness._quoted_own_intel_at = {"private:1": time.time()}
    harness._hd2_turn_text = {"private:1": "都快打完了又不打了，只剩8500人"}
    echoed = asyncio.run(
        OneBotConnectionMixin._hd2_nl_executor(
            harness, "private:1", "warfront", "Terminids", "auto", False
        )
    )
    assert len(harness.handle_calls) == 1  # type: ignore[attr-defined]
    assert "不要重复发图" in echoed
    assert harness._pending_hd2_nl == {}


def test_executor_keeps_other_faction_image_when_quoting(tmp_path) -> None:
    """引用终结族战线图、却要看光能者：这是另一张图，必须照常出。"""
    image = tmp_path / "warfront.png"
    image.write_bytes(b"png")
    outgoing = [SimpleNamespace(kind="image", content=str(image))]
    harness = _reuse_harness(outgoing)

    asyncio.run(
        OneBotConnectionMixin._hd2_nl_executor(
            harness, "private:1", "warfront", "终结族", "auto"
        )
    )
    harness._pending_hd2_nl.clear()

    harness._quoted_own_intel_at = {"private:1": time.time()}
    harness._hd2_turn_text = {"private:1": "这张终结族的看腻了，来张光能者的"}
    other = asyncio.run(
        OneBotConnectionMixin._hd2_nl_executor(
            harness, "private:1", "warfront", "光能者", "auto", False
        )
    )
    assert len(harness.handle_calls) == 2  # type: ignore[attr-defined]
    assert "情报已就绪" in other
    assert harness._pending_hd2_nl == {"private:1": outgoing}


def test_normalize_hd2_entity_aliases() -> None:
    # 战线：直接复用 bridge 的阵营别名表，中文俗称与英文都归一。
    for alias in (" 终结族 ", "终结虫", "虫族", "虫子", "东线", "Terminids", "terminid", "bugs"):
        assert normalize_hd2_entity("warfront", alias) == "terminids"
    for alias in ("机器人", "自动机", "铁卫", "西线", "bot", "bots", "Automaton"):
        assert normalize_hd2_entity("warfront", alias) == "automaton"
    for alias in ("光能", "光能者", "南线", "illuminate", "squids"):
        assert normalize_hd2_entity("warfront", alias) == "illuminate"
    for alias in ("超级地球", "super earth", "人类", "humans"):
        assert normalize_hd2_entity("warfront", alias) == "humans"
    # 不认识的写法原样保留，不要硬并到某个阵营上。
    assert normalize_hd2_entity("warfront", "虚空族") == "虚空族"


def test_executor_receipt_names_the_faction_for_the_model(tmp_path) -> None:
    """模型看不到图片，回执里必须告诉它这一轮是哪条战线。"""
    image = tmp_path / "warfront.png"
    image.write_bytes(b"png")
    harness = _reuse_harness([SimpleNamespace(kind="image", content=str(image))])

    receipt = asyncio.run(
        OneBotConnectionMixin._hd2_nl_executor(
            harness, "private:1", "warfront", "东线", "auto"
        )
    )
    assert "阵营：终结族 / Terminids" in receipt
    # 别的命令不该被塞进阵营标签。
    assert hd2_entity_label("dss", "") == ""
    assert hd2_entity_label("planet", "erataprime") == ""


def test_normalize_hd2_planet_entity_collapses_names() -> None:
    # 同一颗星球：英文、下划线 slug、官方中文译名、Companion 链接都同一个键。
    assert normalize_hd2_entity("planet", "Erata Prime") == "erataprime"
    assert normalize_hd2_entity("planet", "erata_prime") == "erataprime"
    assert normalize_hd2_entity("planet", " 艾拉特主星 ") == "erataprime"
    assert (
        normalize_hd2_entity("planet", "https://hellpad.example/planets/erata_prime_(283)")
        == "erataprime"
    )
    # 中文译名撞车的星球（正式星与 Void 副本同名）不合并，原样保留。
    assert normalize_hd2_entity("planet", "哈卓毕亚斯") == "哈卓毕亚斯"
    # 编号的几种写法同一个键（行星名 → 编号仍无法互相归一，见 docstring）。
    for alias in ("283", "行星 283", "283号", "#283", "planet 283"):
        assert normalize_hd2_entity("planet", alias) == "283"
    # wiki / hd2data 是模糊关键词，没有唯一实体，只做空白与大小写归一。
    assert normalize_hd2_entity("wiki", " 电磁 轨道炮 ") == "电磁轨道炮"


def test_executor_latest_forces_refetch_with_realtime(tmp_path) -> None:
    image = tmp_path / "warfront.png"
    image.write_bytes(b"png")
    outgoing = [SimpleNamespace(kind="image", content=str(image))]
    harness = _reuse_harness(outgoing)

    asyncio.run(
        OneBotConnectionMixin._hd2_nl_executor(
            harness, "private:1", "warfront", "终结族", "auto"
        )
    )
    asyncio.run(
        OneBotConnectionMixin._hd2_nl_executor(
            harness, "private:1", "warfront", "终结族", "latest"
        )
    )
    assert len(harness.handle_calls) == 2  # type: ignore[attr-defined]
    assert harness.handle_calls[-1][2] == {"realtime": True}  # type: ignore[attr-defined]


def test_executor_skips_reuse_when_image_file_is_gone(tmp_path) -> None:
    image = tmp_path / "warfront.png"
    image.write_bytes(b"png")
    outgoing = [SimpleNamespace(kind="image", content=str(image))]
    harness = _reuse_harness(outgoing)

    asyncio.run(
        OneBotConnectionMixin._hd2_nl_executor(
            harness, "private:1", "warfront", "终结族", "auto"
        )
    )
    image.unlink()
    result = asyncio.run(
        OneBotConnectionMixin._hd2_nl_executor(
            harness, "private:1", "warfront", "终结族", "auto"
        )
    )
    # 文件没了就不能复用，必须重新抓一次。
    assert len(harness.handle_calls) == 2  # type: ignore[attr-defined]
    assert "情报已就绪" in result


def test_executor_reuse_expires_after_window(tmp_path, monkeypatch) -> None:
    image = tmp_path / "warfront.png"
    image.write_bytes(b"png")
    outgoing = [SimpleNamespace(kind="image", content=str(image))]
    harness = _reuse_harness(outgoing)

    asyncio.run(
        OneBotConnectionMixin._hd2_nl_executor(
            harness, "private:1", "warfront", "终结族", "auto"
        )
    )
    # 把缓存时间戳挪到窗口之外。
    key = ("private:1", "warfront", "terminids")
    harness._hd2_intel_cache[key] = (time.time() - 400, outgoing)
    asyncio.run(
        OneBotConnectionMixin._hd2_nl_executor(
            harness, "private:1", "warfront", "终结族", "auto"
        )
    )
    assert len(harness.handle_calls) == 2  # type: ignore[attr-defined]


def test_schema_exposes_freshness_parameter() -> None:
    config = BotConfig(
        bot_qq=100000001,
        host="127.0.0.1",
        port=8765,
        reply_mode="mention",
        openai_api_key="test-key",
        openai_base_url="https://example.com/v1",
        openai_model="test-model",
        temperature=0.6,
        max_tokens=350,
        chat_stream_enabled=False,
    )
    schemas = available_tool_schemas(config, hd2_nl_allowed=True)
    by_name = {item["function"]["name"]: item for item in schemas}
    params = by_name["query_helldivers"]["function"]["parameters"]["properties"]
    assert params["freshness"]["enum"] == ["auto", "latest"]
    assert "freshness" not in by_name["query_helldivers"]["function"]["parameters"]["required"]


def test_internal_true_returns_fact_without_sending_image() -> None:
    fact = "【装备事实】主武器 · 高燃“破裂者”\n伤害 180 · 穿甲 轻型 · 玩家俗称: 火喷"
    harness = _fact_harness(
        fact, [SimpleNamespace(kind="image", content="/tmp/a.png")]
    )
    result = asyncio.run(
        OneBotConnectionMixin._hd2_nl_executor(
            harness, "private:1", "hd2data", "火喷", "auto", True, True
        )
    )
    # 静默查证以原始关键词调用事实文本
    assert (
        harness.helldivers.service.get_arsenal_fact_text.called_with  # type: ignore[attr-defined]
        == "火喷"
    )
    # 不渲染、不发图：待发队列保持为空
    assert harness._pending_hd2_nl == {}
    assert fact in result
    assert "不会给用户发" in result


def test_internal_true_missing_entry_blocks_recommendation() -> None:
    harness = _fact_harness(
        "❌ 未找到与“粘性炸弹”匹配的装备或敌人。", None
    )
    result = asyncio.run(
        OneBotConnectionMixin._hd2_nl_executor(
            harness, "private:1", "hd2data", "粘性炸弹", "auto", True, True
        )
    )
    assert harness._pending_hd2_nl == {}
    assert "不要把它写进推荐" in result


def test_internal_true_rejects_non_hd2data_command() -> None:
    harness = _fact_harness("不应被使用", None)
    result = asyncio.run(
        OneBotConnectionMixin._hd2_nl_executor(
            harness, "private:1", "warfront", "东线", "auto", True, True
        )
    )
    assert harness._pending_hd2_nl == {}
    assert "仅支持 hd2data" in result


def test_schema_exposes_internal_parameter() -> None:
    config = BotConfig(
        bot_qq=100000001,
        host="127.0.0.1",
        port=8765,
        reply_mode="mention",
        openai_api_key="test-key",
        openai_base_url="https://example.com/v1",
        openai_model="test-model",
        temperature=0.6,
        max_tokens=350,
        chat_stream_enabled=False,
    )
    schemas = available_tool_schemas(config, hd2_nl_allowed=True)
    by_name = {item["function"]["name"]: item for item in schemas}
    query = by_name["query_helldivers"]["function"]
    assert query["parameters"]["properties"]["internal"]["type"] == "boolean"
    assert "internal" not in query["parameters"]["required"]


def test_full_server_construction_keeps_hd2_methods(tmp_path: Any) -> None:
    # 回归守护：模块级辅助函数不得打断类定义，否则 __init__ 会因找不到
    # _hd2_push_sender 在启动期崩溃，服务无法监听 8765（NapCat 报 ECONNREFUSED）。
    config = BotConfig(
        bot_qq=100000001,
        host="127.0.0.1",
        port=8765,
        reply_mode="mention",
        openai_api_key="test-key",
        openai_base_url="https://example.com/v1",
        openai_model="test-model",
        temperature=0.6,
        max_tokens=350,
        memory_path=tmp_path / "memory.json",
        voice_tts_enabled=False,
    )
    server = OneBotServer(config, AtriReplyEngine(config))
    assert callable(server._hd2_push_sender)
    assert callable(server._hd2_nl_executor)


def test_detect_entity_hint_accepts_nickname_code_and_bare_name() -> None:
    assert detect_hd2_entity_hint("鸟喷的穿甲几级") == "鸟喷"
    assert detect_hd2_entity_hint("鸟喷伤害多少") == "鸟喷"
    assert detect_hd2_entity_hint("鸟喷") == "鸟喷"
    assert detect_hd2_entity_hint("SG-225SP 怎么样") == "SG-225SP"


def test_detect_entity_hint_ignores_casual_mentions() -> None:
    assert detect_hd2_entity_hint("鸟喷真好玩") is None
    assert detect_hd2_entity_hint("今天天气真好") is None
    assert detect_hd2_entity_hint("") is None


def test_detect_entity_hint_accepts_official_names() -> None:
    # 官方中文名不在俗称表里，但用户最常直接用游戏里的正式名提问。
    assert detect_hd2_entity_hint("电弧发射器数据") == "电弧发射器"
    assert detect_hd2_entity_hint("电弧发射器") == "电弧发射器"
    assert detect_hd2_entity_hint("机炮数据") == "机炮"
    assert detect_hd2_entity_hint("HD2 机炮怎么样") == "机炮"


def test_detect_entity_hint_accepts_apex_but_not_the_other_game() -> None:
    # Apex 是 AMW-20 的英文名；与《Apex 英雄》同名，需要锚点区分。
    assert detect_hd2_entity_hint("Apex") == "Apex"
    assert detect_hd2_entity_hint("Apex 数据") == "Apex"
    assert detect_hd2_entity_hint("Apex 是什么武器") == "Apex"
    assert detect_hd2_entity_hint("Apex 英雄怎么样") is None
    # 官方中文名“尖峰”应该可用。
    assert detect_hd2_entity_hint("尖峰数据") == "尖峰"


def test_detect_entity_hint_keeps_short_official_names_guarded() -> None:
    # 两字官方名与日常词重叠时，没有游戏/数值锚点就不认。
    assert detect_hd2_entity_hint("热狗多少钱") is None
    assert detect_hd2_entity_hint("这数据不对") is None
    assert detect_hd2_entity_hint("纪元数据") == "纪元"
