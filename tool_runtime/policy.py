"""ToolPolicy：权限检查与风险等级审批。

判定顺序固定为 权限 -> 风险，二者都返回结构化 ToolError（None 表示放行）。
权限来源只能是 ToolContext（由宿主注入），模型无法通过参数影响判定。
"""

from __future__ import annotations

from dataclasses import dataclass

from .context import ToolContext
from .errors import ToolError, ToolErrorCode
from .models import RiskLevel, ToolDefinition


@dataclass(frozen=True)
class PolicyConfig:
    """策略的静态部分（来自配置，不由模型决定）。

    注意：这里只做“能不能调”，不做“能不能看”。
    “看不到某个工具”必须由 CapabilityProfile 在快照构建期完成；
    用本类的黑名单去冒充可见性，会让模型先看到全集再反复被拒。
    """

    allow_high_risk: bool = False
    # 策略级硬禁用名单（按工具族名），用于紧急下线；与运维启停状态互不影响
    denied_tool_names: frozenset[str] = frozenset()


class ToolPolicy:
    """权限与风险判定的执行者；Runtime 在参数校验通过后调用它。"""

    def __init__(self, config: PolicyConfig | None = None) -> None:
        """初始化策略。

        参数:
            config: 静态策略配置（是否全局放行高风险、哪些工具被禁用）；
                    传入 None 时使用全部关闭的默认配置。
        """
        self.config = config or PolicyConfig()

    # ---------- 权限 ----------
    def check_permission(self, definition: ToolDefinition, ctx: ToolContext) -> ToolError | None:
        """检查当前主体是否具备调用该工具的权限。

        参数:
            definition: 待调用的工具定义（提供 required_permissions）。
            ctx: 调用上下文（提供 permissions / user_id / tenant_id / role）。

        返回:
            None 表示放行；否则返回 PERMISSION_DENIED 的 ToolError。

        信息边界:
            模型无法自我授权，所以回喂的 details 只给工具名；
            缺失权限全集、已授予权限、主体与租户一律放 internal_details，只进日志。
            否则模型能靠错误详情反推出自己不该知道的能力面。
        """
        # 第一优先级：策略层的硬禁用（比权限更早生效，适合紧急下线）
        if definition.name in self.config.denied_tool_names:
            return ToolError(
                ToolErrorCode.PERMISSION_DENIED,
                f"工具 {definition.name} 当前不可调用",
                {"tool": definition.name},
                internal_details={
                    "reason": "tool_denied_by_policy",
                    "user_id": ctx.user_id,
                    "tenant_id": ctx.tenant_id,
                    "role": ctx.role,
                },
            )
        required = definition.required_permissions
        # 无权限要求的工具直接放行，避免每次都要跑一遍集合运算
        if not required:
            return None
        missing = sorted(perm for perm in required if not ctx.has_permission(perm))
        if not missing:
            return None
        return ToolError(
            ToolErrorCode.PERMISSION_DENIED,
            f"当前身份缺少调用 {definition.name} 所需的授权",
            {"tool": definition.name},
            internal_details={
                "missing_permissions": missing,
                "granted_permissions": sorted(ctx.permissions),
                "user_id": ctx.user_id,
                "tenant_id": ctx.tenant_id,
                "role": ctx.role,
            },
        )

    # ---------- 风险 ----------
    def check_risk(self, definition: ToolDefinition, ctx: ToolContext) -> ToolError | None:
        """检查工具风险等级是否已被审批。

        参数:
            definition: 待调用的工具定义（提供 risk_level）。
            ctx: 调用上下文（提供 approvals / allow_high_risk）。

        返回:
            None 表示放行；HIGH / CRITICAL 且未审批时返回 RISK_NOT_APPROVED，
            details.approval_hint 会告诉调用方怎么放行。
        """
        risk = definition.risk_level
        # LOW / MEDIUM 无需审批，直接放行
        if not risk.requires_approval:
            return None
        if self._approved(definition, ctx):
            return None
        return ToolError(
            ToolErrorCode.RISK_NOT_APPROVED,
            f"工具 {definition.name} 的风险等级为 {risk.value}，需要显式审批",
            {
                "tool": definition.name,
                "risk_level": risk.value,
                "approval_hint": f"授予 approvals 包含 {definition.name} 或 {risk.value}，或开启 allow_high_risk",
            },
            internal_details={
                "user_id": ctx.user_id,
                "tenant_id": ctx.tenant_id,
                "role": ctx.role,
                "approvals": sorted(ctx.approvals),
            },
        )

    def _approved(self, definition: ToolDefinition, ctx: ToolContext) -> bool:
        """判断高风险工具是否已获得审批（任一种方式命中即放行）。

        参数:
            definition: 待调用的工具定义。
            ctx: 调用上下文。

        返回:
            True 表示已审批。命中顺序：全局开关 → 按工具名审批 → 按风险等级审批。
        """
        # 1) 全局开关：配置或本轮上下文只要有一个开启就放行
        if ctx.allow_high_risk or self.config.allow_high_risk:
            return True
        approvals = ctx.approvals
        # 2) 按工具名精确审批  3) 按等级审批（HIGH 还能覆盖 CRITICAL）
        return (
            definition.name in approvals
            or definition.risk_level.value in approvals
            or RiskLevel.HIGH.value in approvals
        )

    def check(self, definition: ToolDefinition, ctx: ToolContext) -> ToolError | None:
        """一次性完成权限 + 风险检查（顺序固定，便于日志归因）。

        参数:
            definition: 待调用的工具定义。
            ctx: 调用上下文。

        返回:
            None 表示全部通过；否则返回第一个失败原因（权限优先于风险）。
        """
        return self.check_permission(definition, ctx) or self.check_risk(definition, ctx)
