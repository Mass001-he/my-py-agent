"""MCP 工具 Handler：把 Runtime 校验后的参数转发给远端 MCP client，并归一化结果与错误。

职责边界:
    - 参数校验由 Runtime 按 definition 的外部 JSON Schema 完成（ArgsModel=None），
      Handler 只拿到已校验的 dict，不再重复信任/解析原始 arguments_json；
    - 结果归一化为统一对象结构（content 块列表 + 可选 structured），
      图片/音频等二进制内容只保留元信息，丢弃 base64，避免吃光模型上下文；
    - 客户端异常映射为结构化 ToolExecutionError：远端失败是业务错，
      连接断开/协议错误是 HANDLER_ERROR，异常原文只进 internal_details/日志。
"""

from __future__ import annotations

from typing import Any, Mapping

from tool_runtime.errors import ToolErrorCode, ToolExecutionError, jsonable, preview, try_json_dumps
from tool_runtime.models import ToolContextLike

from .protocol import (
    MCPCallResult,
    MCPClientError,
    MCPClientProtocol,
    MCPConnectionError,
    MCPInvalidParamsError,
)

# 远端错误文本回喂模型时的最大长度：错误说明应简短可操作，不能把整段堆栈塞给模型
MAX_ERROR_CHARS = 500


class MCPToolHandler:
    """MCP 远端工具的本地代理实现。

    属性:
        name: 映射后的本地工具名（必须与 ToolDefinition.schema.name 一致）。
        remote_name: 远端工具原名（调用 tools/call 时使用）。
        server_id: 所属 MCP server 的配置 id（仅用于日志与内部诊断）。
        client: 该 server 对应的 MCP 客户端（Host 持有其生命周期）。
    """

    # 外部工具不走 pydantic：参数校验由 Runtime 按 JSON Schema 完成
    ArgsModel = None

    def __init__(
        self,
        *,
        name: str,
        remote_name: str,
        server_id: str,
        client: MCPClientProtocol,
        max_error_chars: int = MAX_ERROR_CHARS,
    ) -> None:
        """组装代理 Handler（由 MCPHost 在注册工具时创建）。

        参数:
            name: 映射后的本地工具名。
            remote_name: 远端工具原名。
            server_id: MCP server 配置 id。
            client: 已初始化的 MCP 客户端。
            max_error_chars: 远端错误文本回喂模型时的截断长度。
        """
        self.name = name
        self.remote_name = remote_name
        self.server_id = server_id
        self.client = client
        self.max_error_chars = max_error_chars

    async def handle(self, args: Any, ctx: ToolContextLike) -> dict[str, Any]:
        """把参数转发给远端 tools/call，并返回归一化结果。

        参数:
            args: Runtime 按外部 JSON Schema 校验后的参数字典。
            ctx: 调用上下文（本层不直接使用，保留以符合 Handler 协议）。

        返回:
            ``{"content": [...]}``，若远端返回 structuredContent 则附加 ``"structured"``。

        异常:
            ToolExecutionError: 参数被远端拒绝 / 远端工具报错 / 连接或协议失败；
            异常原文只进入 internal_details，不回喂模型。
        """
        arguments = _as_arguments_dict(args)
        try:
            result = await self.client.call_tool(self.remote_name, arguments)
        except MCPInvalidParamsError as exc:
            # JSON-RPC -32602：模型可修正参数后重试（与本地参数校验错误同码）
            raise ToolExecutionError(
                ToolErrorCode.INVALID_ARGUMENTS,
                f"远端工具 {self.name} 认为参数不合法，请按 JSON Schema 修正后重试",
                {"tool": self.name, "reason": "mcp_invalid_params"},
                retryable=True,
                internal_details={
                    **dict(exc.internal_details),
                    "server_id": self.server_id,
                    "remote_name": self.remote_name,
                    "reason": "mcp_invalid_params",
                    "error": preview(str(exc), 200),
                },
            ) from None
        except MCPConnectionError as exc:
            # 连接断开/未初始化：不是模型能靠改参数解决的，提示换工具或稍后再试
            raise ToolExecutionError(
                ToolErrorCode.HANDLER_ERROR,
                f"远端工具 {self.name} 暂时不可用，请改用其他工具或稍后再试",
                {"tool": self.name, "reason": "mcp_unavailable"},
                retryable=False,
                internal_details={
                    **dict(exc.internal_details),
                    "server_id": self.server_id,
                    "remote_name": self.remote_name,
                    "reason": "mcp_connection_lost",
                    "error": preview(str(exc), 200),
                },
            ) from None
        except MCPClientError as exc:
            # 其他协议/服务端错误：重试同样参数没有意义，异常原文只进日志
            raise ToolExecutionError(
                ToolErrorCode.HANDLER_ERROR,
                f"远端工具 {self.name} 返回协议错误，请勿重复重试相同参数",
                {"tool": self.name, "reason": "mcp_protocol_error"},
                retryable=False,
                internal_details={
                    **dict(exc.internal_details),
                    "server_id": self.server_id,
                    "remote_name": self.remote_name,
                    "reason": "mcp_protocol_error",
                    "error": preview(str(exc), 200),
                },
            ) from None

        if result.is_error:
            # 远端明确返回 isError=true：属于业务失败，文本截断后回喂模型
            text = preview(_result_error_text(result).strip(), self.max_error_chars)
            raise ToolExecutionError(
                ToolErrorCode.BUSINESS_ERROR,
                f"远端工具 {self.name} 返回业务错误，请阅读 details 后决定是否调整参数重试",
                {"tool": self.name, "reason": "mcp_tool_error", "message": text},
                retryable=False,
                internal_details={"server_id": self.server_id, "remote_name": self.remote_name},
            )

        return _normalize_result(result)


def _as_arguments_dict(args: Any) -> dict[str, Any]:
    """把 Runtime 传入的参数规整为 dict（兼容 Mapping 与 pydantic 模型）。

    参数:
        args: Runtime 传来的已校验参数（正常是 dict）。

    返回:
        浅拷贝的 dict，避免调用方后续修改原对象。

    异常:
        ToolExecutionError(HANDLER_ERROR): 参数不是对象结构（理论上不会发生，属实现接线错误）。
    """
    if args is None:
        return {}
    if isinstance(args, Mapping):
        return dict(args)
    model_dump = getattr(args, "model_dump", None)
    if callable(model_dump):
        data = model_dump()
        if isinstance(data, Mapping):
            return dict(data)
    raise ToolExecutionError(
        ToolErrorCode.HANDLER_ERROR,
        "MCP 工具参数必须是 JSON 对象",
        {"reason": "invalid_arguments_type"},
    )


def _result_error_text(result: MCPCallResult) -> str:
    """从远端错误结果中提取可读文本（text 块优先，其次 structuredContent）。"""
    parts: list[str] = []
    for block in result.content:
        if isinstance(block, Mapping) and block.get("type") == "text":
            text = block.get("text")
            if isinstance(text, str) and text:
                parts.append(text)
    if parts:
        return "\n".join(parts)
    if result.structured_content is not None:
        return try_json_dumps(jsonable(result.structured_content)) or ""
    return ""


def _normalize_content_block(block: Any) -> dict[str, Any]:
    """把单个内容块归一化为可安全回喂模型的结构。

    规则:
        - text: 保留 text；
        - image/audio: 丢弃 base64 数据，只保留 type / mimeType / size / omitted 标记；
        - 其他块: 经 jsonable 降级为纯 JSON 结构。
    """
    if not isinstance(block, Mapping):
        payload = jsonable(block)
        return payload if isinstance(payload, dict) else {"type": "unknown", "value": payload}

    block_type = block.get("type")
    if block_type == "text":
        text = block.get("text")
        return {"type": "text", "text": text if isinstance(text, str) else str(text or "")}
    if block_type in ("image", "audio"):
        data = block.get("data")
        normalized: dict[str, Any] = {"type": str(block_type)}
        mime = block.get("mimeType")
        if isinstance(mime, str) and mime:
            normalized["mimeType"] = mime
        # 不把 base64 塞进结果：既省 token 也避免敏感二进制回喂模型
        normalized["size"] = len(data) if isinstance(data, str) else 0
        normalized["omitted"] = True
        return normalized
    payload = jsonable(block)
    return payload if isinstance(payload, dict) else {"type": str(block_type or "unknown"), "value": payload}


def _normalize_result(result: MCPCallResult) -> dict[str, Any]:
    """把 MCPCallResult 归一化为 Runtime 可序列化的结果对象。"""
    payload: dict[str, Any] = {
        "content": [_normalize_content_block(block) for block in result.content],
    }
    if result.structured_content is not None:
        payload["structured"] = jsonable(result.structured_content)
    return payload
