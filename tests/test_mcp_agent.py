"""AgentLoop 与 MCP 集成测试：刷新钩子、映射工具的端到端闭环与失败隔离。"""

from __future__ import annotations

import json

from agent.loop import AgentLoop
from llm.base import LLMResponse
from llm.fake import FakeLLMClient, call, tool_call_response
from mcp_source import (
    FakeMCPClient,
    MCPConfig,
    MCPConnectionError,
    MCPHost,
    normalize_input_schema,
    version_from_signature,
)
from tool_runtime.capability import CapabilityProfile
from tool_runtime.catalog import ToolCatalog
from tool_runtime.errors import ToolErrorCode
from tool_runtime.registry import ToolRegistry
from tool_runtime.runtime import ToolRuntime

from .conftest import run
from .mcp_helpers import (
    ECHO_SCHEMA,
    ECHO_SCHEMA_V2,
    MCP_TOOL,
    FakeClock,
    make_ctx,
    server_config,
    tool_info,
)


def _setup(*, ttl_s: float = 300.0, server_overrides: dict | None = None):
    """启动带单个 MCP server 的宿主，返回 (clock, registry, client, host, catalog, profile, runtime)。"""
    clock = FakeClock()
    registry = ToolRegistry(clock=clock)
    client = FakeMCPClient("demo", [tool_info("echo")])
    params = {"ttl_s": ttl_s}
    params.update(server_overrides or {})
    cfg = server_config(**params)
    # 注入带基础能力面的 catalog：Host 的 overlay/版本治理与刷新协调都交给它
    catalog = ToolCatalog(registry=registry, base_profiles={"ops": CapabilityProfile(name="ops", tools={})})
    host = MCPHost(registry, MCPConfig(servers=(cfg,)), lambda _cfg: client, catalog=catalog)
    catalog.add_refresher(host)
    run(host.start())
    profile = catalog.profile("ops")
    runtime = ToolRuntime(registry=registry)
    return clock, registry, client, host, catalog, profile, runtime


def test_agent_loop_executes_mapped_mcp_tool_end_to_end() -> None:
    """模型只能看到映射后的工具 schema（无 source/ttl/handler），结果经 Runtime 回喂。"""
    _clock, registry, client, host, _catalog, profile, runtime = _setup()
    try:
        script = [
            tool_call_response(call("c1", MCP_TOOL, '{"text": "hello"}'), content="调用 MCP 工具。"),
            LLMResponse(content="已调用 MCP 工具。"),
        ]
        llm = FakeLLMClient(script=script)
        loop = AgentLoop(
            llm=llm,
            registry=registry,
            runtime=runtime,
            profile=profile,
            max_turns=3,
            tool_refresher=host,
        )
        ctx = make_ctx(permissions={"tool.mcp.demo.call"})
        result = run(loop.run("你好", ctx))

        assert result.terminated_reason == "final_answer"
        assert result.answer == "已调用 MCP 工具。"
        assert result.turns == 2
        assert [item.ok for item in result.tool_results] == [True]
        assert [m["role"] for m in result.messages] == ["system", "user", "assistant", "tool", "assistant"]

        payload = json.loads(result.messages[3]["content"])
        assert payload["ok"] is True
        assert payload["tool"] == MCP_TOOL
        assert payload["data"]["content"] == [{"type": "text", "text": "called echo"}]
        assert client.call_calls == [("echo", {"text": "hello"})]

        tools = llm.calls[0]["tools"]
        assert [tool["function"]["name"] for tool in tools] == [MCP_TOOL]
        assert "additionalProperties" not in tools[0]["function"]["parameters"]
        dumped = json.dumps(tools, ensure_ascii=False)
        for forbidden in ("ttl", "source", "original_name", "transport", "handler", "Handler"):
            assert forbidden not in dumped
    finally:
        run(host.aclose())


def test_agent_loop_refreshes_expired_tool_before_snapshot() -> None:
    """TTL 到期后不手动刷新：AgentLoop 在 build_snapshot 前调用 host.ensure_fresh 恢复工具。"""
    clock, registry, client, host, _catalog, profile, runtime = _setup(ttl_s=10.0)
    try:
        clock.advance(10.0)
        script = [
            tool_call_response(call("c1", MCP_TOOL, '{"text": "hi"}')),
            LLMResponse(content="完成"),
        ]
        llm = FakeLLMClient(script=script)
        loop = AgentLoop(
            llm=llm,
            registry=registry,
            runtime=runtime,
            profile=profile,
            max_turns=3,
            tool_refresher=host,
        )
        ctx = make_ctx(permissions={"tool.mcp.demo.call"})
        result = run(loop.run("hi", ctx))

        # 钩子在第一次快照前就触发了刷新（初始 1 次 + 刷新 1 次）
        assert client.list_calls == 2
        assert [tool["function"]["name"] for tool in llm.calls[0]["tools"]] == [MCP_TOOL]
        assert result.terminated_reason == "final_answer"
        assert result.tool_results[0].ok is True
        assert client.call_calls == [("echo", {"text": "hi"})]
    finally:
        run(host.aclose())


def test_agent_loop_without_refresher_hides_expired_tool() -> None:
    """对照：未注入 refresher 时，过期工具保持不可见，模型硬调用得到 TOOL_NOT_AVAILABLE。"""
    clock, registry, _client, host, _catalog, profile, runtime = _setup(ttl_s=10.0)
    try:
        clock.advance(10.0)
        script = [
            tool_call_response(call("c1", MCP_TOOL, '{"text": "hi"}')),
            LLMResponse(content="工具不可用。"),
        ]
        llm = FakeLLMClient(script=script)
        loop = AgentLoop(llm=llm, registry=registry, runtime=runtime, profile=profile, max_turns=3)
        result = run(loop.run("hi", make_ctx(permissions={"tool.mcp.demo.call"})))

        assert llm.calls[0]["tools"] == []
        assert result.tool_results[0].ok is False
        assert result.tool_results[0].error.code is ToolErrorCode.TOOL_NOT_AVAILABLE
        assert result.terminated_reason == "final_answer"
    finally:
        run(host.aclose())


def test_agent_loop_calls_tool_refresher_every_turn() -> None:
    """自定义 ToolRefresher 协议：每轮构建快照前都会被调用（两轮 => 两次）。"""

    class _CountingRefresher:
        def __init__(self) -> None:
            self.calls = 0

        async def ensure_fresh(self) -> None:
            self.calls += 1

    refresher = _CountingRefresher()
    registry = ToolRegistry()
    script = [
        tool_call_response(call("c1", "any_tool", "{}")),
        LLMResponse(content="done"),
    ]
    llm = FakeLLMClient(script=script)
    profile = CapabilityProfile(name="ops", tools={})
    loop = AgentLoop(
        llm=llm,
        registry=registry,
        runtime=ToolRuntime(registry=registry),
        profile=profile,
        max_turns=3,
        tool_refresher=refresher,
    )
    result = run(loop.run("hi", make_ctx()))

    assert result.terminated_reason == "final_answer"
    assert result.turns == 2
    assert refresher.calls == 2


def test_agent_loop_survives_refresh_failure() -> None:
    """刷新失败不中断循环：过期工具按不可见处理，循环仍能拿到最终回答。"""
    clock, registry, client, host, _catalog, profile, runtime = _setup(ttl_s=10.0)
    try:
        clock.advance(10.0)
        client.list_error = MCPConnectionError("down")
        llm = FakeLLMClient(script=[LLMResponse(content="MCP 暂不可用，请稍后再试。")])
        loop = AgentLoop(
            llm=llm,
            registry=registry,
            runtime=runtime,
            profile=profile,
            max_turns=3,
            tool_refresher=host,
        )
        result = run(loop.run("hi", make_ctx(permissions={"tool.mcp.demo.call"})))

        assert client.list_calls == 2
        assert result.terminated_reason == "final_answer"
        assert result.answer == "MCP 暂不可用，请稍后再试。"
        assert llm.calls[0]["tools"] == []
        assert host.is_started is True
    finally:
        run(host.aclose())


def test_catalog_dynamic_profile_picks_up_repin_without_replacing_loop_profile() -> None:
    """接入 catalog：schema 变化 repin 后下一轮自动用新钉版，loop.profile 无需手动替换。"""
    clock, registry, client, host, catalog, profile, runtime = _setup(
        ttl_s=10.0, server_overrides={"on_schema_change": "repin"}
    )
    try:
        v1 = version_from_signature(normalize_input_schema(ECHO_SCHEMA))
        v2 = version_from_signature(normalize_input_schema(ECHO_SCHEMA_V2))
        assert v2 != v1

        # TTL 到期且远端 schema 变化：本轮刷新会注册 v2、退役 v1 并把 overlay repin 到 v2
        clock.advance(10.0)
        client.tools = [tool_info("echo", schema=ECHO_SCHEMA_V2)]
        llm = FakeLLMClient(script=[LLMResponse(content="完成")])
        # 不传 tool_refresher：由 catalog 承担 ensure_fresh；profile 每轮从 catalog 动态解析
        loop = AgentLoop(
            llm=llm,
            registry=registry,
            runtime=runtime,
            profile=profile,
            max_turns=3,
            catalog=catalog,
        )
        result = run(loop.run("hi", make_ctx(permissions={"tool.mcp.demo.call"})))

        assert result.terminated_reason == "final_answer"
        assert client.list_calls == 2  # 初始 1 次 + 本轮刷新 1 次
        # 静态 profile 仍钉在旧版本，但本轮快照已看不到旧版本（被 catalog 动态解析成新钉版）
        assert loop.profile.pinned_version(MCP_TOOL) == v1
        assert profile.pinned_version(MCP_TOOL) == v1
        assert catalog.overlays == {"ops": {MCP_TOOL: v2}}
        tools = llm.calls[0]["tools"]
        assert [tool["function"]["name"] for tool in tools] == [MCP_TOOL]
        assert "loud" in tools[0]["function"]["parameters"]["properties"]
    finally:
        run(host.aclose())
