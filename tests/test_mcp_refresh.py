"""MCP TTL 刷新测试：到期隐藏、续期、schema 变化（freeze / repin）、抖动、失败重试、单飞。

时钟约定：ToolRegistry 与 MCPHost 共用同一个 FakeClock，时间推进完全可控。
"""

from __future__ import annotations

import asyncio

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
from tool_runtime.models import ToolCall, ToolReleaseStatus
from tool_runtime.registry import ToolRegistry
from tool_runtime.runtime import ToolRuntime

from .conftest import run
from .mcp_helpers import (
    ECHO_SCHEMA,
    ECHO_SCHEMA_V2,
    MCP_TOOL,
    PING_SCHEMA,
    FakeClock,
    make_ctx,
    server_config,
    tool_info,
)


def _setup(*, server_overrides: dict | None = None, ttl_s: float = 10.0):
    """启动单 server 宿主（默认 ttl=10s），返回 (registry, client, host, clock)。"""
    clock = FakeClock()
    registry = ToolRegistry(clock=clock)
    client = FakeMCPClient("demo", [tool_info("echo")])
    params = {"ttl_s": ttl_s}
    params.update(server_overrides or {})
    cfg = server_config(**params)
    # 注入带基础能力面的 catalog：Host 的 overlay/版本治理统一委托给它
    catalog = ToolCatalog(registry=registry, base_profiles={"ops": CapabilityProfile(name="ops", tools={})})
    host = MCPHost(registry, MCPConfig(servers=(cfg,)), lambda _cfg: client, catalog=catalog)
    run(host.start())
    return registry, client, host, clock


def _profile(host: MCPHost) -> CapabilityProfile:
    """从 catalog 动态解析 ops 能力面（overlay 变更即时可见，无需重新合并）。"""
    return host.catalog.profile("ops")


def _snapshot(registry: ToolRegistry, host: MCPHost):
    return registry.build_snapshot(profile=_profile(host), ctx=make_ctx())


def _call(snapshot_id: str = "", arguments: str = '{"text": "hi"}') -> ToolCall:
    return ToolCall(tool_call_id="c1", name=MCP_TOOL, arguments_json=arguments, snapshot_id=snapshot_id)


# ------------------------------------------------------------------ 到期与续期
def test_expired_tool_hidden_old_snapshot_expired_and_refresh_renews_same_version() -> None:
    """到期：新快照隐藏 + 旧快照 TOOL_EXPIRED；刷新契约未变只续期（不新增版本）。"""
    registry, client, host, clock = _setup()
    try:
        v1 = version_from_signature(normalize_input_schema(ECHO_SCHEMA))
        profile = _profile(host)
        snapshot_before = registry.build_snapshot(profile=profile, ctx=make_ctx())
        assert snapshot_before.names() == [MCP_TOOL]
        assert snapshot_before.get(MCP_TOOL).version == v1

        clock.advance(10.0)
        # 尚未刷新：新快照不可见，旧快照调用返回 TOOL_EXPIRED
        assert registry.build_snapshot(profile=profile, ctx=make_ctx()).names() == []
        runtime = ToolRuntime(registry=registry)
        ctx = make_ctx()
        expired = run(runtime.execute(_call(snapshot_before.snapshot_id), ctx, snapshot_before))
        assert expired.ok is False
        assert expired.error.code is ToolErrorCode.TOOL_EXPIRED
        assert expired.error.retryable is True

        # 刷新：契约未变 -> 同版本续期
        run(host.ensure_fresh())
        assert client.list_calls == 2
        assert registry.versions(MCP_TOOL) == [v1]
        assert registry.is_expired(MCP_TOOL, v1) is False
        assert registry.expires_at(MCP_TOOL, v1) == 20.0
        # 快照恢复可见
        assert registry.build_snapshot(profile=profile, ctx=make_ctx()).names() == [MCP_TOOL]
        # 旧快照（未漂移）此时也可正常执行
        ok = run(runtime.execute(_call(snapshot_before.snapshot_id), ctx, snapshot_before))
        assert ok.ok is True
        assert client.call_calls == [("echo", {"text": "hi"})]

        # Host 级到期时刻也同步续期：当前时刻再次 ensure_fresh 不会重复拉取
        run(host.ensure_fresh())
        assert client.list_calls == 2
    finally:
        run(host.aclose())


def test_ensure_fresh_only_runs_when_server_ttl_due() -> None:
    """未到 server TTL 时 ensure_fresh 是零开销空操作；到点才触发 list_tools。"""
    _registry, client, host, clock = _setup()
    try:
        assert client.list_calls == 1
        run(host.ensure_fresh())
        assert client.list_calls == 1

        clock.advance(9.0)
        run(host.ensure_fresh())
        assert client.list_calls == 1

        clock.advance(1.0)
        run(host.ensure_fresh())
        assert client.list_calls == 2
    finally:
        run(host.aclose())


# ------------------------------------------------------------------ schema 变化
def test_schema_change_freeze_retires_old_and_keeps_pin() -> None:
    """on_schema_change=freeze：新版本注册 + 旧版本退役；overlay 保持旧钉版 -> 快照看不到。"""
    registry, client, host, clock = _setup()
    try:
        v1 = version_from_signature(normalize_input_schema(ECHO_SCHEMA))
        profile_before = _profile(host)
        snapshot_v1 = registry.build_snapshot(profile=profile_before, ctx=make_ctx())

        clock.advance(10.0)
        client.tools = [tool_info("echo", schema=ECHO_SCHEMA_V2)]
        run(host.ensure_fresh())

        v2 = version_from_signature(normalize_input_schema(ECHO_SCHEMA_V2))
        assert v2 != v1
        assert sorted(registry.versions(MCP_TOOL)) == sorted([v1, v2])
        assert registry.release_status(MCP_TOOL, v1) is ToolReleaseStatus.RETIRED
        assert registry.release_status(MCP_TOOL, v2) is ToolReleaseStatus.ACTIVE
        # freeze：overlay 继续钉旧版本
        assert host.catalog.overlays == {"ops": {MCP_TOOL: v1}}
        assert registry.build_snapshot(profile=_profile(host), ctx=make_ctx()).names() == []

        # 旧快照调用明确返回 TOOL_RETIRED，绝不静默改用新版本
        runtime = ToolRuntime(registry=registry)
        result = run(runtime.execute(_call(snapshot_v1.snapshot_id), make_ctx(), snapshot_v1))
        assert result.ok is False
        assert result.error.code is ToolErrorCode.TOOL_RETIRED
        assert client.call_calls == []
    finally:
        run(host.aclose())


def test_schema_change_repin_switches_overlay_to_new_version() -> None:
    """on_schema_change=repin：overlay 重钉到新版本，快照展示并使用新 schema。"""
    registry, client, host, clock = _setup(server_overrides={"on_schema_change": "repin"})
    try:
        v1 = version_from_signature(normalize_input_schema(ECHO_SCHEMA))
        snapshot_v1 = registry.build_snapshot(profile=_profile(host), ctx=make_ctx())

        clock.advance(10.0)
        client.tools = [tool_info("echo", schema=ECHO_SCHEMA_V2)]
        run(host.ensure_fresh())

        v2 = version_from_signature(normalize_input_schema(ECHO_SCHEMA_V2))
        assert host.catalog.overlays == {"ops": {MCP_TOOL: v2}}
        assert registry.release_status(MCP_TOOL, v1) is ToolReleaseStatus.RETIRED

        snapshot_v2 = _snapshot(registry, host)
        assert snapshot_v2.names() == [MCP_TOOL]
        entry = snapshot_v2.get(MCP_TOOL)
        assert entry.version == v2
        assert entry.parameters == normalize_input_schema(ECHO_SCHEMA_V2)
        assert "loud" in entry.parameters["properties"]

        runtime = ToolRuntime(registry=registry)
        ctx = make_ctx()
        approved_new = run(
            runtime.execute(
                ToolCall(
                    tool_call_id="c2",
                    name=MCP_TOOL,
                    arguments_json='{"text": "hi", "loud": true}',
                    snapshot_id=snapshot_v2.snapshot_id,
                ),
                ctx,
                snapshot_v2,
            )
        )
        assert approved_new.ok is True
        assert client.call_calls == [("echo", {"text": "hi", "loud": True})]

        # 拿着旧快照的调用方仍会被 TOOL_RETIRED 拦住，不会执行成新版本
        stale = run(runtime.execute(_call(snapshot_v1.snapshot_id), ctx, snapshot_v1))
        assert stale.ok is False
        assert stale.error.code is ToolErrorCode.TOOL_RETIRED
    finally:
        run(host.aclose())


# ------------------------------------------------------------------ 增删工具
def test_removed_tool_is_retired_and_new_tool_not_auto_exposed() -> None:
    """远端消失的工具退役并从 overlay 移除；运行期新增工具默认只注册不暴露。"""
    registry, client, host, clock = _setup()
    try:
        v1 = version_from_signature(normalize_input_schema(ECHO_SCHEMA))
        clock.advance(10.0)
        client.tools = [tool_info("ping")]
        run(host.ensure_fresh())

        assert registry.release_status(MCP_TOOL, v1) is ToolReleaseStatus.RETIRED
        assert host.catalog.overlays.get("ops", {}) == {}
        # 新工具已注册，但未暴露给任何 profile
        assert "mcp_demo_ping" in registry.names()
        assert "mcp_demo_ping" not in host.catalog.overlays.get("ops", {})
        assert _snapshot(registry, host).names() == []
    finally:
        run(host.aclose())


def test_new_tool_auto_exposed_when_flag_enabled_and_unchanged_tool_renewed() -> None:
    """auto_expose_new_tools=True：运行期新增工具自动暴露；未变化的旧工具只续期不换版本。"""
    registry, client, host, clock = _setup(server_overrides={"auto_expose_new_tools": True})
    try:
        echo_version = version_from_signature(normalize_input_schema(ECHO_SCHEMA))
        ping_version = version_from_signature(normalize_input_schema(PING_SCHEMA))

        clock.advance(10.0)
        client.tools = [tool_info("echo"), tool_info("ping")]
        run(host.ensure_fresh())

        assert registry.versions(MCP_TOOL) == [echo_version]
        assert registry.is_expired(MCP_TOOL, echo_version) is False
        assert registry.expires_at(MCP_TOOL, echo_version) == 20.0
        assert host.catalog.overlays == {
            "ops": {MCP_TOOL: echo_version, "mcp_demo_ping": ping_version}
        }
        snapshot = _snapshot(registry, host)
        assert snapshot.names() == [MCP_TOOL, "mcp_demo_ping"]
        assert snapshot.get("mcp_demo_ping").version == ping_version
    finally:
        run(host.aclose())


# ------------------------------------------------------------------ 失败与并发
def test_refresh_failure_keeps_expired_and_retries_next_time() -> None:
    """list_tools 失败：不续期、不抛异常，工具保持过期；恢复后下轮刷新成功。"""
    registry, client, host, clock = _setup()
    try:
        v1 = version_from_signature(normalize_input_schema(ECHO_SCHEMA))
        profile = _profile(host)
        snapshot_v1 = registry.build_snapshot(profile=profile, ctx=make_ctx())

        clock.advance(10.0)
        client.list_error = MCPConnectionError("remote down")
        run(host.ensure_fresh())  # 不抛异常
        assert client.list_calls == 2
        assert registry.is_expired(MCP_TOOL, v1) is True
        assert registry.expires_at(MCP_TOOL, v1) == 10.0
        assert registry.build_snapshot(profile=profile, ctx=make_ctx()).names() == []

        runtime = ToolRuntime(registry=registry)
        still_expired = run(runtime.execute(_call(snapshot_v1.snapshot_id), make_ctx(), snapshot_v1))
        assert still_expired.error.code is ToolErrorCode.TOOL_EXPIRED

        # 下次 ensure_fresh 再次尝试刷新（不因上次失败而永久跳过）
        run(host.ensure_fresh())
        assert client.list_calls == 3

        client.list_error = None
        run(host.ensure_fresh())
        assert client.list_calls == 4
        assert registry.is_expired(MCP_TOOL, v1) is False
        assert registry.expires_at(MCP_TOOL, v1) == 20.0
        assert registry.build_snapshot(profile=profile, ctx=make_ctx()).names() == [MCP_TOOL]
    finally:
        run(host.aclose())


def test_apply_failure_during_refresh_is_swallowed_and_keeps_expired() -> None:
    """刷新时远端清单映射冲突：应用阶段失败只记录日志，不抛出、不续期。"""
    registry, client, host, clock = _setup()
    try:
        v1 = version_from_signature(normalize_input_schema(ECHO_SCHEMA))
        clock.advance(10.0)
        # a.b 与 a_b 映射到同一个本地名 -> 应用阶段抛 MCPHostError
        client.tools = [tool_info("a.b"), tool_info("a_b")]
        run(host.ensure_fresh())  # 不抛异常
        assert host.is_started is True
        assert client.list_calls == 2
        assert registry.is_expired(MCP_TOOL, v1) is True
        assert registry.expires_at(MCP_TOOL, v1) == 10.0
        # 应用失败不应留下半注册的新工具
        assert registry.names() == [MCP_TOOL]
    finally:
        run(host.aclose())


def test_ensure_fresh_single_flight_for_concurrent_calls() -> None:
    """并发 ensure_fresh 单飞：同一 server 同时只发一次 list_tools。"""

    async def scenario() -> None:
        clock = FakeClock()
        registry = ToolRegistry(clock=clock)
        client = FakeMCPClient("demo", [tool_info("echo")])
        cfg = server_config(ttl_s=10.0)
        host = MCPHost(registry, MCPConfig(servers=(cfg,)), lambda _cfg: client)
        try:
            await host.start()
            assert client.list_calls == 1
            clock.advance(10.0)
            client.list_delay_s = 0.05
            await asyncio.gather(host.ensure_fresh(), host.ensure_fresh(), host.ensure_fresh())
            assert client.list_calls == 2
            v1 = version_from_signature(normalize_input_schema(ECHO_SCHEMA))
            assert registry.is_expired(MCP_TOOL, v1) is False
            assert registry.expires_at(MCP_TOOL, v1) == 20.0
        finally:
            await host.aclose()

    run(scenario())
