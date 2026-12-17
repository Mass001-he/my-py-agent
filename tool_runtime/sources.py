"""外部工具来源契约（来源无关的 port 层定义）。

作用:
    把「工具来源需要提供什么能力」变成内核里的稳定契约，任意外部来源适配层
    （MCP、其它远端协议、插件市场等）只要实现这些 Protocol 即可接入：

    - ToolRefresher：快照前刷新钩子。AgentLoop 每轮 build_snapshot 前调用，
      让带 TTL 的外部工具先续期或更新；
    - ToolSourceProvider：外部来源提供者的完整生命周期契约（启动、刷新、关闭），
      由具体适配层的 Host 实现（如 MCPHost 结构化满足）。

边界:
    本模块只定义协议，不做任何 IO、不绑定任何具体协议；
    适配层向内依赖它，内核不反向依赖适配层。
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable


@runtime_checkable
class ToolRefresher(Protocol):
    """快照前刷新钩子：在每轮 build_snapshot 前刷新到期的外部工具定义。

    约定:
        ensure_fresh() 内部自行兜底单个来源的刷新失败，不向循环抛业务异常；
        刷新完成后下一轮的 build_snapshot 才能看到续期/新版本的工具。
    """

    async def ensure_fresh(self) -> None:
        """刷新到期的外部工具定义（无到期项时应近似零开销）。"""
        ...


@runtime_checkable
class ToolSourceProvider(ToolRefresher, Protocol):
    """外部工具来源提供者的生命周期契约（如 MCPHost）。

    约定:
        start() 负责连接、发现并把外部工具注册进 ToolRegistry；
        ensure_fresh() 负责按需刷新；
        aclose() 负责释放连接与后台任务，必须幂等且不抛业务异常。
    """

    @property
    def is_started(self) -> bool:
        """来源提供者是否已完成启动。"""
        ...

    async def start(self) -> None:
        """启动来源：连接、发现并注册外部工具。"""
        ...

    async def aclose(self) -> None:
        """关闭来源并释放全部资源（幂等）。"""
        ...
