"""示例工具装配层：注册多版本工具、声明能力面与租户策略。

这一层是唯一允许同时知道“有哪些工具实现”和“哪些角色能看到哪些版本”的地方：
    运行内核（tool_runtime）只认 CapabilityProfile 这一份数据，不知道它从哪来；
    装配层负责把两边的引用关系在启动期校验干净，让配置错误炸在启动而不是线上。
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Mapping

from tool_runtime.capability import CapabilityProfile, TenantPolicy
from tool_runtime.models import RiskLevel, ToolReleaseStatus
from tool_runtime.registry import ToolRegistry, build_definition
from tool_runtime.tool_state import ToolStateStore

from .database import DatabaseQueryHandler
from .ops import ServiceStatusHandler
from .weather import WeatherHandler, WeatherHandlerV2

# 权限点命名统一为 PERMISSION_<资源>_<动作>，避免 WEATHER_PERMISSION / DB_PERMISSION 这种混搭
PERMISSION_WEATHER_READ = "tool.weather.read"
PERMISSION_DB_READ = "tool.db.read"
PERMISSION_OPS_READ = "tool.ops.read"
ALL_PERMISSIONS = (PERMISSION_WEATHER_READ, PERMISSION_DB_READ, PERMISSION_OPS_READ)

# 每个工具族的版本常量：能力面里钉版时引用它们，避免魔法字符串散落各处
WEATHER_V1 = "1.0.0"
WEATHER_V2 = "1.1.0"
DB_V1 = "1.0.0"
OPS_V1 = "1.0.0"

# 能力面（白名单）：不在表里的工具对该角色根本不可见。
# 两张表的差异就是本项目的核心演示点：客服看不到 ops_service_status，运维能看到。
DEFAULT_PROFILES: Mapping[str, CapabilityProfile] = {
    "customer_service": CapabilityProfile(
        name="customer_service",
        tools={
            "weather_get_weather": WEATHER_V1,
            "db_query": DB_V1,
        },
    ),
    "ops": CapabilityProfile(
        name="ops",
        tools={
            # 运维侧钉的是 1.1.0：同名多版本共存 + 按角色灰度，一次演示到位
            "weather_get_weather": WEATHER_V2,
            "db_query": DB_V1,
            "ops_service_status": OPS_V1,
        },
    ),
}

# 租户策略：角色 -> 能力面。两个租户共用同一套 profile，
# 但数据库文件物理隔离（data/tenants/<tenant_id>/demo.db）。
DEFAULT_TENANTS: Mapping[str, TenantPolicy] = {
    "demo-tenant": TenantPolicy(
        tenant_id="demo-tenant",
        role_profiles={"customer_service": "customer_service", "ops": "ops"},
    ),
    "acme": TenantPolicy(
        tenant_id="acme",
        role_profiles={"customer_service": "customer_service", "ops": "ops"},
    ),
}

DEFAULT_TENANT_ID = "demo-tenant"
DEFAULT_ROLE = "ops"


def build_default_registry(
    data_root: str | Path,
    logger: logging.Logger | None = None,
    state_store: ToolStateStore | None = None,
) -> ToolRegistry:
    """注册全部工具版本（含同名多版本），返回统一目录。

    参数:
        data_root: 租户数据根目录，数据库 Handler 会按 ctx.tenant_id 在其下解析具体库。
        logger: 可选结构化 logger，透传给 Registry 用于记录注册事件。
        state_store: 启停/发布状态的持久化存储；传入后重启不会丢失运维操作。

    返回:
        已装好 4 个工具版本的 ToolRegistry。

    说明:
        风险等级、权限、超时与版本都在此声明；模型只能看到 schema，
        无法修改这些约束，也无法选择版本。
    """
    registry = ToolRegistry(logger=logger, state_store=state_store)

    # 天气 1.0.0：低风险、只读、超时 3s
    registry.register(
        build_definition(
            handler=WeatherHandler(),
            description="查询指定城市的当前天气（离线 mock 数据源，支持中文名与常见英文名）。",
            risk_level=RiskLevel.LOW,
            required_permissions=(PERMISSION_WEATHER_READ,),
            timeout_s=3.0,
            version=WEATHER_V1,
            tags=("demo", "read", "offline", "customer"),
        )
    )

    # 天气 1.1.0：同名新版本，多一个可选预报字段；与 1.0.0 同时存在于注册表
    registry.register(
        build_definition(
            handler=WeatherHandlerV2(),
            description="查询指定城市的当前天气，可选附带未来两天简要预报（1.1.0）。",
            risk_level=RiskLevel.LOW,
            required_permissions=(PERMISSION_WEATHER_READ,),
            timeout_s=3.0,
            version=WEATHER_V2,
            tags=("demo", "read", "offline", "ops"),
        )
    )

    # 数据库：MEDIUM 风险，按租户隔离库文件
    registry.register(
        build_definition(
            handler=DatabaseQueryHandler(data_root=data_root),
            description=(
                "对当前租户的 SQLite 演示库执行单条只读 SELECT 查询。"
                "可用表：users(id,name,city,role,created_at)、orders(id,user_id,amount,status,created_at)。"
                "必须使用 ? 占位符传参，禁止多语句与写操作。"
            ),
            risk_level=RiskLevel.MEDIUM,
            required_permissions=(PERMISSION_DB_READ,),
            timeout_s=5.0,
            version=DB_V1,
            tags=("demo", "read", "sql"),
        )
    )

    # 运维工具：只有 ops 能力面包含它，客服角色连名字都看不到
    registry.register(
        build_definition(
            handler=ServiceStatusHandler(),
            description="查询指定服务在统计窗口内的健康状态、错误率与 P95 延迟（运维示例）。",
            risk_level=RiskLevel.MEDIUM,
            required_permissions=(PERMISSION_OPS_READ,),
            timeout_s=3.0,
            version=OPS_V1,
            tags=("demo", "ops", "read"),
        )
    )

    return registry


def validate_assembly(
    registry: ToolRegistry,
    profiles: Mapping[str, CapabilityProfile] = DEFAULT_PROFILES,
    tenants: Mapping[str, TenantPolicy] = DEFAULT_TENANTS,
) -> None:
    """启动期校验“能力面 / 租户 / 注册表”三方引用是否自洽。

    参数:
        registry: 已注册全部工具版本的目录。
        profiles: 能力面目录。
        tenants: 租户目录。

    异常:
        ValueError: 任一引用不存在时汇总抛出，错误信息逐条指出哪个配置错了。

    为什么必须在启动期校验：
        profile 指向一个不存在的版本时，运行期表现是“该角色莫名少一个工具”，
        调用方只会觉得“AI 变傻了”，根本定位不到是配置写错；启动期直接失败最快。
    """
    problems: list[str] = []

    for profile in profiles.values():
        if not profile.tools:
            problems.append(f"能力面 {profile.name} 没有任何工具（该角色将看不到任何能力）")
        for tool_name, version in profile.tools.items():
            if not registry.has_version(tool_name, version):
                problems.append(f"能力面 {profile.name} 引用了未注册的版本：{tool_name}@{version}")
                continue
            if registry.release_status(tool_name, version) is ToolReleaseStatus.RETIRED:
                problems.append(f"能力面 {profile.name} 引用了已退役版本：{tool_name}@{version}")

    for tenant in tenants.values():
        for role, profile_name in tenant.role_profiles.items():
            if profile_name not in profiles:
                problems.append(f"租户 {tenant.tenant_id} 的角色 {role} 指向不存在的能力面：{profile_name}")

    if problems:
        raise ValueError("装配校验失败：\n  - " + "\n  - ".join(problems))


__all__ = [
    "ALL_PERMISSIONS",
    "DEFAULT_PROFILES",
    "DEFAULT_ROLE",
    "DEFAULT_TENANTS",
    "DEFAULT_TENANT_ID",
    "PERMISSION_DB_READ",
    "PERMISSION_OPS_READ",
    "PERMISSION_WEATHER_READ",
    "build_default_registry",
    "validate_assembly",
]
