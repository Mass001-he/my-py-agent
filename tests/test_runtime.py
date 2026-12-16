"""Runtime 测试：快照绑定、多版本、错误语义拆分、超时、截断、漂移。

这一组用例刻意围绕“模型看到什么”与“实际执行什么”展开：
    - 不在快照里的工具，对外只有 TOOL_NOT_AVAILABLE 一个码（防能力面探测）；
    - 快照钉住的版本决定实现，执行期不重新选择；
    - 停用/退役/删版本各自有专门错误码，不混用。
"""

from __future__ import annotations

import asyncio
import json

from pydantic import BaseModel, ConfigDict

from tool_runtime.context import ToolContext
from tool_runtime.errors import ToolErrorCode
from tool_runtime.models import RiskLevel, ToolCall, ToolResultMessage
from tool_runtime.registry import ToolRegistry, build_definition
from tool_runtime.runtime import ToolRuntime

from .conftest import profile_of, run

WEATHER = "weather_get_weather"


class SlowArgs(BaseModel):
    """慢工具参数：睡眠秒数（默认 1s，测试里会传 2s 配合 0.05s 超时）。"""

    model_config = ConfigDict(extra="forbid")

    seconds: float = 1.0


class SlowHandler:
    """故意变慢的工具，用于验证 Runtime 超时生效。"""

    name = "demo_slow"
    ArgsModel = SlowArgs

    async def handle(self, args: SlowArgs, ctx: ToolContext) -> dict:
        """按参数睡眠指定秒数，模拟耗时操作。"""
        await asyncio.sleep(args.seconds)
        return {"slept": args.seconds}


class BoomArgs(BaseModel):
    """报错工具参数：仅占位，保证 handler 能拿到合法参数。"""

    model_config = ConfigDict(extra="forbid")

    reason: str = "boom"


class BoomHandler:
    """总是抛异常的工具，用于验证异常降级与堆栈不外泄。"""

    name = "demo_boom"
    ArgsModel = BoomArgs

    async def handle(self, args: BoomArgs, ctx: ToolContext) -> dict:
        """无条件抛 RuntimeError（错误信息里故意带敏感词，验证不落日志/不回喂）。"""
        raise RuntimeError("数据库密码 hunter2 泄漏测试")


class BigArgs(BaseModel):
    """大结果工具参数：返回字符串的长度。"""

    model_config = ConfigDict(extra="forbid")

    size: int = 500


class BigHandler:
    """返回超大字符串的工具，用于验证结果截断。"""

    name = "demo_big"
    ArgsModel = BigArgs

    async def handle(self, args: BigArgs, ctx: ToolContext) -> dict:
        """返回指定长度的填充字符串。"""
        return {"payload": "x" * args.size}


def _register(registry: ToolRegistry, handler, timeout_s: float = 2.0) -> None:
    """把测试用 Handler 包装成 LOW 风险定义并注册（版本固定为 "1"）。

    参数:
        registry: 目标注册表。
        handler: 实现了 name / ArgsModel / handle 的对象。
        timeout_s: 自定义超时，便于测试超时路径。
    """
    registry.register(
        build_definition(
            handler=handler,
            description="测试用工具。",
            risk_level=RiskLevel.LOW,
            timeout_s=timeout_s,
        )
    )


def _call(name: str, arguments: str = "{}", call_id: str = "call_test", snapshot_id: str = "") -> ToolCall:
    """构造一个 ToolCall（默认空参数），统一走 arguments_json 字段。"""
    return ToolCall(tool_call_id=call_id, name=name, arguments_json=arguments, snapshot_id=snapshot_id)


# ------------------------------------------------------------------ 快照绑定
def test_tool_not_in_snapshot_is_unavailable(runtime: ToolRuntime, ctx: ToolContext, snapshot) -> None:
    """工具不在本轮快照中：统一返回 TOOL_NOT_AVAILABLE，并给出快照内可用工具。"""
    result = run(runtime.execute(_call("nope_missing"), ctx, snapshot))
    assert result.error is not None
    assert result.error.code is ToolErrorCode.TOOL_NOT_AVAILABLE
    # available_tools 等于快照内容，模型本来就能看到，不构成信息泄漏
    assert result.error.details["available_tools"] == snapshot.names()


def test_registered_but_hidden_tool_is_indistinguishable(registry: ToolRegistry, runtime: ToolRuntime, ctx: ToolContext) -> None:
    """已注册但不在能力面里的工具，与“根本不存在”返回同一个错误码（防探测）。"""
    # ops_service_status 已注册，但客服能力面里没有它
    snapshot = registry.build_snapshot(profile=profile_of(("db_query", "1.0.0")), ctx=ctx)
    hidden = run(runtime.execute(_call("ops_service_status", '{"service": "payment-api"}'), ctx, snapshot))
    missing = run(runtime.execute(_call("no_such_tool"), ctx, snapshot))
    assert hidden.error is not None and missing.error is not None
    assert hidden.error.code is ToolErrorCode.TOOL_NOT_AVAILABLE
    assert hidden.error.code == missing.error.code


def test_version_unavailable_when_pinned_version_removed(registry: ToolRegistry, runtime: ToolRuntime, ctx: ToolContext) -> None:
    """快照钉住的版本被移除后：TOOL_VERSION_UNAVAILABLE，版本详情只进日志。"""
    snapshot = registry.build_snapshot(profile=profile_of((WEATHER, "1.0.0")), ctx=ctx)
    registry.unregister(WEATHER, "1.0.0")
    result = run(runtime.execute(_call(WEATHER, '{"city": "北京"}'), ctx, snapshot))
    assert result.error is not None
    assert result.error.code is ToolErrorCode.TOOL_VERSION_UNAVAILABLE
    assert result.error.internal_details["version"] == "1.0.0"
    assert "version" not in result.error.details


# ------------------------------------------------------------------ 启停 / 退役
def test_family_disable_after_snapshot_is_disabled(registry: ToolRegistry, runtime: ToolRuntime, ctx: ToolContext, snapshot) -> None:
    """族级停用（所有版本）后，旧快照发起的调用返回 TOOL_DISABLED 并带原因。"""
    registry.disable(WEATHER, reason="维护中")
    result = run(runtime.execute(_call(WEATHER, '{"city": "北京"}'), ctx, snapshot))
    assert result.error is not None
    assert result.error.code is ToolErrorCode.TOOL_DISABLED
    assert result.error.details["disabled_reason"] == "维护中"


def test_version_disable_only_affects_that_version(registry: ToolRegistry, ctx: ToolContext) -> None:
    """版本级停用只影响该版本；同族的另一个版本仍可正常执行。"""
    runtime = ToolRuntime(registry=registry)
    v1 = registry.build_snapshot(profile=profile_of((WEATHER, "1.0.0")), ctx=ctx)
    registry.disable(WEATHER, "1.0.0", reason="灰度回滚")

    blocked = run(runtime.execute(_call(WEATHER, '{"city": "北京"}'), ctx, v1))
    assert blocked.error is not None
    assert blocked.error.code is ToolErrorCode.TOOL_DISABLED

    # 另一版本不受影响：新快照仍能选中并执行 1.1.0
    v2 = registry.build_snapshot(profile=profile_of((WEATHER, "1.1.0")), ctx=ctx)
    allowed = run(runtime.execute(_call(WEATHER, '{"city": "北京"}'), ctx, v2))
    assert allowed.ok, allowed.error
    assert allowed.content["tool_version"] == "1.1.0"


def test_retired_version_after_snapshot_is_retired(registry: ToolRegistry, runtime: ToolRuntime, ctx: ToolContext) -> None:
    """退役只阻止新快照选中，旧快照调用仍返回 TOOL_RETIRED（有专门错误码）。"""
    snapshot = registry.build_snapshot(profile=profile_of((WEATHER, "1.0.0")), ctx=ctx)
    registry.retire(WEATHER, "1.0.0", reason="新版本已全量")

    stale = run(runtime.execute(_call(WEATHER, '{"city": "北京"}'), ctx, snapshot))
    assert stale.error is not None
    assert stale.error.code is ToolErrorCode.TOOL_RETIRED

    # 新快照不再包含已退役版本
    fresh = registry.build_snapshot(profile=profile_of((WEATHER, "1.0.0")), ctx=ctx)
    assert WEATHER not in fresh.names()


# ------------------------------------------------------------------ 执行保障
def test_timeout_is_enforced_and_marked_retryable(registry: ToolRegistry, ctx: ToolContext) -> None:
    """0.05s 超时对 2s 工具生效：快速返回 TIMEOUT 且标记可重试。"""
    _register(registry, SlowHandler(), timeout_s=0.05)
    runtime = ToolRuntime(registry=registry)
    snapshot = registry.build_snapshot(profile=profile_of(("demo_slow", "1")), ctx=ctx)

    import time

    started = time.perf_counter()
    result = run(runtime.execute(_call("demo_slow", '{"seconds": 2}'), ctx, snapshot))
    elapsed = time.perf_counter() - started

    assert result.error is not None
    assert result.error.code is ToolErrorCode.TIMEOUT
    assert result.error.retryable is True
    assert elapsed < 0.6, f"超时未生效，实际耗时 {elapsed:.2f}s"


def test_handler_exception_is_structured_without_traceback(registry: ToolRegistry, ctx: ToolContext) -> None:
    """handler 抛未捕获异常 -> HANDLER_ERROR，且返回内容里不出现堆栈与异常原文。"""
    _register(registry, BoomHandler())
    runtime = ToolRuntime(registry=registry)
    snapshot = registry.build_snapshot(profile=profile_of(("demo_boom", "1")), ctx=ctx)

    result = run(runtime.execute(_call("demo_boom"), ctx, snapshot))
    assert result.error is not None
    assert result.error.code is ToolErrorCode.HANDLER_ERROR
    assert result.error.details["exception_type"] == "RuntimeError"
    dumped = json.dumps(result.payload(), ensure_ascii=False)
    assert "Traceback" not in dumped
    assert "File \"" not in dumped
    # 异常原文（可能含凭据）只在 internal_details，不进回喂载荷
    assert "hunter2" not in dumped
    assert "hunter2" in result.error.internal_details["exception_message"]


def test_business_error_from_handler(runtime: ToolRuntime, ctx: ToolContext, snapshot) -> None:
    """handler 主动抛的业务错误要原样透传为 BUSINESS_ERROR。"""
    result = run(runtime.execute(_call(WEATHER, '{"city": "火星"}'), ctx, snapshot))
    assert result.error is not None
    assert result.error.code is ToolErrorCode.BUSINESS_ERROR
    assert "supported_cities" in result.error.details


def test_tool_call_id_is_preserved_end_to_end(runtime: ToolRuntime, ctx: ToolContext, snapshot) -> None:
    """tool_call_id 从调用到 role=tool 消息全程不变，保证能对回 assistant.tool_calls。"""
    call_id = "call_abc123"
    result = run(runtime.execute(_call(WEATHER, '{"city": "上海"}', call_id=call_id), ctx, snapshot))
    assert result.tool_call_id == call_id
    message = result.to_llm_message()
    assert message["role"] == "tool"
    assert message["tool_call_id"] == call_id
    assert json.loads(message["content"])["ok"] is True


def test_missing_tool_call_id_is_internal_error(runtime: ToolRuntime, ctx: ToolContext, snapshot) -> None:
    """tool_call_id 为空时直接判 INTERNAL_ERROR，不允许进入执行流水线。"""
    result = run(runtime.execute(_call(WEATHER, '{"city": "北京"}', call_id=""), ctx, snapshot))
    assert result.error is not None
    assert result.error.code is ToolErrorCode.INTERNAL_ERROR


def test_result_truncation(registry: ToolRegistry, ctx: ToolContext) -> None:
    """结果超过 max_result_chars 时被截断，并同时标记在结果对象与内容中。"""
    _register(registry, BigHandler())
    runtime = ToolRuntime(registry=registry, max_result_chars=80)
    snapshot = registry.build_snapshot(profile=profile_of(("demo_big", "1")), ctx=ctx)

    result = run(runtime.execute(_call("demo_big", '{"size": 500}'), ctx, snapshot))
    assert result.ok
    assert result.truncated is True
    assert result.content["truncated"] is True
    assert len(result.content_json()) < 400


def test_execute_many_preserves_order_and_isolates_failures(runtime: ToolRuntime, ctx: ToolContext, snapshot) -> None:
    """批量执行：保持调用顺序，单个失败不影响其余调用。"""
    calls = [
        _call(WEATHER, '{"city": "北京"}', call_id="a"),
        _call("nope_missing", call_id="b"),
        _call("db_query", '{"sql": "SELECT COUNT(*) FROM users"}', call_id="c"),
    ]
    results = run(runtime.execute_many(calls, ctx, snapshot))
    assert [r.tool_call_id for r in results] == ["a", "b", "c"]
    assert [r.ok for r in results] == [True, False, True]


# ------------------------------------------------------------------ 版本与漂移
def test_pinned_version_selects_implementation(registry: ToolRegistry, ctx: ToolContext) -> None:
    """同名多版本共存：能力面钉哪版，执行就走哪版实现，且快照 id 不同。"""
    runtime = ToolRuntime(registry=registry)
    snap_v1 = registry.build_snapshot(profile=profile_of((WEATHER, "1.0.0"), name="cs"), ctx=ctx)
    snap_v2 = registry.build_snapshot(profile=profile_of((WEATHER, "1.1.0"), name="ops"), ctx=ctx)

    assert snap_v1.get(WEATHER).version == "1.0.0"
    assert snap_v2.get(WEATHER).version == "1.1.0"
    assert snap_v1.snapshot_id != snap_v2.snapshot_id

    r1 = run(runtime.execute(_call(WEATHER, '{"city": "北京"}'), ctx, snap_v1))
    r2 = run(runtime.execute(_call(WEATHER, '{"city": "北京", "include_forecast": true}'), ctx, snap_v2))
    assert r1.ok and r2.ok, (r1.error, r2.error)
    # 1.0.0 不认识 include_forecast，1.1.0 才返回版本标记
    assert "tool_version" not in r1.content
    assert r2.content["tool_version"] == "1.1.0"
    assert len(r2.content["forecast"]) == 2


def test_snapshot_drift_detection(registry: ToolRegistry, ctx: ToolContext) -> None:
    """同一版本被热替换为不同参数契约后，用旧快照发起的调用应返回 SCHEMA_MISMATCH。"""

    class V2Args(BaseModel):
        """“热更新”参数模型：多出 extra_flag 字段，使签名与旧定义不同。"""

        model_config = ConfigDict(extra="forbid")
        city: str
        unit: str = "c"
        extra_flag: bool = False

    class V2Handler:
        """模拟“参数契约变更后”的同名同版本实现。"""

        name = WEATHER
        ArgsModel = V2Args

        async def handle(self, args: V2Args, ctx: ToolContext) -> dict:
            """返回版本标记，证明走的是新实现。"""
            return {"v": 2}

    # 先抓一份旧快照，再原地替换同版本定义，制造“模型看到的是旧契约”的局面
    stale_snapshot = registry.build_snapshot(profile=profile_of((WEATHER, "1.0.0")), ctx=ctx)
    registry.unregister(WEATHER, "1.0.0")
    registry.register(
        build_definition(
            handler=V2Handler(),
            description="参数契约变更后的版本。",
            risk_level=RiskLevel.LOW,
            timeout_s=1.0,
            version="1.0.0",
        )
    )
    runtime = ToolRuntime(registry=registry)

    call = _call(WEATHER, '{"city": "北京"}', call_id="c7", snapshot_id=stale_snapshot.snapshot_id)
    result = run(runtime.execute(call, ctx, stale_snapshot))
    assert result.error is not None
    assert result.error.code is ToolErrorCode.SCHEMA_MISMATCH


def test_result_message_only_payload_contract() -> None:
    """未设置 error 时，payload 也要给出兜底的 INTERNAL_ERROR，不返回空结构。"""
    message = ToolResultMessage(tool_call_id="x", name="t", ok=False)
    payload = json.loads(message.content_json())
    assert payload["ok"] is False
    assert payload["error"]["code"] == "INTERNAL_ERROR"
