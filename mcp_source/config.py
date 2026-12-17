"""MCP server 配置解析与校验（JSON 文件，结构复杂不适合单行环境变量）。

安全约定:
    - include_tools 默认空 = 不暴露任何工具（默认拒绝）；
    - 风险等级与权限由宿主配置决定，绝不采信 MCP server 自报；
    - 凭据不写在配置文件里，stdio 用 env_allowlist、HTTP 用 headers_env 指向环境变量名。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

from tool_runtime.models import RiskLevel

SERVER_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")
VALID_TRANSPORTS = ("stdio", "streamable_http")
VALID_FAIL_POLICIES = ("fail_fast", "skip")
VALID_SCHEMA_CHANGE_POLICIES = ("freeze", "repin")


class MCPConfigError(ValueError):
    """MCP 配置非法（启动期直接失败，与现有装配校验一致）。"""


@dataclass(frozen=True)
class MCPServerConfig:
    """单个 MCP server 的接入配置。"""

    id: str
    enabled: bool = True
    transport: str = "stdio"
    # ---- stdio 传输 ----
    command: str = ""
    args: tuple[str, ...] = ()
    env_allowlist: tuple[str, ...] = ()
    # ---- streamable_http 传输 ----
    url: str = ""
    headers_env: Mapping[str, str] = field(default_factory=dict)
    # ---- 生命周期与 TTL ----
    ttl_s: float = 300.0
    timeout_s: float = 8.0
    connect_timeout_s: float = 10.0
    fail_policy: str = "fail_fast"
    # ---- 治理：风险 / 权限 / 暴露范围 ----
    default_risk: RiskLevel = RiskLevel.MEDIUM
    permissions: tuple[str, ...] = ()
    include_tools: tuple[str, ...] = ()  # 空 = 默认拒绝
    exclude_tools: tuple[str, ...] = ()
    expose_to_profiles: tuple[str, ...] = ()
    on_schema_change: str = "freeze"
    auto_expose_new_tools: bool = False

    def resolved_permissions(self) -> tuple[str, ...]:
        """返回该 server 工具所需权限；未显式配置时授予独立默认权限点。"""
        if self.permissions:
            return self.permissions
        return (f"tool.mcp.{self.id}.call",)

    def allows_tool(self, remote_name: str) -> bool:
        """判断远端工具是否通过白名单过滤（默认拒绝）。"""
        if remote_name in self.exclude_tools:
            return False
        if not self.include_tools:
            return False
        return "*" in self.include_tools or remote_name in self.include_tools


@dataclass(frozen=True)
class MCPConfig:
    """全部 MCP server 配置。"""

    servers: tuple[MCPServerConfig, ...] = ()


def _as_str_tuple(value: Any, *, field_name: str, server_id: str) -> tuple[str, ...]:
    """解析字符串列表字段（必须是 list，且元素都是 str）。"""
    if value is None:
        return ()
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise MCPConfigError(f"MCP server {server_id} 的 {field_name} 必须是字符串数组")
    return tuple(item.strip() for item in value if item.strip())


def _as_positive_float(value: Any, *, field_name: str, server_id: str, default: float) -> float:
    """解析正数浮点字段；缺省用默认值，非法值直接报错。"""
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise MCPConfigError(f"MCP server {server_id} 的 {field_name} 必须是数字")
    number = float(value)
    if number <= 0:
        raise MCPConfigError(f"MCP server {server_id} 的 {field_name} 必须为正数")
    return number


def _parse_headers_env(value: Any, *, server_id: str) -> dict[str, str]:
    """解析 headers_env（header 名 -> 环境变量名），只保存变量名不保存值。"""
    if value is None:
        return {}
    if not isinstance(value, Mapping) or not all(
        isinstance(key, str) and isinstance(item, str) for key, item in value.items()
    ):
        raise MCPConfigError(f"MCP server {server_id} 的 headers_env 必须是 字符串->字符串 对象")
    return {key.strip(): item.strip() for key, item in value.items() if key.strip() and item.strip()}


def _parse_server(payload: Mapping[str, Any]) -> MCPServerConfig:
    """解析并校验单个 server 配置项。"""
    server_id = str(payload.get("id", "")).strip()
    if not SERVER_ID_PATTERN.match(server_id):
        raise MCPConfigError(f"MCP server id 非法：{server_id!r}（需匹配 {SERVER_ID_PATTERN.pattern}）")

    enabled = payload.get("enabled", True)
    if not isinstance(enabled, bool):
        raise MCPConfigError(f"MCP server {server_id} 的 enabled 必须是布尔值")

    transport = str(payload.get("transport", "stdio")).strip()
    if transport not in VALID_TRANSPORTS:
        raise MCPConfigError(
            f"MCP server {server_id} 的 transport 非法：{transport!r}（可选 {', '.join(VALID_TRANSPORTS)}）"
        )

    command = str(payload.get("command", "")).strip()
    url = str(payload.get("url", "")).strip()
    # 仅对启用的 server 强制传输必填项，允许仓库里保留未启用的模板配置
    if enabled and transport == "stdio" and not command:
        raise MCPConfigError(f"MCP server {server_id} 使用 stdio，但缺少 command")
    if enabled and transport == "streamable_http" and not url:
        raise MCPConfigError(f"MCP server {server_id} 使用 streamable_http，但缺少 url")

    fail_policy = str(payload.get("fail_policy", "fail_fast")).strip()
    if fail_policy not in VALID_FAIL_POLICIES:
        raise MCPConfigError(
            f"MCP server {server_id} 的 fail_policy 非法：{fail_policy!r}（可选 {', '.join(VALID_FAIL_POLICIES)}）"
        )

    on_schema_change = str(payload.get("on_schema_change", "freeze")).strip()
    if on_schema_change not in VALID_SCHEMA_CHANGE_POLICIES:
        raise MCPConfigError(
            f"MCP server {server_id} 的 on_schema_change 非法：{on_schema_change!r}"
            f"（可选 {', '.join(VALID_SCHEMA_CHANGE_POLICIES)}）"
        )

    risk_raw = str(payload.get("default_risk", "MEDIUM")).strip().upper()
    try:
        default_risk = RiskLevel(risk_raw)
    except ValueError:
        raise MCPConfigError(f"MCP server {server_id} 的 default_risk 非法：{risk_raw!r}") from None

    auto_expose = payload.get("auto_expose_new_tools", False)
    if not isinstance(auto_expose, bool):
        raise MCPConfigError(f"MCP server {server_id} 的 auto_expose_new_tools 必须是布尔值")

    return MCPServerConfig(
        id=server_id,
        enabled=enabled,
        transport=transport,
        command=command,
        args=_as_str_tuple(payload.get("args"), field_name="args", server_id=server_id),
        env_allowlist=_as_str_tuple(payload.get("env_allowlist"), field_name="env_allowlist", server_id=server_id),
        url=url,
        headers_env=_parse_headers_env(payload.get("headers_env"), server_id=server_id),
        ttl_s=_as_positive_float(payload.get("ttl_s"), field_name="ttl_s", server_id=server_id, default=300.0),
        timeout_s=_as_positive_float(
            payload.get("timeout_s"), field_name="timeout_s", server_id=server_id, default=8.0
        ),
        connect_timeout_s=_as_positive_float(
            payload.get("connect_timeout_s"), field_name="connect_timeout_s", server_id=server_id, default=10.0
        ),
        fail_policy=fail_policy,
        default_risk=default_risk,
        permissions=_as_str_tuple(payload.get("permissions"), field_name="permissions", server_id=server_id),
        include_tools=_as_str_tuple(payload.get("include_tools"), field_name="include_tools", server_id=server_id),
        exclude_tools=_as_str_tuple(payload.get("exclude_tools"), field_name="exclude_tools", server_id=server_id),
        expose_to_profiles=_as_str_tuple(
            payload.get("expose_to_profiles"), field_name="expose_to_profiles", server_id=server_id
        ),
        on_schema_change=on_schema_change,
        auto_expose_new_tools=auto_expose,
    )


def load_mcp_config(path: str | Path | None) -> MCPConfig:
    """从 JSON 文件加载 MCP 配置。

    参数:
        path: 配置文件路径；None 或文件不存在时返回空配置（MCP 未启用）。

    返回:
        MCPConfig。

    异常:
        MCPConfigError: JSON 非法、字段类型错误、id 重复或值域非法。
    """
    if path is None:
        return MCPConfig()
    config_path = Path(path)
    if not config_path.exists():
        return MCPConfig()
    try:
        raw = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise MCPConfigError(f"读取 MCP 配置失败：{config_path}（{exc}）") from None
    if not isinstance(raw, Mapping):
        raise MCPConfigError("MCP 配置根节点必须是 JSON 对象")

    servers_raw = raw.get("servers", [])
    if not isinstance(servers_raw, list):
        raise MCPConfigError("MCP 配置的 servers 必须是数组")

    servers: list[MCPServerConfig] = []
    seen_ids: set[str] = set()
    for item in servers_raw:
        if not isinstance(item, Mapping):
            raise MCPConfigError("MCP 配置的 servers 元素必须是对象")
        server = _parse_server(item)
        if server.id in seen_ids:
            raise MCPConfigError(f"MCP server id 重复：{server.id}")
        seen_ids.add(server.id)
        servers.append(server)
    return MCPConfig(servers=tuple(servers))
