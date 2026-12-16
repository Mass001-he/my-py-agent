"""运维侧示例工具：服务运行状态查询。

它存在的意义不是“多一个工具”，而是给能力面提供一个**只有运维角色能看到**的工具：
客服角色的 profile 里没有它，模型从头到尾看不到，而不是“看得到但被拒绝”。
"""

from __future__ import annotations

from typing import Any, Mapping

from pydantic import BaseModel, ConfigDict, Field

from tool_runtime.context import ToolContext


class ServiceStatusArgs(BaseModel):
    """ops_service_status 的参数契约：服务名 + 观察窗口。"""

    model_config = ConfigDict(extra="forbid")

    service: str = Field(
        ...,
        min_length=2,
        max_length=32,
        pattern=r"^[a-z0-9][a-z0-9-]*$",
        description="服务名，小写字母/数字/短横线，如 payment-api",
    )
    window_minutes: int = Field(30, ge=1, le=240, description="统计窗口（分钟，1-240）")


class ServiceStatusHandler:
    """离线 mock 的服务状态 Handler。

    返回里刻意带上 ``tenant_id``：证明租户标识确实通过 ToolContext 流到了业务层，
    而不是只在日志里出现一次。真实实现应据此去查询该租户自己的监控数据源。

    属性:
        name: 工具名，必须与注册时一致。
        ArgsModel: 参数模型（service / window_minutes）。
    """

    name = "ops_service_status"
    ArgsModel = ServiceStatusArgs

    async def handle(self, args: ServiceStatusArgs, ctx: ToolContext) -> Mapping[str, Any]:
        """返回确定性的服务状态摘要（不访问网络，便于测试断言）。

        参数:
            args: 已校验的参数（服务名与统计窗口）。
            ctx: 调用上下文，使用 tenant_id 表明数据作用域。

        返回:
            ``{tenant_id, service, window_minutes, status, error_rate_pct, p95_latency_ms}``。
        """
        # 用服务名做确定性映射，保证同一输入永远同一输出（测试可断言）
        digest = sum(ord(char) for char in args.service)
        degraded = digest % 5 == 0
        return {
            "tenant_id": ctx.tenant_id,
            "service": args.service,
            "window_minutes": args.window_minutes,
            "status": "degraded" if degraded else "healthy",
            "error_rate_pct": round((digest % 11) / 10, 2),
            "p95_latency_ms": 120 + digest % 400,
        }
