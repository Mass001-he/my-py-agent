"""权限、可见性与风险等级测试。

两个维度的边界必须分清：
    可见性（能不能看）—— 由 CapabilityProfile 在 build_snapshot 期裁剪，模型根本收不到；
    授权（能不能调）  —— 由 ToolPolicy 在执行期判定，作为“快照后被撤权”的兜底。
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict

from tools import build_default_registry
from tool_runtime.context import ToolContext
from tool_runtime.errors import ToolErrorCode
from tool_runtime.models import RiskLevel, ToolCall
from tool_runtime.policy import PolicyConfig, ToolPolicy
from tool_runtime.registry import ToolRegistry, build_definition
from tool_runtime.runtime import ToolRuntime

from .conftest import profile_of, run

HIGH_RISK = "demo_high_risk"


class HighRiskArgs(BaseModel):
    """高风险工具的参数模型（只有一个可选 value 字段，用于区分是否真的执行了）。"""

    model_config = ConfigDict(extra="forbid")

    value: int = 1


class HighRiskHandler:
    """测试专用高风险工具：只返回参数原值，用于验证审批链路。"""

    name = HIGH_RISK
    ArgsModel = HighRiskArgs

    async def handle(self, args: HighRiskArgs, ctx: ToolContext) -> dict:
        """直接返回参数与执行标记（无副作用）。"""
        return {"value": args.value, "executed": True}


def _register_high_risk(registry: ToolRegistry) -> None:
    """向注册表追加高风险工具（需要 demo.high 权限，超时 1s，版本 "1"）。

    参数:
        registry: 目标注册表。
    """
    registry.register(
        build_definition(
            handler=HighRiskHandler(),
            description="高风险演示工具（仅用于测试审批路径）。",
            risk_level=RiskLevel.HIGH,
            required_permissions=("demo.high",),
            timeout_s=1.0,
        )
    )


def _call(arguments: str = "{}", name: str = HIGH_RISK, call_id: str = "call_high") -> ToolCall:
    """构造一个指向高风险工具的调用（默认空参数）。"""
    return ToolCall(tool_call_id=call_id, name=name, arguments_json=arguments)


# ------------------------------------------------------------------ 可见性
def test_snapshot_hides_tool_without_permission(registry: ToolRegistry) -> None:
    """没有 tool.db.read 时 db_query 不进快照：模型看不到，也就不会反复试探。"""
    ctx = ToolContext(permissions=frozenset({"tool.weather.read"}))
    snapshot = registry.build_snapshot(profile=profile_of(("db_query", "1.0.0"), ("weather_get_weather", "1.0.0")), ctx=ctx)
    assert snapshot.names() == ["weather_get_weather"]


# ------------------------------------------------------------------ 授权（执行期兜底）
def test_permission_denied_when_revoked_after_snapshot(runtime: ToolRuntime, ctx: ToolContext, snapshot) -> None:
    """快照期内有权限、执行前被撤权：执行期兜底返回 PERMISSION_DENIED。"""
    revoked = ctx.derive(permissions=frozenset({"tool.weather.read"}))  # 撤掉 tool.db.read
    result = run(runtime.execute(_call('{"sql": "SELECT 1"}', name="db_query"), revoked, snapshot))
    assert result.error is not None
    assert result.error.code is ToolErrorCode.PERMISSION_DENIED
    # 缺失权限全集只进内部详情，不回喂模型
    assert result.error.internal_details["missing_permissions"] == ["tool.db.read"]
    assert set(result.error.details) == {"tool"}


def test_wildcard_permission_grants_all(registry: ToolRegistry, runtime: ToolRuntime) -> None:
    """``*`` 通配符授予全部权限，即使没有任何具名权限。"""
    ctx = ToolContext(permissions=frozenset({"*"}))
    snapshot = registry.build_snapshot(profile=profile_of(("db_query", "1.0.0")), ctx=ctx)
    result = run(runtime.execute(_call('{"sql": "SELECT 1"}', name="db_query"), ctx, snapshot))
    assert result.ok, result.error


def test_namespace_wildcard_permission(data_root, strict_policy: ToolPolicy) -> None:
    """``tool.*`` 只覆盖 tool. 前缀下的权限，与具名权限等价。"""
    registry = build_default_registry(data_root)
    runtime = ToolRuntime(registry=registry, policy=strict_policy)
    ctx = ToolContext(permissions=frozenset({"tool.*"}))
    snapshot = registry.build_snapshot(profile=profile_of(("db_query", "1.0.0")), ctx=ctx)
    result = run(runtime.execute(_call('{"sql": "SELECT 1"}', name="db_query"), ctx, snapshot))
    assert result.ok, result.error


# ------------------------------------------------------------------ 风险审批
def test_high_risk_requires_approval(registry: ToolRegistry) -> None:
    """HIGH 风险默认拦截；在 ctx 中按工具名审批后放行。"""
    _register_high_risk(registry)
    runtime = ToolRuntime(registry=registry, policy=ToolPolicy(PolicyConfig(allow_high_risk=False)))
    ctx = ToolContext(permissions=frozenset({"demo.high"}))
    snapshot = registry.build_snapshot(profile=profile_of((HIGH_RISK, "1")), ctx=ctx)

    # 第一次：未审批，应返回 RISK_NOT_APPROVED
    blocked = run(runtime.execute(_call(), ctx, snapshot))
    assert blocked.error is not None
    assert blocked.error.code is ToolErrorCode.RISK_NOT_APPROVED
    assert blocked.error.details["risk_level"] == "HIGH"

    # 第二次：derive 出带 approvals 的新上下文，应放行
    approved = run(runtime.execute(_call(), ctx.derive(approvals=frozenset({HIGH_RISK})), snapshot))
    assert approved.ok, approved.error
    assert approved.content["executed"] is True


def test_allow_high_risk_flag(registry: ToolRegistry) -> None:
    """策略层 allow_high_risk=True 时无需逐次审批。"""
    _register_high_risk(registry)
    runtime = ToolRuntime(registry=registry, policy=ToolPolicy(PolicyConfig(allow_high_risk=True)))
    ctx = ToolContext(permissions=frozenset({"demo.high"}))
    snapshot = registry.build_snapshot(profile=profile_of((HIGH_RISK, "1")), ctx=ctx)
    result = run(runtime.execute(_call(), ctx, snapshot))
    assert result.ok, result.error


def test_medium_risk_runs_without_approval(runtime: ToolRuntime, ctx: ToolContext, snapshot) -> None:
    """MEDIUM 风险直接执行，无需审批，但结果仍标记风险等级。"""
    result = run(runtime.execute(_call('{"sql": "SELECT 1 AS ok"}', name="db_query"), ctx, snapshot))
    assert result.ok, result.error
    assert result.risk_level is RiskLevel.MEDIUM


# ------------------------------------------------------------------ 策略级硬禁用
def test_denied_tool_names_in_policy_config(registry: ToolRegistry, ctx: ToolContext, snapshot) -> None:
    """策略层硬禁用优先于权限检查，即使权限齐全也拒绝；原因只进内部详情。"""
    policy = ToolPolicy(PolicyConfig(denied_tool_names=frozenset({"weather_get_weather"})))
    runtime = ToolRuntime(registry=registry, policy=policy)
    result = run(runtime.execute(_call('{"city": "北京"}', name="weather_get_weather"), ctx, snapshot))
    assert result.error is not None
    assert result.error.code is ToolErrorCode.PERMISSION_DENIED
    assert set(result.error.details) == {"tool"}
    assert result.error.internal_details["reason"] == "tool_denied_by_policy"
