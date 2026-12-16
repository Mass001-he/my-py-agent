"""能力面、租户策略与启停状态持久化的测试。

这一层关心“配置解析是否正确失败”与“运维操作能否活过重启”，
都属于启动期/装配期行为，与具体工具实现无关。
"""

from __future__ import annotations

import pytest

from tools import DEFAULT_PROFILES, DEFAULT_TENANTS, build_default_registry, validate_assembly
from tools.weather import WeatherHandler
from tool_runtime.capability import (
    CapabilityProfile,
    TenantPolicy,
    resolve_profile,
    resolve_profile_for_role,
    resolve_tenant,
)
from tool_runtime.context import ToolContext
from tool_runtime.models import RiskLevel
from tool_runtime.registry import build_definition
from tool_runtime.tool_state import ToolStateStore

WEATHER = "weather_get_weather"


# ------------------------------------------------------------------ 解析
def test_tenant_policy_maps_role_to_profile() -> None:
    """租户 + 角色 -> 能力面；运维钉的是 weather 1.1.0。"""
    tenant = resolve_tenant("demo-tenant", DEFAULT_TENANTS)
    profile = resolve_profile_for_role(tenant, "ops", DEFAULT_PROFILES)
    assert profile.name == "ops"
    assert profile.pinned_version(WEATHER) == "1.1.0"


def test_unknown_profile_raises() -> None:
    """能力面写错必须在启动期直接失败，而不是运行期“莫名少个工具”。"""
    with pytest.raises(ValueError, match="能力面未定义"):
        resolve_profile("ghost", DEFAULT_PROFILES)


def test_unknown_role_raises() -> None:
    """租户没给该角色配置能力面时直接失败。"""
    tenant = resolve_tenant("demo-tenant", DEFAULT_TENANTS)
    with pytest.raises(ValueError, match="未给角色"):
        resolve_profile_for_role(tenant, "auditor", DEFAULT_PROFILES)


def test_unknown_tenant_raises() -> None:
    """未知租户同样直接失败，不允许“默认落到某个租户”。"""
    with pytest.raises(ValueError, match="租户未配置"):
        resolve_tenant("ghost", DEFAULT_TENANTS)


# ------------------------------------------------------------------ 装配校验
def test_validate_assembly_rejects_missing_version(tmp_path) -> None:
    """能力面引用了未注册的版本：启动期就要报错。"""
    registry = build_default_registry(tmp_path)
    broken = {"broken": CapabilityProfile(name="broken", tools={"db_query": "9.9.9"})}
    with pytest.raises(ValueError, match="未注册的版本"):
        validate_assembly(registry, profiles=broken, tenants={})


def test_validate_assembly_rejects_unknown_profile_in_tenant(tmp_path) -> None:
    """租户的角色指向不存在的能力面：启动期就要报错。"""
    registry = build_default_registry(tmp_path)
    tenants = {"t": TenantPolicy(tenant_id="t", role_profiles={"ops": "ghost"})}
    with pytest.raises(ValueError, match="不存在的能力面"):
        validate_assembly(registry, profiles=DEFAULT_PROFILES, tenants=tenants)


def test_validate_assembly_passes_for_default_assembly(tmp_path) -> None:
    """默认装配必须自洽（否则所有 CLI 启动都会失败）。"""
    registry = build_default_registry(tmp_path)
    validate_assembly(registry)  # 不抛异常即通过


# ------------------------------------------------------------------ 状态持久化
def test_family_disable_survives_registry_restart(tmp_path) -> None:
    """族级停用（所有版本）写入状态文件，新进程读取后仍然生效。"""
    state_file = tmp_path / "tool_state.json"
    first = build_default_registry(tmp_path, state_store=ToolStateStore(state_file))
    first.disable(WEATHER, reason="全族下线")
    assert not first.family_enabled(WEATHER)

    # 模拟重启：同一状态文件 + 全新注册表
    second = build_default_registry(tmp_path, state_store=ToolStateStore(state_file))
    assert not second.is_enabled(WEATHER, "1.0.0")
    assert not second.is_enabled(WEATHER, "1.1.0")
    assert second.disabled_reason(WEATHER) == "全族下线"


def test_version_disable_survives_restart_without_affecting_family(tmp_path) -> None:
    """版本级停用只落地到该版本，族级状态保持启用。"""
    state_file = tmp_path / "tool_state.json"
    first = build_default_registry(tmp_path, state_store=ToolStateStore(state_file))
    first.disable("db_query", "1.0.0", reason="只摘这一版")

    second = build_default_registry(tmp_path, state_store=ToolStateStore(state_file))
    assert not second.is_enabled("db_query", "1.0.0")
    assert second.family_enabled("db_query")


def test_retired_status_survives_restart(tmp_path) -> None:
    """退役是发布状态的一部分，同样要持久化，否则重启后旧版本又活过来。"""
    state_file = tmp_path / "tool_state.json"
    first = build_default_registry(tmp_path, state_store=ToolStateStore(state_file))
    first.retire(WEATHER, "1.0.0", reason="升级完成")

    second = build_default_registry(tmp_path, state_store=ToolStateStore(state_file))
    assert second.release_status(WEATHER, "1.0.0").value == "retired"


# ------------------------------------------------------------------ 注册表边界
def test_duplicate_version_registration_is_rejected(tmp_path) -> None:
    """同一 (name, version) 重复注册直接报错；同名不同版本则允许。"""
    registry = build_default_registry(tmp_path)
    duplicate = build_definition(
        handler=WeatherHandler(),
        description="重复版本",
        risk_level=RiskLevel.LOW,
        version="1.0.0",
    )
    with pytest.raises(ValueError, match="重复注册"):
        registry.register(duplicate)
    # 两个版本共存
    assert registry.versions(WEATHER) == ["1.0.0", "1.1.0"]


def test_missing_pinned_version_is_skipped_not_crash(tmp_path) -> None:
    """能力面钉了不存在的版本时，只让该工具本轮不可见，不能炸掉整轮。"""
    registry = build_default_registry(tmp_path)
    ctx = ToolContext(permissions=frozenset({"*"}))
    broken = CapabilityProfile(name="broken", tools={"db_query": "9.9.9", WEATHER: "1.0.0"})
    snapshot = registry.build_snapshot(profile=broken, ctx=ctx)
    assert snapshot.names() == [WEATHER]


def test_family_disable_hides_all_versions_from_snapshot(tmp_path) -> None:
    """族级停用压过能力面钉版：运维关掉整个工具后，任何版本都不再出现。"""
    registry = build_default_registry(tmp_path)
    ctx = ToolContext(permissions=frozenset({"*"}))
    registry.disable(WEATHER, reason="全族下线")

    snapshot = registry.build_snapshot(profile=DEFAULT_PROFILES["ops"], ctx=ctx)
    assert WEATHER not in snapshot.names()
    # 其它工具不受牵连
    assert {"db_query", "ops_service_status"} <= set(snapshot.names())
