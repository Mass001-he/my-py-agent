"""MCP 接入层协议与数据模型。

只定义 Host 需要的抽象（MCPClientProtocol + 工具/调用结果 + 错误类型），
不绑定具体传输实现（stdlib / HTTP）也不依赖官方 SDK。
这样测试可以注入 FakeMCPClient，真实 SDK 适配器只要实现同一协议即可替换。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Protocol, runtime_checkable


@dataclass(frozen=True)
class MCPToolInfo:
    """tools/list 返回的单个远端工具描述（全部视为不可信输入）。"""

    name: str
    description: str = ""
    # 远端下发的 inputSchema（JSON Schema 原文），由 Host 负责规范化与限制
    input_schema: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class MCPCallResult:
    """tools/call 的归一化结果（不直接把传输层 DTO 透传给 Handler）。"""

    is_error: bool = False
    content: tuple[Mapping[str, Any], ...] = ()
    structured_content: Any = None


class MCPClientError(Exception):
    """MCP 客户端可预期错误的基类（连接断开、协议错误、参数错误等）。

    约定:
        - 异常原文只进 internal_details/日志，绝不直接回喂模型；
        - retryable 表示“原样重试是否有意义”，由 Handler 映射到 ToolError。
    """

    def __init__(
        self,
        message: str,
        *,
        retryable: bool = False,
        internal_details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.retryable = retryable
        self.internal_details = dict(internal_details or {})


class MCPConnectionError(MCPClientError):
    """连接未建立 / 已断开 / 初始化失败。"""


class MCPProtocolError(MCPClientError):
    """协议或服务端内部错误（JSON-RPC error 等）。"""


class MCPInvalidParamsError(MCPClientError):
    """远端判定参数不合法（JSON-RPC -32602），模型可修正后重试。"""


@runtime_checkable
class MCPClientProtocol(Protocol):
    """MCP 客户端最小协议：一个实例只对应一个 server 连接。"""

    async def initialize(self) -> None:
        """完成协议握手与能力协商；失败时抛 MCPConnectionError/MCPClientError。"""
        ...

    async def list_tools(self) -> list[MCPToolInfo]:
        """拉取全部远端工具（实现需处理分页）；失败时抛 MCPClientError。"""
        ...

    async def call_tool(self, name: str, arguments: Mapping[str, Any]) -> MCPCallResult:
        """调用远端工具；arguments 为已通过 schema 校验的 dict。"""
        ...

    async def close(self) -> None:
        """关闭连接并释放资源（子进程/HTTP session），必须幂等且不抛异常。"""
        ...
