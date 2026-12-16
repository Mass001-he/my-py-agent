"""MCP 配置解析测试：合法配置字段映射、非法配置拒绝、默认拒绝与权限点默认值。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from mcp_runtime.config import MCPConfigError, MCPServerConfig, load_mcp_config
from tool_runtime.models import RiskLevel


def _write(path: Path, payload: object) -> Path:
    """把 payload 写入 JSON 文件（字符串原样写入，便于构造非法 JSON）。"""
    if isinstance(payload, str):
        path.write_text(payload, encoding="utf-8")
    else:
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


def test_load_missing_or_none_returns_empty_config(tmp_path: Path) -> None:
    """未配置路径或文件不存在：返回空配置（MCP 未启用），不报错。"""
    assert load_mcp_config(None).servers == ()
    assert load_mcp_config(tmp_path / "missing.json").servers == ()


def test_load_valid_config_parses_all_fields(tmp_path: Path) -> None:
    """合法配置完整解析：stdio 与 streamable_http、治理字段、数值字段与枚举。"""
    path = _write(
        tmp_path / "mcp.json",
        {
            "servers": [
                {
                    "id": "weather",
                    "enabled": True,
                    "transport": "stdio",
                    "command": "python",
                    "args": ["-m", "weather_mcp"],
                    "env_allowlist": ["WEATHER_API_KEY"],
                    "ttl_s": 60,
                    "timeout_s": 5,
                    "connect_timeout_s": 3,
                    "fail_policy": "skip",
                    "default_risk": "high",
                    "permissions": ["tool.weather.read"],
                    "include_tools": ["get_weather", "list_cities"],
                    "exclude_tools": ["delete_city"],
                    "expose_to_profiles": ["customer_service", "ops"],
                    "on_schema_change": "repin",
                    "auto_expose_new_tools": True,
                },
                {
                    "id": "docs",
                    "transport": "streamable_http",
                    "url": "http://127.0.0.1:9999/mcp",
                    "headers_env": {"Authorization": "DOCS_MCP_TOKEN"},
                    "include_tools": ["*"],
                },
                {
                    # 未启用的模板 server 允许缺少 command / url
                    "id": "template",
                    "enabled": False,
                    "transport": "stdio",
                },
            ]
        },
    )
    config = load_mcp_config(path)
    assert [server.id for server in config.servers] == ["weather", "docs", "template"]

    weather = config.servers[0]
    assert weather.enabled is True
    assert weather.command == "python"
    assert weather.args == ("-m", "weather_mcp")
    assert weather.env_allowlist == ("WEATHER_API_KEY",)
    assert weather.ttl_s == 60.0
    assert weather.timeout_s == 5.0
    assert weather.connect_timeout_s == 3.0
    assert weather.fail_policy == "skip"
    assert weather.default_risk is RiskLevel.HIGH
    assert weather.resolved_permissions() == ("tool.weather.read",)
    assert weather.include_tools == ("get_weather", "list_cities")
    assert weather.exclude_tools == ("delete_city",)
    assert weather.expose_to_profiles == ("customer_service", "ops")
    assert weather.on_schema_change == "repin"
    assert weather.auto_expose_new_tools is True

    docs = config.servers[1]
    assert docs.transport == "streamable_http"
    assert docs.url == "http://127.0.0.1:9999/mcp"
    assert docs.headers_env == {"Authorization": "DOCS_MCP_TOKEN"}
    # 默认值：MEDIUM 风险、300s TTL、8s 超时、fail_fast、freeze、不自动暴露
    assert docs.default_risk is RiskLevel.MEDIUM
    assert docs.ttl_s == 300.0
    assert docs.timeout_s == 8.0
    assert docs.fail_policy == "fail_fast"
    assert docs.on_schema_change == "freeze"
    assert docs.auto_expose_new_tools is False

    template = config.servers[2]
    assert template.enabled is False
    assert template.command == ""


@pytest.mark.parametrize(
    "payload",
    [
        "{invalid json",
        "[]",
        {"servers": {}},
        {"servers": ["not-object"]},
        {"servers": [{"id": ""}]},
        {"servers": [{"id": "bad id!"}]},
        {"servers": [{"id": "a"}, {"id": "a", "command": "x"}]},
        {"servers": [{"id": "a", "command": "x", "enabled": "yes"}]},
        {"servers": [{"id": "a", "command": "x", "transport": "websocket"}]},
        {"servers": [{"id": "a", "transport": "stdio"}]},
        {"servers": [{"id": "a", "transport": "streamable_http"}]},
        {"servers": [{"id": "a", "command": "x", "fail_policy": "retry"}]},
        {"servers": [{"id": "a", "command": "x", "on_schema_change": "drop"}]},
        {"servers": [{"id": "a", "command": "x", "default_risk": "EXTREME"}]},
        {"servers": [{"id": "a", "command": "x", "ttl_s": 0}]},
        {"servers": [{"id": "a", "command": "x", "ttl_s": -1}]},
        {"servers": [{"id": "a", "command": "x", "timeout_s": "fast"}]},
        {"servers": [{"id": "a", "command": "x", "connect_timeout_s": 0}]},
        {"servers": [{"id": "a", "command": "x", "args": [1, 2]}]},
        {"servers": [{"id": "a", "command": "x", "include_tools": "get_weather"}]},
        {"servers": [{"id": "a", "command": "x", "headers_env": {"A": 1}}]},
        {"servers": [{"id": "a", "command": "x", "auto_expose_new_tools": "true"}]},
    ],
)
def test_invalid_config_is_rejected(tmp_path: Path, payload: object) -> None:
    """非法配置（JSON/结构/id/枚举/数值/类型）一律抛 MCPConfigError。"""
    path = _write(tmp_path / "bad.json", payload)
    with pytest.raises(MCPConfigError):
        load_mcp_config(path)


def test_default_deny_and_allowlist_semantics() -> None:
    """include_tools 默认空 = 全部拒绝；支持 "*" 通配；exclude 优先于 include。"""
    default = MCPServerConfig(id="demo", command="fake")
    assert default.allows_tool("echo") is False

    wildcard = MCPServerConfig(id="demo", command="fake", include_tools=("*",))
    assert wildcard.allows_tool("anything") is True

    excluded = MCPServerConfig(id="demo", command="fake", include_tools=("*",), exclude_tools=("danger",))
    assert excluded.allows_tool("danger") is False
    assert excluded.allows_tool("echo") is True

    listed = MCPServerConfig(id="demo", command="fake", include_tools=("echo",), exclude_tools=("echo",))
    assert listed.allows_tool("echo") is False
    assert listed.allows_tool("other") is False

    partial = MCPServerConfig(id="demo", command="fake", include_tools=("echo", "ping"))
    assert partial.allows_tool("echo") is True
    assert partial.allows_tool("pong") is False


def test_resolved_permissions_default_and_override() -> None:
    """未显式配置权限时使用独立默认权限点 tool.mcp.<id>.call；显式配置优先生效。"""
    default = MCPServerConfig(id="weather", command="fake")
    assert default.resolved_permissions() == ("tool.mcp.weather.call",)

    custom = MCPServerConfig(id="weather", command="fake", permissions=("tool.weather.read",))
    assert custom.resolved_permissions() == ("tool.weather.read",)
