"""Agent Tool Runtime —— 对外只暴露契约与入口，内部实现按层组织。

分层（依赖单向向下）：
    models / errors        L1 契约：零 IO
    context                L2 上下文（身份、租户、权限、预算）
    capability             L2 能力面：租户/角色/钉版的纯数据与解析
    validation             L2 策略：pydantic 校验与 schema 派生
    tool_state             L2 状态：启停与发布状态的持久化
    registry / policy      L2 策略：多版本注册、快照、权限、风险
    runtime                L3 执行：唯一调用 Handler 的入口
"""

from .capability import (
    CapabilityProfile,
    TenantPolicy,
    resolve_profile,
    resolve_profile_for_role,
    resolve_tenant,
)
from .context import ToolContext, new_trace_id
from .errors import ToolError, ToolErrorCode, ToolExecutionError, business_error
from .models import (
    Handler,
    RiskLevel,
    ToolCall,
    ToolDefinition,
    ToolEntry,
    ToolReleaseStatus,
    ToolResultMessage,
    ToolSchema,
    ToolSnapshot,
)
from .policy import PolicyConfig, ToolPolicy
from .registry import ToolRegistry, build_definition
from .runtime import ToolRuntime
from .tool_state import FamilyState, ToolStateStore, VersionState

__all__ = [
    "CapabilityProfile",
    "FamilyState",
    "Handler",
    "PolicyConfig",
    "RiskLevel",
    "TenantPolicy",
    "ToolCall",
    "ToolContext",
    "ToolDefinition",
    "ToolEntry",
    "ToolError",
    "ToolErrorCode",
    "ToolExecutionError",
    "ToolPolicy",
    "ToolRegistry",
    "ToolReleaseStatus",
    "ToolResultMessage",
    "ToolRuntime",
    "ToolSchema",
    "ToolSnapshot",
    "ToolStateStore",
    "VersionState",
    "build_definition",
    "business_error",
    "new_trace_id",
    "resolve_profile",
    "resolve_profile_for_role",
    "resolve_tenant",
]
