"""能力面（Capability Profile）与租户策略。

三个概念在这里是正交的，缺一不可，且不能用其中一个冒充另一个：

    tenant   租户       —— 数据与配置的隔离域（谁的数据）
    role     角色       —— 岗位（客服 / 运维 / …）
    profile  能力面     —— “这个岗位能看到哪些工具，每个工具钉哪个版本”

关键约束（对应设计中的不变量 I1 / I7）：
    1. profile 是白名单：不在表里的工具对该角色根本不可见，默认拒绝；
    2. 版本必须显式钉住：profile 里不允许出现“留空即最新版”，否则灰度不可控；
    3. 本模块只做纯数据与解析，不做 IO —— 这样它可以同时被装配层与 Registry 引用，
       不会把配置来源（.env / 文件）反向依赖进运行时内核。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Mapping

# 版本号只做“可排序、可对比、可入日志”的轻量约束：
# 不解析语义化版本的优先级（本项目不靠版本号大小决定用哪个版本，只靠显式钉版）。
VERSION_PATTERN_DOC = "字母数字开头，允许 . _ - ，长度 1-32"


@dataclass(frozen=True)
class CapabilityProfile:
    """一个角色可见的工具集合，以及每个工具钉死的版本。"""

    name: str
    # 工具名 -> 版本号；这是唯一决定“用哪个版本”的地方，执行期绝不重新决策
    tools: Mapping[str, str] = field(default_factory=dict)

    def pinned_version(self, tool_name: str) -> str | None:
        """取某工具在本能力面里钉住的版本。

        参数:
            tool_name: 工具名，如 ``db_query``。

        返回:
            版本字符串；该工具不在本能力面时返回 None（表示“对此角色不可见”）。
        """
        return self.tools.get(tool_name)

    def tool_names(self) -> list[str]:
        """返回本能力面内的工具名（已排序，便于日志与断言比较）。"""
        return sorted(self.tools)


@dataclass(frozen=True)
class TenantPolicy:
    """一个租户的配置：角色到能力面的映射。

    设计上不再给 profile 附加 max_risk / 默认权限：
    风险审批与权限的唯一真相源分别是 ToolPolicy 与 ToolContext，
    这里再放一份必然出现“两套门槛打架、谁也说不清生效的是哪个”。
    """

    tenant_id: str
    role_profiles: Mapping[str, str] = field(default_factory=dict)

    def profile_for(self, role: str) -> str | None:
        """取某角色对应的能力面名称。

        参数:
            role: 角色名，如 ``customer_service``。

        返回:
            能力面名称；未配置时返回 None（调用方应视为“该角色无任何能力面”）。
        """
        return self.role_profiles.get(role)


def resolve_profile(
    profile_name: str,
    profiles: Mapping[str, CapabilityProfile],
) -> CapabilityProfile:
    """按名解析能力面，未配置直接失败（配置错误必须炸在启动期，不能静默降级）。

    参数:
        profile_name: 能力面名称。
        profiles: 名称到能力面的目录。

    返回:
        对应的 CapabilityProfile。

    异常:
        ValueError: 能力面未定义；错误信息会列出已配置的名称，便于修配置。
    """
    profile = profiles.get(profile_name)
    if profile is None:
        available = ", ".join(sorted(profiles)) or "(空)"
        raise ValueError(f"能力面未定义：{profile_name!r}；已配置：{available}")
    return profile


def resolve_profile_for_role(
    tenant: TenantPolicy,
    role: str,
    profiles: Mapping[str, CapabilityProfile],
) -> CapabilityProfile:
    """按“租户 + 角色”解析出最终能力面。

    参数:
        tenant: 该租户的策略（角色到能力面的映射）。
        role: 当前调用者角色。
        profiles: 全局能力面目录。

    返回:
        解析后的 CapabilityProfile。

    异常:
        ValueError: 角色未在租户内配置，或其指向的能力面不存在。
    """
    profile_name = tenant.profile_for(role)
    if profile_name is None:
        configured = ", ".join(sorted(tenant.role_profiles)) or "(空)"
        raise ValueError(f"租户 {tenant.tenant_id!r} 未给角色 {role!r} 配置能力面；已配置角色：{configured}")
    return resolve_profile(profile_name, profiles)


def resolve_tenant(tenant_id: str, tenants: Mapping[str, TenantPolicy]) -> TenantPolicy:
    """按 id 解析租户策略，未配置直接失败。

    参数:
        tenant_id: 租户标识（只能来自宿主，绝不能来自模型参数）。
        tenants: 租户目录。

    返回:
        对应的 TenantPolicy。

    异常:
        ValueError: 租户未配置。
    """
    tenant = tenants.get(tenant_id)
    if tenant is None:
        available = ", ".join(sorted(tenants)) or "(空)"
        raise ValueError(f"租户未配置：{tenant_id!r}；已配置：{available}")
    return tenant
