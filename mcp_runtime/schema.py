"""MCP 工具 inputSchema 的规范化、限制、指纹与版本号派生。

约束:
    1. 顶层必须是 object（function calling 约定 arguments 为 JSON 对象）；
    2. 不篡改 server schema 的语义（尤其不强行加 additionalProperties=false），
       只补足顶层 type/properties 这类结构必需项；
    3. 对不可信 schema 设大小 / 深度 / 属性数量上限，防止恶意 schema 消耗资源；
    4. 指纹由规范化后的 canonical JSON 计算，用于判定契约是否变化与派生版本号。
"""

from __future__ import annotations

import hashlib
from typing import Any, Mapping

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError

from tool_runtime.errors import jsonable
from tool_runtime.models import canonical_json

MAX_SCHEMA_BYTES = 64 * 1024
MAX_SCHEMA_DEPTH = 32
MAX_SCHEMA_PROPERTIES = 200


class MCPSchemaError(ValueError):
    """远端 inputSchema 不可用（拒绝该工具并告警，不中断同 server 其它工具）。"""


def _assert_limits(schema: dict[str, Any]) -> None:
    """检查深度与 properties 数量上限（迭代实现，避免深递归爆栈）。"""
    stack: list[tuple[Any, int]] = [(schema, 1)]
    property_count = 0
    while stack:
        node, depth = stack.pop()
        if depth > MAX_SCHEMA_DEPTH:
            raise MCPSchemaError(f"inputSchema 嵌套深度超过上限 {MAX_SCHEMA_DEPTH}")
        if isinstance(node, dict):
            properties = node.get("properties")
            if isinstance(properties, dict):
                property_count += len(properties)
                if property_count > MAX_SCHEMA_PROPERTIES:
                    raise MCPSchemaError(f"inputSchema 属性数量超过上限 {MAX_SCHEMA_PROPERTIES}")
            for value in node.values():
                if isinstance(value, (dict, list)):
                    stack.append((value, depth + 1))
        elif isinstance(node, list):
            for value in node:
                if isinstance(value, (dict, list)):
                    stack.append((value, depth + 1))


def normalize_input_schema(raw_schema: Mapping[str, Any] | None) -> dict[str, Any]:
    """规范化远端 inputSchema 并校验其合法性。

    参数:
        raw_schema: server 返回的 inputSchema（可能为 None / 非对象 / 缺顶层字段）。

    返回:
        纯 JSON 结构的规范化 schema（顶层 type=object 且带 properties）。

    异常:
        MCPSchemaError: 非对象 / 顶层 type 不是 object / 超限 / 非法 JSON Schema。
    """
    if raw_schema is None:
        raw_schema = {}
    if not isinstance(raw_schema, Mapping):
        raise MCPSchemaError("inputSchema 必须是 JSON 对象")

    schema = jsonable(dict(raw_schema))
    if not isinstance(schema, dict):
        raise MCPSchemaError("inputSchema 必须是 JSON 对象")

    top_type = schema.get("type")
    if top_type is None:
        # 有些 server 只给 properties 不给 type，按对象语义补全
        schema["type"] = "object"
    elif top_type != "object":
        raise MCPSchemaError(f"inputSchema 顶层 type 必须为 object，实际为 {top_type!r}")

    properties = schema.get("properties")
    if properties is None:
        schema["properties"] = {}
    elif not isinstance(properties, dict):
        raise MCPSchemaError("inputSchema.properties 必须是对象")

    _assert_limits(schema)

    try:
        encoded = canonical_json(schema)
    except (TypeError, ValueError) as exc:
        raise MCPSchemaError(f"inputSchema 无法序列化：{exc}") from None
    if len(encoded.encode("utf-8")) > MAX_SCHEMA_BYTES:
        raise MCPSchemaError(f"inputSchema 体积超过上限 {MAX_SCHEMA_BYTES} 字节")

    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError as exc:
        raise MCPSchemaError(f"inputSchema 不是合法 JSON Schema：{exc.message}") from None

    return schema


def schema_signature(parameters: Mapping[str, Any]) -> str:
    """计算参数 schema 的稳定指纹（sha256 hex），契约一变指纹就变。"""
    return hashlib.sha256(canonical_json(dict(parameters)).encode("utf-8")).hexdigest()


def version_from_signature(parameters: Mapping[str, Any]) -> str:
    """由 schema 指纹派生确定性版本号（形如 ``s1a2b3c4d``，符合 VERSION_PATTERN）。

    说明:
        同名同 schema → 同版本号（幂等刷新）；schema 变化 → 新版本号，
        配合“新版本注册 + 旧版本退役”保证快照钉版语义不被破坏。
    """
    return f"s{schema_signature(parameters)[:8]}"
