"""M0 契约层测试：外部 JSON Schema 注册、参数校验、TTL 过期隐藏与续期、契约不泄漏。

覆盖点:
    - MCP 工具（JSON_SCHEMA 模式）注册时不强制 additionalProperties=false，但 schema 本身必须合法；
    - 本地 pydantic 工具仍强制 additionalProperties=false；
    - 外部 schema 运行期校验返回与 pydantic 同构的 INVALID_ARGUMENTS；
    - TTL 到期后新快照隐藏、旧快照调用返回 TOOL_EXPIRED（可重试）、renew_ttl 续期恢复；
    - source / ttl / schema_mode 只出现在 registry.describe()，绝不下发模型。
"""

from __future__ import annotations

import json
from dataclasses import replace

import pytest
from pydantic import BaseModel, ConfigDict

from tool_runtime.context import ToolContext
from tool_runtime.errors import ToolErrorCode, ToolExecutionError
from tool_runtime.models import (
    RiskLevel,
    SchemaMode,
    ToolCall,
    ToolDefinition,
    ToolSchema,
    ToolSource,
)
from tool_runtime.registry import ToolRegistry, build_definition, build_external_definition
from tool_runtime.runtime import ToolRuntime
from tool_runtime.validation import validate_external_arguments

from .conftest import profile_of, run

ECHO_PARAMS = {
    "type": "object",
    "properties": {"text": {"type": "string"}},
    "required": ["text"],
}
MCP_TOOL = "mcp_demo_echo"
MCP_VERSION = "s1234abcd"


class EchoArgs(BaseModel):
    """本地对比用参数模型（必须 forbid 额外字段）。"""

    model_config = ConfigDict(extra="forbid")

    text: str


class ExternalHandler:
    """测试用外部 Handler（ArgsModel=None，由外部 JSON Schema 校验参数）。"""

    ArgsModel = None

    def __init__(self, name: str = MCP_TOOL) -> None:
        self.name = name

    async def handle(self, args, ctx) -> dict:
        """回显收到的参数字典。"""
        return {"echo": args}


class LocalHandler:
    """测试用本地 Handler（pydantic 参数模型）。"""

    name = "local_echo"
    ArgsModel = EchoArgs

    async def handle(self, args: EchoArgs, ctx) -> dict:
        """回显 text 字段。"""
        return {"text": args.text}


class FakeClock:
    """可手动推进的单调时钟替身。"""

    def __init__(self, now: float = 0.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _mcp_source(server_id: str = "demo", original_name: str = "echo") -> ToolSource:
    return ToolSource(kind="mcp", server_id=server_id, original_name=original_name, transport="stdio")


def _external_definition(
    *,
    name: str = MCP_TOOL,
    version: str = MCP_VERSION,
    ttl_s: float = 30.0,
    parameters: dict | None = None,
    source: ToolSource | None = None,
) -> ToolDefinition:
    return build_external_definition(
        handler=ExternalHandler(name),
        name=name,
        description="外部回声工具。",
        parameters=dict(ECHO_PARAMS if parameters is None else parameters),
        risk_level=RiskLevel.LOW,
        source=source or _mcp_source(),
        ttl_s=ttl_s,
        version=version,
    )


def _ctx() -> ToolContext:
    return ToolContext(
        tenant_id="demo-tenant",
        role="ops",
        profile_name="test",
        permissions=frozenset({"*"}),
    )


# ------------------------------------------------------------------ 注册契约
def test_external_definition_registers_without_additional_properties_false() -> None:
    """MCP 定义可不带 additionalProperties=false，注册成功并保留来源/TTL 元数据。"""
    registry = ToolRegistry()
    registry.register(_external_definition())

    definition = registry.get(MCP_TOOL, MCP_VERSION)
    assert definition is not None
    assert definition.schema_mode is SchemaMode.JSON_SCHEMA
    assert definition.source.kind == "mcp"
    assert definition.source.server_id == "demo"
    assert definition.source.original_name == "echo"
    assert definition.source.label == "mcp:demo"
    assert definition.ttl_s == 30.0
    # 不篡改远端 schema 语义：不额外注入 additionalProperties
    assert "additionalProperties" not in definition.schema.parameters

    row = registry.describe()[0]
    assert row["source"] == {
        "kind": "mcp",
        "server_id": "demo",
        "original_name": "echo",
        "transport": "stdio",
    }
    assert row["ttl_s"] == 30.0
    assert row["expired"] is False
    assert row["schema_mode"] == "json_schema"


def test_local_pydantic_definition_still_requires_additional_properties_false() -> None:
    """本地 pydantic 工具注册校验不放松：缺 additionalProperties=false 仍被拒绝。"""
    registry = ToolRegistry()
    valid = build_definition(
        handler=LocalHandler(),
        description="本地回声。",
        risk_level=RiskLevel.LOW,
        version="1",
    )
    registry.register(valid)

    bad = replace(
        valid,
        schema=ToolSchema(name="local_echo", description="本地回声。", parameters={"type": "object", "properties": {}}),
    )
    with pytest.raises(ValueError, match="additionalProperties"):
        registry.register(replace(bad, version="2"))


def test_external_definition_rejects_bad_schema_and_ttl_but_is_source_agnostic() -> None:
    """外部定义注册期校验：非法 JSON Schema、非法 ttl 必须拒绝；来源完整性由适配层约束（内核不枚举来源）。"""
    registry = ToolRegistry()
    bad_schema = {"type": "object", "properties": {"x": {"type": "not-a-type"}}}
    with pytest.raises(ValueError):
        registry.register(_external_definition(parameters=bad_schema))

    # 内核只做来源无关校验：缺少 server_id/original_name 的外部来源也能注册
    incomplete_source = ToolSource(kind="mcp", server_id="demo")
    registry.register(_external_definition(source=incomplete_source, version="incomplete1"))
    assert registry.get(MCP_TOOL, "incomplete1").source.kind == "mcp"

    with pytest.raises(ValueError, match="ttl_s"):
        registry.register(_external_definition(ttl_s=0.0))
    with pytest.raises(ValueError, match="ttl_s"):
        registry.register(_external_definition(ttl_s=-5.0))


# ------------------------------------------------------------------ 外部参数校验
def test_validate_external_arguments_success_and_passthrough() -> None:
    """合法参数原样返回（不注入默认值、不强制拒绝额外字段）。"""
    assert validate_external_arguments(ECHO_PARAMS, '{"text": "hi"}') == {"text": "hi"}
    # 远端 schema 未声明 additionalProperties=false，额外字段必须放行
    assert validate_external_arguments(ECHO_PARAMS, '{"text": "hi", "extra": 1}') == {
        "text": "hi",
        "extra": 1,
    }
    # 空字符串按无参对象处理（由 schema 决定是否报 required）
    assert validate_external_arguments({"type": "object", "properties": {}}, "") == {}


def _validation_error(parameters: dict, raw: str) -> ToolExecutionError:
    with pytest.raises(ToolExecutionError) as excinfo:
        validate_external_arguments(parameters, raw)
    return excinfo.value


def test_validate_external_arguments_missing_required_reports_field_path() -> None:
    """缺失必填字段：INVALID_ARGUMENTS + schema_validation_failed，path 精确到字段名。"""
    error = _validation_error(ECHO_PARAMS, "{}")
    assert error.code is ToolErrorCode.INVALID_ARGUMENTS
    assert error.retryable is True
    assert error.details["reason"] == "schema_validation_failed"
    first = error.details["errors"][0]
    assert first["path"] == "text"
    assert first["type"] == "required"


def test_validate_external_arguments_type_error_reports_path() -> None:
    """类型不符：errors 中带上嵌套路径与 validator 类型。"""
    schema = {
        "type": "object",
        "properties": {"user": {"type": "object", "properties": {"age": {"type": "integer"}}}},
        "required": ["user"],
    }
    error = _validation_error(schema, '{"user": {"age": "old"}}')
    assert error.details["reason"] == "schema_validation_failed"
    assert error.details["errors"][0]["path"] == "user.age"
    assert error.details["errors"][0]["type"] == "type"


def test_validate_external_arguments_malformed_and_non_object() -> None:
    """非法 JSON / 非对象参数：与 pydantic 路径同构的前置错误原因。"""
    malformed = _validation_error(ECHO_PARAMS, "{not json")
    assert malformed.code is ToolErrorCode.INVALID_ARGUMENTS
    assert malformed.details["reason"] == "malformed_json"
    assert malformed.retryable is True

    not_object = _validation_error(ECHO_PARAMS, "[1, 2]")
    assert not_object.code is ToolErrorCode.INVALID_ARGUMENTS
    assert not_object.details["reason"] == "arguments_not_object"
    assert not_object.retryable is True


# ------------------------------------------------------------------ TTL 生命周期
def test_ttl_expiry_hides_new_snapshot_and_old_snapshot_gets_tool_expired() -> None:
    """TTL 到期：新快照不再包含该工具；旧快照调用返回可重试的 TOOL_EXPIRED。"""
    clock = FakeClock()
    registry = ToolRegistry(clock=clock)
    definition = _external_definition(ttl_s=10.0)
    registry.register(definition)

    profile = profile_of((MCP_TOOL, MCP_VERSION), name="test")
    ctx = _ctx()
    runtime = ToolRuntime(registry=registry)

    before = registry.build_snapshot(profile=profile, ctx=ctx)
    assert before.names() == [MCP_TOOL]
    assert registry.expires_at(MCP_TOOL, MCP_VERSION) == 10.0

    clock.advance(10.0)
    assert registry.is_expired(MCP_TOOL, MCP_VERSION) is True
    assert registry.describe()[0]["expired"] is True

    after = registry.build_snapshot(profile=profile, ctx=ctx)
    assert after.names() == []

    # 旧快照仍指向该版本：Runtime 不静默使用过期契约，而是返回 TOOL_EXPIRED
    call = ToolCall(
        tool_call_id="c1",
        name=MCP_TOOL,
        arguments_json='{"text": "hi"}',
        snapshot_id=before.snapshot_id,
    )
    result = run(runtime.execute(call, ctx, before))
    assert result.ok is False
    assert result.error is not None
    assert result.error.code is ToolErrorCode.TOOL_EXPIRED
    assert result.error.retryable is True
    assert result.error.details == {"tool": MCP_TOOL}


def test_renew_ttl_restores_visibility_and_execution() -> None:
    """续期后过期状态解除：新快照重新可见，旧快照调用恢复成功，版本号不变。"""
    clock = FakeClock()
    registry = ToolRegistry(clock=clock)
    registry.register(_external_definition(ttl_s=10.0))

    profile = profile_of((MCP_TOOL, MCP_VERSION), name="test")
    ctx = _ctx()
    runtime = ToolRuntime(registry=registry)
    snapshot = registry.build_snapshot(profile=profile, ctx=ctx)

    clock.advance(10.0)
    assert registry.build_snapshot(profile=profile, ctx=ctx).names() == []

    new_expiry = registry.renew_ttl(MCP_TOOL, MCP_VERSION, 10.0)
    assert new_expiry == 20.0
    assert registry.is_expired(MCP_TOOL, MCP_VERSION) is False
    assert registry.build_snapshot(profile=profile, ctx=ctx).names() == [MCP_TOOL]
    assert registry.versions(MCP_TOOL) == [MCP_VERSION]

    call = ToolCall(tool_call_id="c2", name=MCP_TOOL, arguments_json='{"text": "hi"}', snapshot_id=snapshot.snapshot_id)
    result = run(runtime.execute(call, ctx, snapshot))
    assert result.ok is True
    assert result.content == {"echo": {"text": "hi"}}


def test_ttl_none_never_expires() -> None:
    """本地工具 ttl_s=None：无论时钟推进多久都不过期。"""
    clock = FakeClock()
    registry = ToolRegistry(clock=clock)
    registry.register(
        build_definition(
            handler=LocalHandler(),
            description="本地回声。",
            risk_level=RiskLevel.LOW,
            version="1",
        )
    )
    clock.advance(10**9)
    assert registry.is_expired("local_echo", "1") is False
    assert registry.expires_at("local_echo", "1") is None
    profile = profile_of(("local_echo", "1"), name="test")
    assert registry.build_snapshot(profile=profile, ctx=_ctx()).names() == ["local_echo"]


def test_renew_ttl_missing_tool_raises_structured_error() -> None:
    """给未注册版本续期：返回 TOOL_NOT_FOUND 结构化错误。"""
    registry = ToolRegistry()
    with pytest.raises(ToolExecutionError) as excinfo:
        registry.renew_ttl("missing_tool", "1", 10.0)
    assert excinfo.value.code is ToolErrorCode.TOOL_NOT_FOUND


# ------------------------------------------------------------------ 契约不泄漏
def test_ttl_and_source_metadata_never_enter_public_tools() -> None:
    """source/ttl/handler 等内部元数据只存在于 Registry，不下发给模型。"""
    registry = ToolRegistry()
    registry.register(_external_definition())
    registry.register(
        build_definition(handler=LocalHandler(), description="本地回声。", risk_level=RiskLevel.LOW, version="1")
    )

    profile = profile_of((MCP_TOOL, MCP_VERSION), ("local_echo", "1"), name="test")
    snapshot = registry.build_snapshot(profile=profile, ctx=_ctx())
    tools = snapshot.public_tools()
    # public_tools 按工具名排序："local_echo" < "mcp_demo_echo"
    assert [tool["function"]["name"] for tool in tools] == ["local_echo", MCP_TOOL]

    for tool in tools:
        assert set(tool) == {"type", "function"}
        assert set(tool["function"]) == {"name", "description", "parameters"}

    dumped = json.dumps(tools, ensure_ascii=False)
    for forbidden in ("ttl", "source", "original_name", "transport", "handler", "Handler", "MCPToolHandler"):
        assert forbidden not in dumped
