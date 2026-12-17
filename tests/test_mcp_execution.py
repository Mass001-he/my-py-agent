"""MCP 工具经 Runtime 执行测试：外部 schema 校验、权限/风险、错误映射、结果归一化、超时、截断。"""

from __future__ import annotations

import json

from mcp_source import (
    FakeMCPClient,
    MCPCallResult,
    MCPConfig,
    MCPConnectionError,
    MCPHost,
    MCPInvalidParamsError,
    MCPProtocolError,
    normalize_input_schema,
    version_from_signature,
)
from tool_runtime.capability import CapabilityProfile
from tool_runtime.catalog import ToolCatalog
from tool_runtime.errors import ToolErrorCode
from tool_runtime.models import RiskLevel, ToolCall
from tool_runtime.registry import ToolRegistry
from tool_runtime.runtime import ToolRuntime

from .conftest import run
from .mcp_helpers import (
    ECHO_SCHEMA,
    MCP_TOOL,
    FakeClock,
    make_ctx,
    server_config,
    tool_info,
)


def _setup(*, server_overrides: dict | None = None, call_impl=None):
    """启动单 server 宿主并返回 (registry, client, host, profile)。"""
    clock = FakeClock()
    registry = ToolRegistry(clock=clock)
    client = FakeMCPClient("demo", [tool_info("echo")], call_impl=call_impl)
    cfg = server_config(**(server_overrides or {}))
    # 注入带基础能力面的 catalog：能力面由 catalog 统一合并与解析
    catalog = ToolCatalog(registry=registry, base_profiles={"ops": CapabilityProfile(name="ops", tools={})})
    host = MCPHost(registry, MCPConfig(servers=(cfg,)), lambda _cfg: client, catalog=catalog)
    run(host.start())
    profile = catalog.profile("ops")
    return registry, client, host, profile


def _call(arguments: str, *, snapshot_id: str = "", call_id: str = "c1") -> ToolCall:
    return ToolCall(tool_call_id=call_id, name=MCP_TOOL, arguments_json=arguments, snapshot_id=snapshot_id)


# ------------------------------------------------------------------ 正常执行链路
def test_runtime_executes_mcp_tool_and_public_tools_hide_internal_metadata() -> None:
    """全链路：快照 → Runtime 外部 schema 校验 → MCPToolHandler → FakeClient 远端。"""
    registry, client, host, profile = _setup()
    try:
        ctx = make_ctx(permissions={"tool.mcp.demo.call"})
        snapshot = registry.build_snapshot(profile=profile, ctx=ctx)
        assert snapshot.names() == [MCP_TOOL]
        echo_version = version_from_signature(normalize_input_schema(ECHO_SCHEMA))
        entry = snapshot.get(MCP_TOOL)
        assert entry.version == echo_version
        # 远端 schema 语义不被篡改：不强制 additionalProperties=false
        assert entry.parameters == normalize_input_schema(ECHO_SCHEMA)
        assert "additionalProperties" not in entry.parameters

        tools = snapshot.public_tools()
        assert [tool["function"]["name"] for tool in tools] == [MCP_TOOL]
        for tool in tools:
            assert set(tool) == {"type", "function"}
            assert set(tool["function"]) == {"name", "description", "parameters"}
        dumped = json.dumps(tools, ensure_ascii=False)
        for forbidden in ("ttl", "source", "original_name", "transport", "handler", "Handler"):
            assert forbidden not in dumped

        runtime = ToolRuntime(registry=registry)
        result = run(runtime.execute(_call('{"text": "hi"}', snapshot_id=snapshot.snapshot_id), ctx, snapshot))
        assert result.ok is True
        assert result.risk_level is RiskLevel.MEDIUM
        assert result.content == {"content": [{"type": "text", "text": "called echo"}]}
        assert client.call_calls == [("echo", {"text": "hi"})]
    finally:
        run(host.aclose())


def test_runtime_validates_external_json_schema_before_calling_remote() -> None:
    """非法参数被 Runtime 拦下（INVALID_ARGUMENTS），不会打到远端。"""
    registry, client, host, profile = _setup()
    try:
        ctx = make_ctx()
        snapshot = registry.build_snapshot(profile=profile, ctx=ctx)
        runtime = ToolRuntime(registry=registry)

        missing = run(runtime.execute(_call("{}", snapshot_id=snapshot.snapshot_id), ctx, snapshot))
        assert missing.ok is False
        assert missing.error.code is ToolErrorCode.INVALID_ARGUMENTS
        assert missing.error.retryable is True
        assert missing.error.details["reason"] == "schema_validation_failed"
        assert missing.error.details["errors"][0]["path"] == "text"
        assert missing.error.details["errors"][0]["type"] == "required"

        wrong_type = run(runtime.execute(_call('{"text": 123}', snapshot_id=snapshot.snapshot_id), ctx, snapshot))
        assert wrong_type.error.code is ToolErrorCode.INVALID_ARGUMENTS
        assert wrong_type.error.details["errors"][0]["path"] == "text"

        malformed = run(runtime.execute(_call("{bad", snapshot_id=snapshot.snapshot_id), ctx, snapshot))
        assert malformed.error.code is ToolErrorCode.INVALID_ARGUMENTS
        assert malformed.error.details["reason"] == "malformed_json"

        not_object = run(runtime.execute(_call("[]", snapshot_id=snapshot.snapshot_id), ctx, snapshot))
        assert not_object.error.code is ToolErrorCode.INVALID_ARGUMENTS
        assert not_object.error.details["reason"] == "arguments_not_object"

        assert client.call_calls == []

        # 远端 schema 未禁止额外字段：额外字段应放行并转发
        ok = run(
            runtime.execute(
                _call('{"text": "hi", "extra": "kept"}', snapshot_id=snapshot.snapshot_id),
                ctx,
                snapshot,
            )
        )
        assert ok.ok is True
        assert client.call_calls == [("echo", {"text": "hi", "extra": "kept"})]
    finally:
        run(host.aclose())


# ------------------------------------------------------------------ 权限与风险
def test_permissions_come_from_host_config() -> None:
    """默认权限点 tool.mcp.demo.call：无权限则快照不可见，执行期兜底 PERMISSION_DENIED。"""
    registry, _client, host, profile = _setup()
    try:
        no_perm_ctx = make_ctx(permissions={"tool.other"})
        assert registry.build_snapshot(profile=profile, ctx=no_perm_ctx).names() == []

        ok_ctx = make_ctx(permissions={"tool.mcp.demo.call"})
        snapshot = registry.build_snapshot(profile=profile, ctx=ok_ctx)
        assert snapshot.names() == [MCP_TOOL]

        # 快照期有权限、执行期被撤权：Runtime 兜底拒绝
        runtime = ToolRuntime(registry=registry)
        revoked = ok_ctx.derive(permissions=frozenset())
        result = run(runtime.execute(_call('{"text": "hi"}', snapshot_id=snapshot.snapshot_id), revoked, snapshot))
        assert result.ok is False
        assert result.error.code is ToolErrorCode.PERMISSION_DENIED
    finally:
        run(host.aclose())

    # 显式配置权限会覆盖默认值：旧默认权限点不再生效
    registry2, _client2, host2, profile2 = _setup(server_overrides={"permissions": ("tool.weather.read",)})
    try:
        wrong = make_ctx(permissions={"tool.mcp.demo.call"})
        assert registry2.build_snapshot(profile=profile2, ctx=wrong).names() == []
        right = make_ctx(permissions={"tool.weather.read"})
        assert registry2.build_snapshot(profile=profile2, ctx=right).names() == [MCP_TOOL]
    finally:
        run(host2.aclose())


def test_high_risk_mcp_tool_requires_approval() -> None:
    """风险等级由宿主配置决定（不采信远端）；HIGH 需审批才可执行。"""
    registry, client, host, profile = _setup(server_overrides={"default_risk": RiskLevel.HIGH})
    try:
        ctx = make_ctx(permissions={"*"})
        snapshot = registry.build_snapshot(profile=profile, ctx=ctx)
        runtime = ToolRuntime(registry=registry)

        denied = run(runtime.execute(_call('{"text": "hi"}', snapshot_id=snapshot.snapshot_id), ctx, snapshot))
        assert denied.ok is False
        assert denied.error.code is ToolErrorCode.RISK_NOT_APPROVED
        assert denied.error.details["risk_level"] == "HIGH"
        assert client.call_calls == []

        approved = ctx.derive(approvals=frozenset({MCP_TOOL}))
        ok = run(runtime.execute(_call('{"text": "hi"}', snapshot_id=snapshot.snapshot_id), approved, snapshot))
        assert ok.ok is True
        assert client.call_calls == [("echo", {"text": "hi"})]
    finally:
        run(host.aclose())


# ------------------------------------------------------------------ 错误映射
def test_client_errors_map_to_structured_tool_errors_without_leaking() -> None:
    """客户端异常映射：参数错可重试；连接/协议错误为 HANDLER_ERROR；异常原文只进 internal_details。"""
    registry, client, host, profile = _setup()
    try:
        ctx = make_ctx()
        snapshot = registry.build_snapshot(profile=profile, ctx=ctx)
        runtime = ToolRuntime(registry=registry)

        cases = [
            (MCPInvalidParamsError("bad params secret-token"), ToolErrorCode.INVALID_ARGUMENTS, "mcp_invalid_params", True),
            (MCPConnectionError("connection reset secret-token"), ToolErrorCode.HANDLER_ERROR, "mcp_unavailable", False),
            (MCPProtocolError("jsonrpc -32603 secret-token"), ToolErrorCode.HANDLER_ERROR, "mcp_protocol_error", False),
        ]
        for error, expected_code, expected_reason, expected_retryable in cases:
            client.call_error = error
            result = run(
                runtime.execute(_call('{"text": "hi"}', snapshot_id=snapshot.snapshot_id), ctx, snapshot)
            )
            assert result.ok is False
            assert result.error.code is expected_code
            assert result.error.retryable is expected_retryable
            assert result.error.details["reason"] == expected_reason
            assert result.error.details["tool"] == MCP_TOOL

            # 回喂模型的 payload 不包含异常原文，内部信息只进 internal_details
            payload = json.dumps(result.payload(), ensure_ascii=False)
            assert "secret-token" not in payload
            assert result.error.internal_details["server_id"] == "demo"
            assert result.error.internal_details["remote_name"] == "echo"
            assert "secret-token" in result.error.internal_details["error"]
    finally:
        run(host.aclose())


def test_remote_is_error_maps_to_business_error_with_truncated_text() -> None:
    """远端 isError=true 映射为 BUSINESS_ERROR；错误文本截断后进 details.message。"""

    def call_impl(name: str, args: dict) -> MCPCallResult:
        if args["text"] == "long":
            return MCPCallResult(is_error=True, content=({"type": "text", "text": "e" * 600},))
        return MCPCallResult(is_error=True, content=({"type": "text", "text": "city not found"},))

    registry, _client, host, profile = _setup(call_impl=call_impl)
    try:
        ctx = make_ctx()
        snapshot = registry.build_snapshot(profile=profile, ctx=ctx)
        runtime = ToolRuntime(registry=registry)

        short = run(
            runtime.execute(_call('{"text": "short"}', snapshot_id=snapshot.snapshot_id), ctx, snapshot)
        )
        assert short.ok is False
        assert short.error.code is ToolErrorCode.BUSINESS_ERROR
        assert short.error.retryable is False
        assert short.error.details["reason"] == "mcp_tool_error"
        assert short.error.details["message"] == "city not found"

        long = run(runtime.execute(_call('{"text": "long"}', snapshot_id=snapshot.snapshot_id), ctx, snapshot))
        assert long.error.code is ToolErrorCode.BUSINESS_ERROR
        message = long.error.details["message"]
        assert message.startswith("eee")
        assert "truncated" in message
        assert len(message) < 600
    finally:
        run(host.aclose())


# ------------------------------------------------------------------ 结果归一化 / 超时 / 截断
def test_result_normalization_drops_binary_and_keeps_structured() -> None:
    """结果归一化：text 保留、image 丢弃 base64 只留元信息、structuredContent 映射到 structured。"""

    base64_payload = "A" * 200

    def call_impl(name: str, args: dict) -> MCPCallResult:
        return MCPCallResult(
            content=(
                {"type": "text", "text": "ok"},
                {"type": "image", "mimeType": "image/png", "data": base64_payload},
                {"type": "resource", "uri": "file://demo.txt"},
            ),
            structured_content={"count": 2},
        )

    registry, _client, host, profile = _setup(call_impl=call_impl)
    try:
        ctx = make_ctx()
        snapshot = registry.build_snapshot(profile=profile, ctx=ctx)
        result = run(
            ToolRuntime(registry=registry).execute(_call('{"text": "hi"}', snapshot_id=snapshot.snapshot_id), ctx, snapshot)
        )
        assert result.ok is True
        assert result.content == {
            "content": [
                {"type": "text", "text": "ok"},
                {"type": "image", "mimeType": "image/png", "size": 200, "omitted": True},
                {"type": "resource", "uri": "file://demo.txt"},
            ],
            "structured": {"count": 2},
        }
        assert base64_payload not in result.content_json()
    finally:
        run(host.aclose())


def test_runtime_timeout_for_slow_remote_tool() -> None:
    """远端工具超时：Runtime 返回可重试的 TIMEOUT（timeout_s 来自宿主配置）。"""
    registry, client, host, profile = _setup(server_overrides={"timeout_s": 0.05})
    try:
        client.call_delay_s = 0.2
        ctx = make_ctx()
        snapshot = registry.build_snapshot(profile=profile, ctx=ctx)
        result = run(
            ToolRuntime(registry=registry).execute(_call('{"text": "hi"}', snapshot_id=snapshot.snapshot_id), ctx, snapshot)
        )
        assert result.ok is False
        assert result.error.code is ToolErrorCode.TIMEOUT
        assert result.error.retryable is True
        assert result.error.details["timeout_s"] == 0.05
        assert len(client.call_calls) == 1
    finally:
        run(host.aclose())


def test_runtime_truncates_long_remote_result() -> None:
    """远端返回超长内容：Runtime 按 max_result_chars 截断并标记 truncated。"""

    def call_impl(name: str, args: dict) -> MCPCallResult:
        return MCPCallResult(content=({"type": "text", "text": "x" * 5000},))

    registry, _client, host, profile = _setup(call_impl=call_impl)
    try:
        ctx = make_ctx()
        snapshot = registry.build_snapshot(profile=profile, ctx=ctx)
        runtime = ToolRuntime(registry=registry, max_result_chars=200)
        result = run(
            runtime.execute(_call('{"text": "hi"}', snapshot_id=snapshot.snapshot_id), ctx, snapshot)
        )
        assert result.ok is True
        assert result.truncated is True
        assert result.content["truncated"] is True
        assert len(result.content["preview"]) <= 200
    finally:
        run(host.aclose())
