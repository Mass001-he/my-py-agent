"""Fake MCP 客户端：零 IO 的可编程客户端，用于离线演示与单元测试。

实现 MCPClientProtocol，可注入初始化/发现/调用错误与延迟，便于覆盖：
    - 启动失败（fail_fast / skip）；
    - TTL 刷新失败；
    - 并发 ensure_fresh 单飞；
    - 调用超时与错误映射。
"""

from __future__ import annotations

import asyncio
from typing import Any, Callable, Mapping, Sequence

from .protocol import MCPCallResult, MCPToolInfo


class FakeMCPClient:
    """内存假客户端：按预设工具清单响应 list_tools，按预设实现响应 call_tool。

    属性（供测试断言）:
        initialized / closed: 生命周期状态。
        initialize_calls / list_calls: 调用次数（用于断言单飞刷新）。
        call_calls: 每次 tools/call 的 (远端工具名, 参数字典) 列表。
    """

    def __init__(
        self,
        server_id: str = "fake",
        tools: Sequence[MCPToolInfo] | None = None,
        *,
        call_impl: Callable[[str, Mapping[str, Any]], MCPCallResult] | None = None,
    ) -> None:
        """初始化假客户端。

        参数:
            server_id: 所属 server id（仅展示/日志用）。
            tools: 初始远端工具清单；测试中可直接改 ``client.tools`` 模拟服务端变更。
            call_impl: 自定义调用实现；None 时返回 ``called <remote_name>`` 文本块。
        """
        self.server_id = server_id
        self.tools: list[MCPToolInfo] = list(tools or [])
        self._call_impl = call_impl
        self.initialized = False
        self.closed = False
        self.initialize_calls = 0
        self.list_calls = 0
        self.call_calls: list[tuple[str, dict[str, Any]]] = []
        # 故障注入点：非 None 时对应方法抛出该异常
        self.initialize_error: Exception | None = None
        self.list_error: Exception | None = None
        self.call_error: Exception | None = None
        # 延迟注入点：模拟慢服务，用于并发单飞与超时测试
        self.list_delay_s: float = 0.0
        self.call_delay_s: float = 0.0

    async def initialize(self) -> None:
        """模拟 initialize 握手。"""
        self.initialize_calls += 1
        if self.initialize_error is not None:
            raise self.initialize_error
        self.initialized = True
        self.closed = False

    async def list_tools(self) -> list[MCPToolInfo]:
        """返回当前工具清单的副本（模拟 tools/list）。"""
        self.list_calls += 1
        if self.list_delay_s > 0:
            await asyncio.sleep(self.list_delay_s)
        if self.list_error is not None:
            raise self.list_error
        return list(self.tools)

    async def call_tool(self, name: str, arguments: Mapping[str, Any]) -> MCPCallResult:
        """记录并模拟 tools/call。"""
        self.call_calls.append((name, dict(arguments)))
        if self.call_delay_s > 0:
            await asyncio.sleep(self.call_delay_s)
        if self.call_error is not None:
            raise self.call_error
        if self._call_impl is not None:
            return self._call_impl(name, dict(arguments))
        return MCPCallResult(content=({"type": "text", "text": f"called {name}"},))

    async def close(self) -> None:
        """幂等关闭连接。"""
        self.closed = True
        self.initialized = False
