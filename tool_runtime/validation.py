"""参数校验层：本地工具以 pydantic v2 为唯一 schema 真相源；外部来源工具使用外部 JSON Schema。

    1. schema_from_model()          —— 由 Handler.ArgsModel 派生下发给模型的 JSON Schema（剥离 title、强制 additionalProperties=false）
    2. validate_arguments()         —— 把 LLM 原始 arguments 校验成强类型 pydantic 实例
    3. validate_external_arguments()—— 按外部 JSON Schema 校验（外部来源工具，如 MCP），返回原始 dict
    4. 校验失败统一转成 INVALID_ARGUMENTS + 结构化 details.errors

本地工具保证“模型看到的 schema 与真正执行的校验”永不漂移；外部工具以 server 下发的
inputSchema 为真相源，只做规范化与限制，不篡改其语义。
"""

from __future__ import annotations

import json
import re
from typing import Any, Iterable, Mapping

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError, ValidationError
from pydantic import BaseModel
from pydantic import ValidationError as PydanticValidationError

from .errors import ToolErrorCode, ToolExecutionError, preview
from .models import TOOL_NAME_PATTERN, ToolSchema

_STRIP_KEYS = ("title", "examples", "$schema")


def _strip(node: Any) -> Any:
    """递归剥离无关键（title / examples / $schema），保持 schema 精简。

    参数:
        node: pydantic 生成的原生 JSON Schema 片段（dict / list / 标量）。

    返回:
        剔除了无关描述字段的新结构；这些字段对模型决策无益，只会白耗 token。
    """
    if isinstance(node, dict):
        return {k: _strip(v) for k, v in node.items() if k not in _STRIP_KEYS}
    if isinstance(node, list):
        return [_strip(item) for item in node]
    return node


def schema_from_model(name: str, description: str, model: type[BaseModel]) -> ToolSchema:
    """由 pydantic 模型生成下发给模型的 ToolSchema（单一真相源）。

    参数:
        name: 工具名，必须匹配 TOOL_NAME_PATTERN（不含点号，与 function calling 限制一致）。
        description: 工具语义描述，模型靠它判断何时调用，不能为空。
        model: Handler.ArgsModel，要求声明 ``ConfigDict(extra="forbid")``。

    返回:
        ToolSchema；其 parameters 为裁剪后的 JSON Schema，且固定
        ``additionalProperties = False``，与执行期校验行为严格一致。

    异常:
        ValueError: 工具名非法，或 ArgsModel 未禁止额外字段（会造成 schema 与校验不一致）。
    """
    if not TOOL_NAME_PATTERN.match(name):
        # 注册期就拦住非法名，避免真机上 chat.completions 报 400
        raise ValueError(f"非法工具名：{name!r}（需匹配 {TOOL_NAME_PATTERN.pattern}）")
    config = getattr(model, "model_config", {}) or {}
    if config.get("extra") != "forbid":
        # extra 不为 forbid 时，pydantic 会默默接受多余字段，但 schema 声称不接受，两边就不一致了
        raise ValueError(
            f"{model.__name__} 必须声明 model_config = ConfigDict(extra='forbid')，否则 additionalProperties 与校验行为不一致"
        )

    raw = model.model_json_schema()
    parameters = _strip(raw)
    # $defs/definitions 是嵌套模型的引用表，本项目工具参数都是扁平结构，直接去除
    parameters.pop("$defs", None)
    parameters.pop("definitions", None)
    # 强制顶层是 object，并把额外字段开关固定为 False
    parameters["type"] = "object"
    parameters["additionalProperties"] = False
    if "properties" not in parameters:
        # 无参工具也需要显式的空 properties，否则部分厂商校验会报错
        parameters["properties"] = {}
    return ToolSchema(name=name, description=description, parameters=parameters)


def _format_errors(exc: PydanticValidationError) -> list[dict[str, Any]]:
    """把 pydantic 的 ValidationError 拉平成模型可读的结构化错误列表。

    参数:
        exc: pydantic 抛出的 ValidationError。

    返回:
        每个错误项包含 path（如 ``city`` / ``params.0``）、type（如 ``missing``）、
        message 与 input_preview（输入片段，仅保留 80 字符，避免回喂敏感/超长数据）。
    """
    errors: list[dict[str, Any]] = []
    for item in exc.errors():
        loc = item.get("loc") or ()
        # pydantic 的 loc 是元组，拼成 "city" / "params.0" 这种模型能直接定位的路径
        path = ".".join(str(part) for part in loc) or "$"
        errors.append(
            {
                "path": path,
                "type": item.get("type"),
                "message": item.get("msg"),
                "input_preview": preview(repr(item.get("input")), 80),
            }
        )
    return errors


def _parse_arguments_object(raw_arguments: str | None) -> dict[str, Any]:
    """把 LLM 的原始 arguments 字符串解析为 JSON 对象（两类工具共用的前置步骤）。

    参数:
        raw_arguments: LLM 返回的 arguments 原始字符串（可能为空串、非法 JSON、数组等）。

    返回:
        解析后的 dict。

    异常:
        ToolExecutionError(INVALID_ARGUMENTS): malformed_json 或 arguments_not_object，
            retryable=True，details.reason 区分两种前置错误。
    """
    # 空 arguments 视为空对象：无参工具可以用 {} 调用
    text = (raw_arguments or "").strip() or "{}"
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        # 只回传位置与片段，不回传整段 arguments，避免错误详情膨胀
        raise ToolExecutionError(
            ToolErrorCode.INVALID_ARGUMENTS,
            "arguments 不是合法 JSON，请输出严格 JSON 对象",
            {"reason": "malformed_json", "position": exc.pos, "raw_preview": preview(text)},
            retryable=True,
        ) from None

    if not isinstance(data, dict):
        # function calling 约定 arguments 必须是对象；数组/标量直接拒绝
        raise ToolExecutionError(
            ToolErrorCode.INVALID_ARGUMENTS,
            "arguments 必须是 JSON 对象（key/value），不能是数组或标量",
            {"reason": "arguments_not_object", "received_type": type(data).__name__},
            retryable=True,
        )
    return data


def validate_arguments(model: type[BaseModel], raw_arguments: str | None) -> BaseModel:
    """把 LLM 传来的原始 arguments 字符串校验成强类型 pydantic 实例。

    参数:
        model: Handler.ArgsModel，同时决定了校验规则与下发给模型的 schema。
        raw_arguments: LLM 返回的 arguments 原始字符串（可能是空串、非法 JSON、数组等）。

    返回:
        ArgsModel 实例，Handler 可以直接按属性访问（无需再判空/转型）。

    异常:
        ToolExecutionError(INVALID_ARGUMENTS): 统一的红错入口，retryable=True，
        details.reason 区分 malformed_json / arguments_not_object / schema_validation_failed。
    """
    data = _parse_arguments_object(raw_arguments)
    try:
        # 真正的类型/必填/枚举/范围/额外字段校验都在这里
        return model.model_validate(data)
    except PydanticValidationError as exc:
        errors = _format_errors(exc)
        raise ToolExecutionError(
            ToolErrorCode.INVALID_ARGUMENTS,
            f"参数校验失败（{len(errors)} 处），请按 JSON Schema 修正后重试",
            {"reason": "schema_validation_failed", "errors": errors},
            retryable=True,
        ) from None


def check_external_schema(parameters: Mapping[str, Any]) -> None:
    """在注册期校验外部 JSON Schema 本身是否合法。

    参数:
        parameters: 外部工具的参数 JSON Schema（已由调用方规范化为对象结构）。

    异常:
        ValueError: Schema 不是合法 Draft 2020-12 JSON Schema。
    """
    try:
        Draft202012Validator.check_schema(dict(parameters))
    except SchemaError as exc:
        raise ValueError(f"外部 JSON Schema 非法：{exc.message}") from None


def validate_external_arguments(parameters: Mapping[str, Any], raw_arguments: str | None) -> dict[str, Any]:
    """按外部 JSON Schema 校验 LLM 参数（外部来源工具路径，不依赖 pydantic）。

    参数:
        parameters: 工具的 JSON Schema（来自外部契约，如 MCP server 的 inputSchema，由适配层规范化）。
        raw_arguments: LLM 返回的 arguments 原始字符串。

    返回:
        通过校验的原始 dict（不注入默认值、不改写类型，保持与 server 一致）。

    异常:
        ToolExecutionError(INVALID_ARGUMENTS): 与 pydantic 路径同构的结构化错误，
        details.reason 同样区分 malformed_json / arguments_not_object / schema_validation_failed。
    """
    data = _parse_arguments_object(raw_arguments)
    validator = Draft202012Validator(dict(parameters))
    raw_errors = sorted(validator.iter_errors(data), key=lambda err: (list(err.path), err.message))
    if not raw_errors:
        return data

    errors: list[dict[str, Any]] = []
    for err in raw_errors[:50]:
        path = ".".join(str(part) for part in err.path) or "$"
        # jsonschema 的 required 错误 path 是空的，把缺失字段名提到 path，便于模型精确修正
        if err.validator == "required":
            match = _REQUIRED_PROPERTY_PATTERN.match(err.message)
            if match:
                path = match.group(1)
        errors.append(
            {
                "path": path,
                "type": err.validator,
                "message": err.message,
                "input_preview": preview(repr(err.instance), 80),
            }
        )
    raise ToolExecutionError(
        ToolErrorCode.INVALID_ARGUMENTS,
        f"参数校验失败（{len(errors)} 处），请按 JSON Schema 修正后重试",
        {"reason": "schema_validation_failed", "errors": errors},
        retryable=True,
    )


_REQUIRED_PROPERTY_PATTERN = re.compile(r"^'([^']+)' is a required property$")


def collect_error_paths(errors: Iterable[dict[str, Any]]) -> list[str]:
    """从结构化错误列表中提取出错的参数路径。

    参数:
        errors: _format_errors() / ToolError.details["errors"] 形式的错误列表。

    返回:
        路径字符串列表（如 ``["city", "params.0"]``），用于日志或断言。
    """
    return [str(item.get("path")) for item in errors]
