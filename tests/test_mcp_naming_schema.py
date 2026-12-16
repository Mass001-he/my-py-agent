"""MCP 名称映射与 inputSchema 规范化测试。"""

from __future__ import annotations

import pytest

from mcp_runtime.naming import MAX_NAME_LENGTH, map_tool_name
from mcp_runtime.schema import (
    MAX_SCHEMA_DEPTH,
    MAX_SCHEMA_PROPERTIES,
    MCPSchemaError,
    normalize_input_schema,
    schema_signature,
    version_from_signature,
)
from tool_runtime.models import TOOL_NAME_PATTERN


# ------------------------------------------------------------------ 名称映射
def test_map_tool_name_basic_form() -> None:
    """常规名称映射为 mcp_<server>_<tool>，并满足 TOOL_NAME_PATTERN。"""
    mapped = map_tool_name("weather", "get_weather")
    assert mapped == "mcp_weather_get_weather"
    assert TOOL_NAME_PATTERN.match(mapped)
    # 确定性：同输入同输出
    assert map_tool_name("weather", "get_weather") == mapped


def test_map_tool_name_sanitizes_illegal_chars() -> None:
    """点号/斜杠/空格等非法字符清洗为下划线，仍保证合法与确定性。"""
    mapped = map_tool_name("demo", "a.b/c d")
    assert mapped == "mcp_demo_a_b_c_d"
    assert TOOL_NAME_PATTERN.match(mapped)

    chinese = map_tool_name("demo", "查询天气")
    assert TOOL_NAME_PATTERN.match(chinese)
    assert chinese == map_tool_name("demo", "查询天气")


def test_map_tool_name_truncates_long_names_with_stable_hash() -> None:
    """超长名称截断到 64 字符以内，并用哈希后缀区分不同原名。"""
    first = map_tool_name("server", "x" * 200)
    second = map_tool_name("server", "x" * 199 + "y")

    for name in (first, second):
        assert len(name) <= MAX_NAME_LENGTH
        assert TOOL_NAME_PATTERN.match(name)
    assert first != second
    # 同输入稳定
    assert map_tool_name("server", "x" * 200) == first


def test_map_tool_name_handles_long_server_id_and_empty_remote_name() -> None:
    """超长 server id 仍输出合法名；空远端名用 tool 兜底。"""
    long_server = map_tool_name("s" * 32, "some_tool")
    assert len(long_server) <= MAX_NAME_LENGTH
    assert TOOL_NAME_PATTERN.match(long_server)

    empty_remote = map_tool_name("demo", "")
    assert empty_remote == "mcp_demo_tool"
    assert TOOL_NAME_PATTERN.match(empty_remote)


# ------------------------------------------------------------------ inputSchema 规范化
def test_normalize_adds_defaults_and_keeps_semantics() -> None:
    """顶层补 type=object / properties；不注入 additionalProperties=false。"""
    assert normalize_input_schema(None) == {"type": "object", "properties": {}}
    assert normalize_input_schema({}) == {"type": "object", "properties": {}}

    normalized = normalize_input_schema({"properties": {"city": {"type": "string"}}})
    assert normalized == {
        "type": "object",
        "properties": {"city": {"type": "string"}},
    }
    assert "additionalProperties" not in normalized

    # 远端显式声明的 additionalProperties 语义保留
    strict = normalize_input_schema({"type": "object", "properties": {}, "additionalProperties": False})
    assert strict["additionalProperties"] is False

    # 返回深拷贝：修改结果不影响入参
    raw = {"type": "object", "properties": {"a": {"type": "string"}}}
    result = normalize_input_schema(raw)
    result["properties"]["a"]["type"] = "integer"
    assert raw["properties"]["a"]["type"] == "string"


def test_normalize_rejects_invalid_shapes_and_schemas() -> None:
    """非对象 / 顶层非 object / properties 非对象 / 非法 JSON Schema 一律拒绝。"""
    with pytest.raises(MCPSchemaError):
        normalize_input_schema(["not", "a", "mapping"])
    with pytest.raises(MCPSchemaError):
        normalize_input_schema({"type": "array"})
    with pytest.raises(MCPSchemaError):
        normalize_input_schema({"type": "object", "properties": []})
    with pytest.raises(MCPSchemaError):
        normalize_input_schema({"type": "object", "properties": {"x": {"type": "not-a-type"}}})


def test_normalize_enforces_depth_property_count_and_size_limits() -> None:
    """深度 / 属性数量 / 体积上限：防不可信 schema 消耗资源。"""
    # 构造超深嵌套 schema
    deep: dict = {"type": "string"}
    for _ in range(MAX_SCHEMA_DEPTH + 2):
        deep = {"type": "object", "properties": {"child": deep}}
    with pytest.raises(MCPSchemaError, match="深度"):
        normalize_input_schema(deep)

    too_many = {
        "type": "object",
        "properties": {f"p{i}": {"type": "string"} for i in range(MAX_SCHEMA_PROPERTIES + 1)},
    }
    with pytest.raises(MCPSchemaError, match="属性数量"):
        normalize_input_schema(too_many)

    too_big = {
        "type": "object",
        "properties": {"a": {"type": "string", "description": "x" * (70 * 1024)}},
    }
    with pytest.raises(MCPSchemaError, match="体积"):
        normalize_input_schema(too_big)


def test_schema_signature_and_version_are_deterministic() -> None:
    """指纹与版本号由规范化 schema 稳定派生；schema 变化则版本变化。"""
    first = normalize_input_schema(
        {"type": "object", "properties": {"a": {"type": "string"}, "b": {"type": "integer"}}}
    )
    reordered = normalize_input_schema(
        {"properties": {"b": {"type": "integer"}, "a": {"type": "string"}}, "type": "object"}
    )
    changed = normalize_input_schema(
        {"type": "object", "properties": {"a": {"type": "string"}, "b": {"type": "string"}}}
    )

    assert schema_signature(first) == schema_signature(reordered)
    assert schema_signature(first) != schema_signature(changed)

    version = version_from_signature(first)
    assert version == version_from_signature(reordered)
    assert version != version_from_signature(changed)
    assert len(version) == 9
    assert version.startswith("s")
    assert all(ch in "0123456789abcdef" for ch in version[1:])
