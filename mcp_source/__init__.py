"""MCP 接入层（mcp_source）：Host / Client / Server 概念在本项目中的落地。

分层:
    protocol.py  —— 客户端协议与数据模型（不绑定传输实现，便于 Fake 替换）
    config.py    —— server 接入配置解析与校验（默认拒绝；凭据只存环境变量名）
    naming.py    —— 远端工具名 → 合法本地工具名映射（确定性、可逆）
    schema.py    —— inputSchema 规范化、限制、指纹与版本号派生
    handler.py   —— MCP 工具 Handler 代理（参数转发、结果归一化、错误映射）
    host.py      —— MCPHost：发现 → 过滤 → 注册 → 能力面 pin → TTL 刷新 → 关闭
    fake.py      —— FakeMCPClient：离线演示与单测替身

边界:
    本包是“外部工具来源适配层”，只负责把远端工具变成 ToolRegistry 里的外部定义；
    能力面 overlay、版本治理与刷新协调归内核 ToolCatalog；执行仍统一经过 Registry → Snapshot → Runtime。
    本包实现 tool_runtime.sources.ToolSourceProvider 契约（结构化满足）。
"""

from .config import MCPConfig, MCPConfigError, MCPServerConfig, load_mcp_config
from .fake import FakeMCPClient
from .handler import MCPToolHandler
from .host import MCP_SOURCE_KIND, MCPHost, MCPHostError, ensure_mcp_source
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
    "MCP_SOURCE_KIND",
    "ensure_mcp_source",
    "load_mcp_config",
    "map_tool_name",
    "normalize_input_schema",
    "schema_signature",
    "version_from_signature",
]
