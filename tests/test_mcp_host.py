"""MCPHost 生命周期与治理测试：发现 → 过滤 → 注册 → 能力面合并 → 冲突/失败策略 → 关闭。"""

from __future__ import annotations

import pytest
from pydantic import BaseModel, ConfigDict

from mcp_source import (
    FakeMCPClient,
    MCPConfig,
    MCPConfigError,
    MCPConnectionError,
    MCPHost,
    MCPHostError,
    MCPProtocolError,
    MCPServerConfig,
    MCPToolInfo,
    ensure_mcp_source,
    normalize_input_schema,
    version_from_signature,
)
from tool_runtime.capability import CapabilityProfile, TenantPolicy
from tool_runtime.catalog import ToolCatalogError
from tool_runtime.models import (
    RiskLevel,
    SchemaMode,
    ToolReleaseStatus,
    ToolSource,
)
from tool_runtime.registry import ToolRegistry, build_definition
from tool_runtime.runtime import ToolRuntime

from .conftest import run
from .mcp_helpers import (
    ECHO_SCHEMA,
    MCP_TOOL,
    PING_SCHEMA,
    FakeClock,
    make_ctx,
    server_config,
    tool_info,
)


def _start_host(
    tools: list[MCPToolInfo] | None = None,
    *,
    server_overrides: dict | None = None,
) -> tuple[ToolRegistry, FakeMCPClient, MCPHost, FakeClock]:
    """启动单 server 宿主，返回 (registry, client, host, clock)。"""
    clock = FakeClock()
    registry = ToolRegistry(clock=clock)
    client = FakeMCPClient("demo", list(tools if tools is not None else [tool_info("echo")]))
    cfg = server_config(**(server_overrides or {}))
    host = MCPHost(registry, MCPConfig(servers=(cfg,)), lambda _cfg: client)
    run(host.start())
    return registry, client, host, clock


def _empty_profiles() -> dict[str, CapabilityProfile]:
    """空基础能力面目录（仅用于合并 overlay 的断言）。"""
    return {"ops": CapabilityProfile(name="ops", tools={})}


# ------------------------------------------------------------------ 发现与注册
def test_start_registers_mapped_tools_with_source_ttl_and_governance() -> None:
    """start 完成 initialize + list_tools，并把全部通过过滤的工具注册进 Registry。"""
    clock = FakeClock()
    registry = ToolRegistry(clock=clock)
    tools = [tool_info("echo"), tool_info("danger.op", schema=PING_SCHEMA)]
    client = FakeMCPClient("demo", tools)
    cfg = server_config(default_risk=RiskLevel.HIGH, timeout_s=3.0, ttl_s=30.0)
    host = MCPHost(registry, MCPConfig(servers=(cfg,)), lambda _cfg: client)

    run(host.start())
    try:
        assert host.is_started is True
        assert client.initialize_calls == 1
        assert client.list_calls == 1
        assert client.initialized is True

        assert registry.names() == ["mcp_demo_danger_op", MCP_TOOL]
        echo_version = version_from_signature(normalize_input_schema(ECHO_SCHEMA))
        danger_version = version_from_signature(normalize_input_schema(PING_SCHEMA))
        assert registry.versions(MCP_TOOL) == [echo_version]
        assert registry.versions("mcp_demo_danger_op") == [danger_version]

        definition = registry.get(MCP_TOOL, echo_version)
        assert definition is not None
        assert definition.schema_mode is SchemaMode.JSON_SCHEMA
        assert definition.source.kind == "mcp"
        assert definition.source.server_id == "demo"
        assert definition.source.original_name == "echo"
        assert definition.source.transport == "stdio"
        assert definition.source.label == "mcp:demo"
        assert definition.ttl_s == 30.0
        assert definition.risk_level is RiskLevel.HIGH
        assert definition.timeout_s == 3.0
        assert definition.required_permissions == frozenset({"tool.mcp.demo.call"})
        assert definition.tags == ("mcp", "demo", "stdio")
        assert type(definition.handler).__name__ == "MCPToolHandler"
        assert definition.handler.remote_name == "echo"
        assert registry.expires_at(MCP_TOOL, echo_version) == 30.0

        # 暴露策略写入 overlay：只注入 profile，不改基础能力面
        assert host.catalog.overlays == {
            "ops": {
                MCP_TOOL: echo_version,
                "mcp_demo_danger_op": danger_version,
            }
        }

        row = next(item for item in registry.describe() if item["name"] == MCP_TOOL)
        assert row["source"]["server_id"] == "demo"
        assert row["source"]["original_name"] == "echo"
        assert row["ttl_s"] == 30.0
        assert row["expired"] is False
        assert row["schema_mode"] == "json_schema"
    finally:
        run(host.aclose())

    assert client.closed is True
    assert host.is_started is False


def test_default_deny_when_include_tools_empty() -> None:
    """include_tools 默认空 = 不暴露任何工具：连注册表都不进入。"""
    registry, client, host, _clock = _start_host(
        [tool_info("echo")],
        server_overrides={"include_tools": ()},
    )
    try:
        assert registry.names() == []
        assert host.catalog.overlays == {}
    finally:
        run(host.aclose())


def test_include_exclude_filters_remote_tools() -> None:
    """exclude 优先于通配 include；显式 include 列表只注册列出的工具。"""
    registry, _client, host, _clock = _start_host(
        [tool_info("echo"), tool_info("ping")],
        server_overrides={"include_tools": ("*",), "exclude_tools": ("echo",)},
    )
    try:
        assert registry.names() == ["mcp_demo_ping"]
    finally:
        run(host.aclose())

    registry2, _client2, host2, _clock2 = _start_host(
        [tool_info("echo"), tool_info("ping")],
        server_overrides={"include_tools": ("echo", "missing_remote")},
    )
    try:
        assert registry2.names() == [MCP_TOOL]
    finally:
        run(host.aclose())


def test_bad_schema_only_rejects_that_tool() -> None:
    """远端坏 schema 只拒绝该工具并告警，不中断同 server 其它工具的注册。"""
    tools = [
        tool_info("echo"),
        MCPToolInfo(
            name="broken",
            description="坏 schema",
            input_schema={"type": "object", "properties": {"x": {"type": "not-a-type"}}},
        ),
        MCPToolInfo(name="array_tool", description="非 object", input_schema={"type": "array"}),
    ]
    registry, _client, host, _clock = _start_host(tools)
    try:
        assert registry.names() == [MCP_TOOL]
    finally:
        run(host.aclose())


# ------------------------------------------------------------------ 名称冲突
class _LocalEchoArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str


class _ConflictingLocalHandler:
    name = MCP_TOOL
    ArgsModel = _LocalEchoArgs

    async def handle(self, args: _LocalEchoArgs, ctx) -> dict:
        return {"text": args.text}


def test_name_conflict_with_local_tool_raises_and_closes_client() -> None:
    """映射名与已注册本地工具冲突：启动失败（MCPHostError），客户端被关闭，不覆盖本地工具。"""
    clock = FakeClock()
    registry = ToolRegistry(clock=clock)
    registry.register(
        build_definition(
            handler=_ConflictingLocalHandler(),
            description="本地占位工具。",
            risk_level=RiskLevel.LOW,
            version="1.0.0",
        )
    )
    client = FakeMCPClient("demo", [tool_info("echo")])
    cfg = server_config()
    host = MCPHost(registry, MCPConfig(servers=(cfg,)), lambda _cfg: client)

    with pytest.raises(MCPHostError, match="冲突"):
        run(host.start())

    assert host.is_started is False
    assert client.closed is True
    assert registry.versions(MCP_TOOL) == ["1.0.0"]
    assert registry.get(MCP_TOOL, "1.0.0").source.kind == "local"


def test_name_conflict_between_two_servers_mapping_same_name() -> None:
    """两个 server 的映射名碰撞：后注册者失败，已注册的连接也随启动失败回滚关闭。"""
    clock = FakeClock()
    registry = ToolRegistry(clock=clock)
    # map_tool_name("a_b", "c") == map_tool_name("a", "b_c") == "mcp_a_b_c"
    client_a = FakeMCPClient("a_b", [tool_info("c", schema=PING_SCHEMA)])
    client_b = FakeMCPClient("a", [tool_info("b_c", schema=PING_SCHEMA)])
    clients = {"a_b": client_a, "a": client_b}
    cfg_a = server_config(id="a_b")
    cfg_b = server_config(id="a")
    host = MCPHost(registry, MCPConfig(servers=(cfg_a, cfg_b)), lambda cfg: clients[cfg.id])

    with pytest.raises(MCPHostError, match="冲突"):
        run(host.start())

    assert registry.names() == ["mcp_a_b_c"]
    assert client_a.closed is True
    assert client_b.closed is True
    assert host.is_started is False


def test_name_conflict_between_two_remote_tools_in_same_server() -> None:
    """同一 server 内两个原名映射到同名（a.b 与 a_b）：启动直接失败。"""
    clock = FakeClock()
    registry = ToolRegistry(clock=clock)
    client = FakeMCPClient("demo", [tool_info("a.b"), tool_info("a_b")])
    host = MCPHost(registry, MCPConfig(servers=(server_config(),)), lambda _cfg: client)

    with pytest.raises(MCPHostError, match="相同名称"):
        run(host.start())

    assert client.closed is True
    assert host.is_started is False
    assert registry.names() == []


# ------------------------------------------------------------------ 失败策略与禁用
def test_fail_fast_on_initialize_or_list_error() -> None:
    """fail_fast（默认）：初始化或发现失败都抛 MCPHostError，并关闭客户端。"""
    registry = ToolRegistry()
    client = FakeMCPClient("demo", [tool_info("echo")])
    client.initialize_error = MCPConnectionError("connect refused secret-token")
    host = MCPHost(registry, MCPConfig(servers=(server_config(),)), lambda _cfg: client)
    with pytest.raises(MCPHostError, match="连接/发现失败"):
        run(host.start())
    assert client.closed is True
    assert host.is_started is False
    assert registry.names() == []

    client2 = FakeMCPClient("demo", [tool_info("echo")])
    client2.list_error = MCPProtocolError("tools/list broken")
    host2 = MCPHost(registry, MCPConfig(servers=(server_config(),)), lambda _cfg: client2)
    with pytest.raises(MCPHostError):
        run(host2.start())
    assert client2.closed is True
    assert registry.names() == []


def test_skip_policy_isolates_failing_server() -> None:
    """fail_policy=skip：失败 server 只告警跳过，其它 server 仍正常注册。"""
    clock = FakeClock()
    registry = ToolRegistry(clock=clock)
    bad = FakeMCPClient("bad", [tool_info("echo")])
    bad.list_error = MCPConnectionError("down")
    good = FakeMCPClient("good", [tool_info("echo")])
    clients = {"bad": bad, "good": good}
    config = MCPConfig(
        servers=(
            server_config(id="bad", fail_policy="skip"),
            server_config(id="good"),
        )
    )
    host = MCPHost(registry, config, lambda cfg: clients[cfg.id])

    run(host.start())
    try:
        assert host.is_started is True
        assert bad.closed is True
        assert good.closed is False
        assert registry.names() == ["mcp_good_echo"]
        assert list(host.catalog.overlays) == ["ops"]
        assert list(host.catalog.overlays["ops"]) == ["mcp_good_echo"]
    finally:
        run(host.aclose())

    assert good.closed is True


def test_disabled_server_is_not_connected() -> None:
    """enabled=False 的 server 不创建客户端也不注册任何工具。"""
    registry = ToolRegistry()
    created: list[str] = []

    def factory(cfg: MCPServerConfig) -> FakeMCPClient:
        created.append(cfg.id)
        return FakeMCPClient(cfg.id, [tool_info("echo")])

    config = MCPConfig(
        servers=(
            server_config(id="off", enabled=False),
            server_config(id="on"),
        )
    )
    host = MCPHost(registry, config, factory)
    run(host.start())
    try:
        assert created == ["on"]
        assert registry.names() == ["mcp_on_echo"]
    finally:
        run(host.aclose())


# ------------------------------------------------------------------ 能力面与暴露
def test_registered_but_unexposed_tool_is_invisible_to_model() -> None:
    """未暴露给任何 profile 的工具：已注册但快照不可见，硬调用返回 TOOL_NOT_AVAILABLE。"""
    registry, client, host, clock = _start_host(
        [tool_info("echo")],
        server_overrides={"expose_to_profiles": ()},
    )
    try:
        assert registry.names() == [MCP_TOOL]
        assert host.catalog.overlays == {}
        merged = host.catalog.merge_profiles(_empty_profiles())
        snapshot = registry.build_snapshot(profile=merged["ops"], ctx=make_ctx())
        assert snapshot.names() == []

        from tool_runtime.errors import ToolErrorCode
        from tool_runtime.models import ToolCall

        call = ToolCall(tool_call_id="c1", name=MCP_TOOL, arguments_json='{"text": "hi"}')
        result = run(ToolRuntime(registry=registry).execute(call, make_ctx(), snapshot))
        assert result.ok is False
        assert result.error.code is ToolErrorCode.TOOL_NOT_AVAILABLE
        assert client.call_calls == []
    finally:
        run(host.aclose())


def test_catalog_merge_profiles_merges_overlay_without_mutating_base() -> None:
    """overlay 合并（ToolCatalog）：新 profile 同时包含基础工具与 MCP 工具，基础能力面本身不被修改。"""
    clock = FakeClock()
    registry = ToolRegistry(clock=clock)

    class _LocalArgs(BaseModel):
        model_config = ConfigDict(extra="forbid")

        text: str

    class _LocalHandler:
        name = "local_echo"
        ArgsModel = _LocalArgs

        async def handle(self, args: _LocalArgs, ctx) -> dict:
            return {"text": args.text}

    registry.register(
        build_definition(handler=_LocalHandler(), description="本地回声。", risk_level=RiskLevel.LOW, version="1")
    )

    client = FakeMCPClient("demo", [tool_info("echo")])
    host = MCPHost(registry, MCPConfig(servers=(server_config(),)), lambda _cfg: client)
    run(host.start())
    try:
        from tools import validate_assembly

        base = {"ops": CapabilityProfile(name="ops", tools={"local_echo": "1"})}
        merged = host.catalog.merge_profiles(base)
        echo_version = version_from_signature(normalize_input_schema(ECHO_SCHEMA))
        assert merged["ops"].tools == {"local_echo": "1", MCP_TOOL: echo_version}
        # 基础能力面未被就地修改
        assert base["ops"].tools == {"local_echo": "1"}

        tenants = {"demo": TenantPolicy(tenant_id="demo", role_profiles={"ops": "ops"})}
        validate_assembly(registry, profiles=merged, tenants=tenants)

        snapshot = registry.build_snapshot(profile=merged["ops"], ctx=make_ctx())
        assert snapshot.names() == ["local_echo", MCP_TOOL]
    finally:
        run(host.aclose())


def test_catalog_merge_profiles_rejects_unknown_profile_and_pin_conflict() -> None:
    """overlay 指向不存在的能力面、或与基础钉版冲突：目录合并期直接失败（ToolCatalogError）。"""
    _registry, _client, host, _clock = _start_host(
        [tool_info("echo")],
        server_overrides={"expose_to_profiles": ("ghost",)},
    )
    try:
        with pytest.raises(ToolCatalogError, match="不存在的能力面"):
            host.catalog.merge_profiles(_empty_profiles())
    finally:
        run(host.aclose())

    _registry2, _client2, host2, _clock2 = _start_host([tool_info("echo")])
    try:
        conflicting = {"ops": CapabilityProfile(name="ops", tools={MCP_TOOL: "legacy_version"})}
        with pytest.raises(ToolCatalogError, match="冲突"):
            host2.catalog.merge_profiles(conflicting)
    finally:
        run(host2.aclose())


def test_start_acquires_and_releases_clients_via_context_manager() -> None:
    """异步上下文管理器负责 start/aclose；重复 start 幂等（不重复握手/发现）。"""
    registry = ToolRegistry()
    client = FakeMCPClient("demo", [tool_info("echo")])
    host = MCPHost(registry, MCPConfig(servers=(server_config(),)), lambda _cfg: client)

    async def scenario() -> None:
        async with host as running:
            assert running is host
            assert running.is_started is True
            await host.start()  # 幂等
        assert host.is_started is False

    run(scenario())
    assert client.initialize_calls == 1
    assert client.list_calls == 1
    assert client.closed is True

    # 未启动时的 ensure_fresh 是安全空操作
    idle = MCPHost(ToolRegistry(), MCPConfig(), lambda _cfg: FakeMCPClient())
    run(idle.ensure_fresh())
    assert idle.is_started is False


def test_mcp_config_error_is_value_error_subclass() -> None:
    """MCPConfigError 属于配置错误（ValueError 子类），与既有配置装配错误语义一致。"""
    assert issubclass(MCPConfigError, ValueError)


def test_ensure_mcp_source_rejects_incomplete_metadata() -> None:
    """MCP 来源元数据完整性由适配层校验（内核 Registry 不再承担 MCP 专属约束）。"""
    valid = ToolSource(kind="mcp", server_id="demo", original_name="echo")
    assert ensure_mcp_source(valid) is valid

    bad_sources = (
        ToolSource(kind="local", server_id="demo", original_name="echo"),  # 非 mcp 来源
        ToolSource(kind="mcp", original_name="echo"),  # 缺 server_id
        ToolSource(kind="mcp", server_id="demo"),  # 缺 original_name
    )
    for bad in bad_sources:
        with pytest.raises(MCPHostError, match="MCP 来源元数据不完整"):
            ensure_mcp_source(bad)
