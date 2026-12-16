"""MCP 接入层（mcp_runtime）：Host / Client / Server 概念在本项目中的落地。

分层:
    protocol.py  —— 客户端协议与数据模型（不绑定传输实现，便于 Fake 替换）
    config.py    —— server 接入配置解析与校验（默认拒绝；凭据只存环境变量名）
    naming.py    —— 远端工具名 → 合法本地工具名映射（确定性、可逆）
    schema.py    —— inputSchema 规范化、限制、指纹与版本号派生
    handler.py   —— MCP 工具 Handler 代理（参数转发、结果归一化、错误映射）
    host.py      —— MCPHost：发现 → 过滤 → 注册 → 能力面 overlay → TTL 刷新 → 关闭
    fake.py      —— FakeMCPClient：离线演示与单测替身

边界:
    本包只负责“把远端工具变成 Registry 里的外部定义”，不修改 Runtime 执行入口；
    工具调用仍统一经过 Registry → Snapshot → Runtime。
"""

from .config import MCPConfig, MCPConfigError, MCPServerConfig, load_mcp_config
from .fake import FakeMCPClient
from .handler import MCPToolHandler
from .host import MCPHost, MCPHostError
from .naming import map_tool_name
from .protocol import (
    MCPCallResult,
    MCPClientError,
    MCPClientProtocol,
    MCPConnectionError,
    MCPInvalidParamsError,
    MCPProtocolError,
    MCPToolInfo,
)
from .schema import MCPSchemaError, normalize_input_schema, schema_signature, version_from_signature

__all__ = [
    "FakeMCPClient",
    "MCPCallResult",
    "MCPClientError",
    "MCPClientProtocol",
    "MCPConfig",
    "MCPConfigError",
    "MCPConnectionError",
    "MCPHost",
    "MCPHostError",
    "MCPInvalidParamsError",
    "MCPProtocolError",
    "MCPSchemaError",
    "MCPServerConfig",
    "MCPToolHandler",
    "MCPToolInfo",
    "load_mcp_config",
    "map_tool_name",
    "normalize_input_schema",
    "schema_signature",
    "version_from_signature",
]
