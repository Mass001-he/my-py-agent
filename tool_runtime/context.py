"""ToolContext：一次工具调用所携带的主体、权限、审批与预算信息。

Handler 只能通过 ctx 拿到外部世界信息，不允许直接读全局环境变量或数据库连接，
这样 Runtime 才能在调用前后做权限判定、超时裁剪与审计。
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field, replace
from typing import Any


def new_trace_id(prefix: str = "trace") -> str:
    """生成一次调用链的 trace_id。

    参数:
        prefix: trace_id 的前缀，便于在日志里区分事件来源（如 trace / turn）。

    返回:
        形如 ``trace-3ec5bfe2fa86`` 的字符串；只取 uuid4 前 12 位，兼顾唯一性与可读性。
    """
    # 截断 uuid，避免日志里出现超长不可读字符串
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


@dataclass
class ToolContext:
    """一次工具调用的可信上下文。

    所有身份/权限字段都只能由宿主（CLI、服务端）注入，模型通过参数无法影响其中任何一项。
    """

    trace_id: str = field(default_factory=new_trace_id)
    session_id: str = "local"
    # 调用者身份：语义上等价于“是谁在调”，用于审计与日志归因
    user_id: str = "local-user"
    # 租户：数据隔离的作用域键，Handler 只能通过它解析自己该用哪份资源
    tenant_id: str = "demo-tenant"
    # 角色与它对应的能力面名称：决定“能看到哪些工具”，与 permissions 的“能不能调”正交
    role: str = "default"
    profile_name: str = "default"
    # 已授予的权限点；由 ToolPolicy 在执行期作为兜底校验
    permissions: frozenset[str] = frozenset()
    approvals: frozenset[str] = frozenset()
    allow_high_risk: bool = False
    deadline: float | None = None  # time.monotonic() 绝对时刻

    @classmethod
    def with_timeout(cls, timeout_s: float, **kwargs: Any) -> "ToolContext":
        """创建一个带总预算的上下文（整个会话共用一个 deadline）。

        参数:
            timeout_s: 总预算秒数，Runtime 会把工具自身超时与剩余预算取小值。
            **kwargs: 透传给 ToolContext 的其它字段（如 permissions / user_id）。

        返回:
            新的 ToolContext 实例，deadline 为 ``time.monotonic() + timeout_s``。
        """
        # 用 monotonic 而非 time.time，避免系统时钟回拨导致预算计算异常
        return cls(deadline=time.monotonic() + timeout_s, **kwargs)

    def remaining(self) -> float | None:
        """距离 deadline 的剩余秒数。

        返回:
            剩余秒数（可能为负数，表示已超预算）；未设置 deadline 时返回 None，
            表示不限制总时长，由各工具自身的 timeout_s 控制。
        """
        if self.deadline is None:
            return None
        return self.deadline - time.monotonic()

    def has_permission(self, permission: str) -> bool:
        """判断是否已授予某个权限，支持两种通配写法。

        参数:
            permission: 待检查的权限名，如 ``tool.db.read``。

        返回:
            True 表示已授权；False 表示需要由 ToolPolicy 返回 PERMISSION_DENIED。

        匹配规则（按短路顺序）:
            1. ``*``            —— 授予全部权限
            2. 完全相等         —— 精确授权
            3. ``tool.*`` 前缀  —— 授予某个命名空间下的全部权限
        """
        for granted in self.permissions:
            if granted == "*" or granted == permission:
                return True
            # granted[:-1] 把 "tool.*" 变成 "tool."，再判断前缀是否匹配
            if granted.endswith(".*") and permission.startswith(granted[:-1]):
                return True
        return False

    def fork(self) -> "ToolContext":
        """为每次 LLM 轮次派生一个新上下文。

        返回:
            仅 trace_id 不同、其余字段（权限、审批、预算）完全共享的副本。
            这样同一会话的多次工具调用可以在日志里按轮次区分。
        """
        return replace(self, trace_id=new_trace_id())

    def derive(self, **changes: Any) -> "ToolContext":
        """基于当前上下文派生一个修改了部分字段的副本（不修改原对象）。

        参数:
            **changes: 需要覆盖的字段，如 ``approvals=frozenset({"db_query"})``。

        返回:
            新的 ToolContext 实例，常用于测试中临时提权/提审批。
        """
        return replace(self, **changes)
