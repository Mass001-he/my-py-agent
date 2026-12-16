"""MCP 测试公共工具：假时钟、远端工具/配置/上下文构造。"""

from __future__ import annotations

from typing import Any

from mcp_runtime import MCPServerConfig, MCPToolInfo
from tool_runtime.context import ToolContext

MCP_TOOL = "mcp_demo_echo"

ECHO_SCHEMA = {
    "type": "object",
    "properties": {"text": {"type": "string"}},
    "required": ["text"],
}
# 在 ECHO_SCHEMA 基础上多一个属性的新 schema（模拟远端契约变化）
ECHO_SCHEMA_V2 = {
    "type": "object",
    "properties": {"text": {"type": "string"}, "loud": {"type": "boolean"}},
    "required": ["text"],
}
PING_SCHEMA = {
    "type": "object",
    "properties": {"target": {"type": "string"}},
    "required": ["target"],
}


class FakeClock:
    """可手动推进的单调时钟替身（共享给 ToolRegistry 与 Host）。"""

    def __init__(self, now: float = 0.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def tool_info(
    name: str = "echo",
    *,
    description: str = "回声工具",
    schema: dict[str, Any] | None = None,
) -> MCPToolInfo:
    """构造 MCPToolInfo；未显式给 schema 时 echo 用 ECHO_SCHEMA，其它用 PING_SCHEMA。"""
    if schema is None:
        schema = ECHO_SCHEMA if name == "echo" else PING_SCHEMA
    return MCPToolInfo(name=name, description=description, input_schema=schema)


def server_config(**overrides: Any) -> MCPServerConfig:
    """构造测试用 MCPServerConfig（默认 include "*"、暴露给 ops、ttl 300s）。"""
    defaults: dict[str, Any] = {
        "id": "demo",
        "transport": "stdio",
        "command": "fake",
        "include_tools": ("*",),
        "exclude_tools": (),
        "expose_to_profiles": ("ops",),
        "ttl_s": 300.0,
        "timeout_s": 2.0,
    }
    defaults.update(overrides)
    return MCPServerConfig(**defaults)


def make_ctx(permissions: Any = ("*",), **changes: Any) -> ToolContext:
    """构造测试用 ToolContext（默认 ops 能力面 + 全部权限）。"""
    base = ToolContext(
        user_id="tester",
        tenant_id="demo-tenant",
        role="ops",
        profile_name="ops",
        permissions=frozenset(permissions),
    )
    return base.derive(**changes) if changes else base
