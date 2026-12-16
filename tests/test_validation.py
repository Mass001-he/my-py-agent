"""参数校验测试：pydantic 是唯一真相源，错误必须结构化。"""

from __future__ import annotations

from tool_runtime.context import ToolContext
from tool_runtime.errors import ToolErrorCode
from tool_runtime.models import ToolCall, ToolSnapshot
from tool_runtime.registry import ToolRegistry
from tool_runtime.runtime import ToolRuntime

from .conftest import run

WEATHER = "weather_get_weather"


def _call(arguments: str, name: str = WEATHER, call_id: str = "call_1") -> ToolCall:
    """构造一个只关心 arguments 的 ToolCall（默认打天气工具）。

    参数:
        arguments: 原始参数 JSON 字符串（可以是非法 JSON，用于测错）。
        name: 工具名。
        call_id: 调用 id。
    """
    return ToolCall(tool_call_id=call_id, name=name, arguments_json=arguments)


def test_malformed_json(runtime: ToolRuntime, ctx: ToolContext, snapshot: ToolSnapshot) -> None:
    """参数不是合法 JSON 时返回 INVALID_ARGUMENTS + malformed_json，且可重试。"""
    result = run(runtime.execute(_call('{"city": "北京"'), ctx, snapshot))
    assert not result.ok
    assert result.error is not None
    assert result.error.code is ToolErrorCode.INVALID_ARGUMENTS
    assert result.error.details["reason"] == "malformed_json"
    assert result.error.retryable is True


def test_arguments_must_be_object(runtime: ToolRuntime, ctx: ToolContext, snapshot: ToolSnapshot) -> None:
    """顶层是数组（而非对象）时也要被拒，不能直接当参数传下去。"""
    result = run(runtime.execute(_call('["北京"]'), ctx, snapshot))
    assert result.error is not None
    assert result.error.code is ToolErrorCode.INVALID_ARGUMENTS
    assert result.error.details["reason"] == "arguments_not_object"


def test_missing_required_field_has_path(runtime: ToolRuntime, ctx: ToolContext, snapshot: ToolSnapshot) -> None:
    """缺必填字段时，错误项里要带字段路径，模型才能精确定位修正。"""
    result = run(runtime.execute(_call("{}"), ctx, snapshot))
    assert result.error is not None
    assert result.error.code is ToolErrorCode.INVALID_ARGUMENTS
    errors = result.error.details["errors"]
    assert any(item["path"] == "city" for item in errors)


def test_wrong_type_reports_expected(runtime: ToolRuntime, ctx: ToolContext, snapshot: ToolSnapshot) -> None:
    """类型不匹配（city 传数字）时报错路径同样要指向 city。"""
    result = run(runtime.execute(_call('{"city": 123}'), ctx, snapshot))
    assert result.error is not None
    errors = result.error.details["errors"]
    assert any(item["path"] == "city" for item in errors)


def test_unknown_field_rejected(runtime: ToolRuntime, ctx: ToolContext, snapshot: ToolSnapshot) -> None:
    """extra=forbid：模型多传未定义字段（debug）必须被拒。"""
    result = run(runtime.execute(_call('{"city": "北京", "debug": true}'), ctx, snapshot))
    assert result.error is not None
    assert result.error.code is ToolErrorCode.INVALID_ARGUMENTS
    assert any("extra" in str(item["type"]) for item in result.error.details["errors"])


def test_enum_violation(runtime: ToolRuntime, ctx: ToolContext, snapshot: ToolSnapshot) -> None:
    """unit 只允许 c/f，传 k 时应报 enum 约束错误。"""
    result = run(runtime.execute(_call('{"city": "北京", "unit": "k"}'), ctx, snapshot))
    assert result.error is not None
    assert any(item["path"] == "unit" for item in result.error.details["errors"])


def test_schema_sent_to_model_matches_validator(registry: ToolRegistry, profile) -> None:
    """下发给模型的 schema 与真正的校验模型同源（required/enum/extra 均一致）。"""
    # 客服能力面钉的是 1.0.0：schema 必须来自 1.0.0 自己的 ArgsModel
    version = profile.pinned_version(WEATHER)
    parameters = registry.require(WEATHER, version).schema.parameters
    assert parameters["required"] == ["city"]
    assert parameters["properties"]["unit"]["enum"] == ["c", "f"]
    assert parameters["additionalProperties"] is False
    # title 对模型无意义，已在生成 schema 时去掉
    assert "title" not in parameters


def test_same_tool_name_has_independent_schema_per_version(registry: ToolRegistry) -> None:
    """同名不同版本各持一套 schema：1.1.0 多出 include_forecast，互不污染。"""
    v1 = registry.require(WEATHER, "1.0.0").schema.parameters
    v2 = registry.require(WEATHER, "1.1.0").schema.parameters
    assert "include_forecast" not in v1["properties"]
    assert "include_forecast" in v2["properties"]
    # 1.0.0 的请求体里传 include_forecast 会被 extra=forbid 拒绝（见上一条用例族）
    assert v1 != v2
