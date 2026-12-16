"""LLM 客户端协议与响应数据结构（与具体厂商解耦，便于 Fake 客户端替换）。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable


@dataclass(frozen=True)
class LLMToolCall:
    """模型发起的一次工具调用请求（对应 OpenAI tool_calls 中的一项）。

    属性:
        id: 工具调用唯一 id，必须原样回填到 role=tool 消息的 tool_call_id。
        name: 工具名，必须与注册表中的名字完全一致。
        arguments: 模型生成的参数 JSON 字符串（未校验，交给 Runtime 校验）。
    """

    id: str
    name: str
    arguments: str


@dataclass
class LLMResponse:
    """一轮 LLM 调用的归一化结果（与具体厂商 SDK 解耦）。

    属性:
        content: 文本回复；纯工具调用轮次可能为 None。
        tool_calls: 本轮请求的工具调用列表，空列表表示结束。
        model: 实际使用的模型名，便于日志与排查。
        finish_reason: 结束原因（stop / tool_calls / length 等）。
        usage: token 用量，厂商未返回时为 None。
    """

    content: str | None = None
    # 用 default_factory 而不是可变默认值，避免多个实例共享同一个 list
    tool_calls: list[LLMToolCall] = field(default_factory=list)
    model: str = ""
    finish_reason: str | None = None
    usage: dict[str, Any] | None = None


class LLMError(RuntimeError):
    """LLM 调用失败（网络、鉴权、限流等）。"""


@runtime_checkable
class LLMClient(Protocol):
    """LLM 客户端协议：Agent 只依赖这个接口，对具体实现无感。"""

    name: str

    async def chat(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None) -> LLMResponse:
        """发起一轮对话。

        参数:
            messages: 完整对话历史（system / user / assistant / tool 消息）。
            tools: 下发给模型的工具 schema 列表（OpenAI function 格式）；None 表示本轮不提供工具。

        返回:
            归一化的 LLMResponse。

        异常:
            LLMError: 网络、鉴权、限流等调用失败。
        """
        ...
