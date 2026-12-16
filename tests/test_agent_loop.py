"""AgentLoop 闭环测试：用 Fake LLM 验证消息序列、tool_call_id 配对与轮次控制。"""

from __future__ import annotations

import json

from agent.loop import AgentLoop
from llm.adapter import assistant_message, to_tool_calls
from llm.base import LLMResponse
from llm.fake import FakeLLMClient, call, tool_call_response
from tools import DEFAULT_PROFILES, build_default_registry
from tool_runtime.context import ToolContext
from tool_runtime.runtime import ToolRuntime

from .conftest import run


def _build(data_root, script, max_turns: int = 5):
    """用 Fake LLM 组装一套可测的闭环组件（客服视角：weather + db）。

    参数:
        data_root: 租户数据根目录（已建好默认租户库）。
        script: 按轮次排列的假响应。
        max_turns: 最大轮次。

    返回:
        (llm, loop, registry, ctx)，llm 用于断言“发给模型的内容”。
    """
    registry = build_default_registry(data_root)
    runtime = ToolRuntime(registry=registry)
    llm = FakeLLMClient(script=script)
    profile = DEFAULT_PROFILES["customer_service"]
    loop = AgentLoop(
        llm=llm,
        registry=registry,
        runtime=runtime,
        profile=profile,
        max_turns=max_turns,
    )
    ctx = ToolContext(
        user_id="tester",
        tenant_id="demo-tenant",
        role="customer_service",
        profile_name=profile.name,
        permissions=frozenset({"tool.weather.read", "tool.db.read"}),
    )
    return llm, loop, registry, ctx


def test_full_closed_loop_message_sequence(data_root) -> None:
    """一轮内两个工具调用：验证消息序列、tool_call_id 配对与结果回喂。"""
    script = [
        tool_call_response(
            call("c1", "weather_get_weather", '{"city": "北京"}'),
            call("c2", "db_query", '{"sql": "SELECT COUNT(*) AS n FROM users"}'),
            content="我同时查两件事。",
        ),
        LLMResponse(content="北京 6°C，users 表 5 行。"),
    ]
    llm, loop, registry, ctx = _build(data_root, script)
    result = run(loop.run("北京天气和用户数", ctx))

    assert result.terminated_reason == "final_answer"
    assert result.answer == "北京 6°C，users 表 5 行。"
    assert result.turns == 2
    assert [r.ok for r in result.tool_results] == [True, True]

    # 消息顺序必须是：system -> user -> assistant(tool_calls) -> tool -> tool -> assistant
    roles = [m["role"] for m in result.messages]
    assert roles == ["system", "user", "assistant", "tool", "tool", "assistant"]

    # assistant.tool_calls 与两条 tool 消息的 id 必须严格对应
    assistant = result.messages[2]
    assert [item["id"] for item in assistant["tool_calls"]] == ["c1", "c2"]
    assert result.messages[3]["tool_call_id"] == "c1"
    assert result.messages[4]["tool_call_id"] == "c2"
    assert result.messages[3]["name"] == "weather_get_weather"

    payload = json.loads(result.messages[3]["content"])
    assert payload["ok"] is True
    assert payload["data"]["city"] == "北京"


def test_llm_only_sees_schemas(data_root) -> None:
    """传给模型的 tools 只能是 schema，不能出现 handler 等实现细节。"""
    script = [LLMResponse(content="不需要工具")]
    llm, loop, registry, ctx = _build(data_root, script)
    run(loop.run("你好", ctx))

    tools = llm.calls[0]["tools"]
    assert {tool["function"]["name"] for tool in tools} == {"weather_get_weather", "db_query"}
    dumped = json.dumps(tools, ensure_ascii=False)
    assert "handler" not in dumped.lower()
    assert "WeatherHandler" not in dumped


def test_tool_failure_is_fed_back_and_loop_continues(data_root) -> None:
    """工具失败不中断循环：结构化错误会回喂模型，模型可换参数重试。"""
    script = [
        tool_call_response(call("bad", "weather_get_weather", '{"city": "火星"}')),
        tool_call_response(call("good", "weather_get_weather", '{"city": "上海"}')),
        LLMResponse(content="上海多云。"),
    ]
    llm, loop, registry, ctx = _build(data_root, script)
    result = run(loop.run("天气", ctx))

    assert result.turns == 3
    assert result.tool_results[0].ok is False
    assert result.tool_results[0].error.code.value == "BUSINESS_ERROR"
    assert result.tool_results[1].ok is True

    # 第二轮 LLM 应当看到第一条 tool 消息中的结构化错误
    second_call_messages = llm.calls[1]["messages"]
    tool_messages = [m for m in second_call_messages if m["role"] == "tool"]
    assert tool_messages[0]["tool_call_id"] == "bad"
    assert json.loads(tool_messages[0]["content"])["error"]["code"] == "BUSINESS_ERROR"


def test_disabled_tool_returns_structured_error_to_model(data_root) -> None:
    """已停用工具即使被模型点名，也只返回统一的 TOOL_NOT_AVAILABLE，循环能正常结束。"""
    script = [
        tool_call_response(call("c9", "db_query", '{"sql": "SELECT 1"}')),
        LLMResponse(content="数据库工具不可用，请稍后再试。"),
    ]
    llm, loop, registry, ctx = _build(data_root, script)
    registry.disable("db_query", reason="运维停机")
    result = run(loop.run("查一下", ctx))

    # 族级停用后快照不再包含它；模型点名也只得到“不可用”，不暴露停用原因
    assert result.tool_results[0].ok is False
    assert result.tool_results[0].error.code.value == "TOOL_NOT_AVAILABLE"
    assert "disabled_reason" not in result.tool_results[0].error.details
    assert result.terminated_reason == "final_answer"


def test_capability_surface_hides_ops_tool_from_customer_service(data_root) -> None:
    """客服能力面下模型甚至看不到运维工具；硬要调用也只得到 TOOL_NOT_AVAILABLE。"""
    script = [
        tool_call_response(call("ops1", "ops_service_status", '{"service": "payment-api"}')),
        LLMResponse(content="我无法查看运维服务状态。"),
    ]
    llm, loop, registry, ctx = _build(data_root, script)
    result = run(loop.run("看下 payment-api 状态", ctx))

    # 第一轮下发给模型的 tools 里就没有运维工具
    names = {tool["function"]["name"] for tool in llm.calls[0]["tools"]}
    assert "ops_service_status" not in names
    assert names == {"weather_get_weather", "db_query"}
    assert result.tool_results[0].error.code.value == "TOOL_NOT_AVAILABLE"


def test_max_turns_terminates(data_root) -> None:
    """模型持续要求调工具时，达到 max_turns 必须停住，不能无限循环。"""
    looping = [tool_call_response(call(f"c{i}", "weather_get_weather", '{"city": "北京"}')) for i in range(10)]
    llm, loop, registry, ctx = _build(data_root, looping, max_turns=2)
    result = run(loop.run("无限调用", ctx))
    assert result.terminated_reason == "max_turns"
    assert result.turns == 2


def test_adapter_preserves_ids_roundtrip() -> None:
    """适配层往返：tool_call_id / snapshot_id / arguments 都不能被改写。"""
    response = LLMResponse(tool_calls=[call("id-1", "t", '{"a": 1}')], content=None)
    calls = to_tool_calls(response, "snap-1")
    assert calls[0].tool_call_id == "id-1"
    assert calls[0].snapshot_id == "snap-1"
    message = assistant_message(response)
    assert message["tool_calls"][0]["id"] == "id-1"
    assert message["tool_calls"][0]["function"]["arguments"] == '{"a": 1}'
