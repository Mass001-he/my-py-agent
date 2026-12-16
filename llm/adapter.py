"""LLM 适配层：负责"模型消息 ↔ Runtime 契约"的双向转换。

    - to_tool_calls：OpenAI tool_calls -> ToolCall（原样保留 tool_call_id）
    - assistant_message：原样回填 assistant.tool_calls，保证下一轮配对合法
    - tool_messages：ToolResultMessage -> role=tool 消息

本层不接触 Handler，只处理 schema 与消息结构。
"""

from __future__ import annotations

import json
from typing import Any, Sequence

from tool_runtime.models import ToolCall, ToolResultMessage

from .base import LLMResponse, LLMToolCall


def to_tool_calls(response: LLMResponse, snapshot_id: str) -> list[ToolCall]:
    """把模型的工具调用转成 Runtime 的 ToolCall 契约。

    参数:
        response: 本轮 LLM 响应。
        snapshot_id: 本轮下发给模型的快照 id，随 ToolCall 一起传给 Runtime。

    返回:
        ToolCall 列表，顺序与 response.tool_calls 一致。

    关键点:
        tool_call_id 原样保留（不自己生成），否则回喂 LLM 时无法与
        assistant.tool_calls 配对，API 会直接 400；index 保留原始位置，便于排序。
    """
    calls: list[ToolCall] = []
    for index, item in enumerate(response.tool_calls):
        calls.append(
            ToolCall(
                tool_call_id=item.id,
                name=item.name,
                # arguments 可能为空串，统一回退为 {} 以免后续 json 解析报错
                arguments_json=item.arguments or "{}",
                snapshot_id=snapshot_id,
                index=index,
            )
        )
    return calls


def assistant_message(response: LLMResponse) -> dict[str, Any]:
    """构造要追加进对话历史的 assistant 消息。

    参数:
        response: 本轮 LLM 响应。

    返回:
        OpenAI 格式的 assistant 消息；有 tool_calls 时必须原样回填，
        否则下一轮请求会因缺少配对而 400。
    """
    message: dict[str, Any] = {"role": "assistant", "content": response.content or ""}
    if response.tool_calls:
        message["tool_calls"] = [
            {
                "id": call.id,
                "type": "function",
                "function": {"name": call.name, "arguments": call.arguments or "{}"},
            }
            for call in response.tool_calls
        ]
    return message


def tool_messages(results: Sequence[ToolResultMessage]) -> list[dict[str, str]]:
    """把 Runtime 的执行结果批量转成 role=tool 消息。

    参数:
        results: execute_many 返回的结果列表。

    返回:
        OpenAI 格式的 tool 消息列表，顺序需与 assistant.tool_calls 保持一致。
    """
    return [result.to_llm_message() for result in results]


def parse_tool_calls(raw_message: Any) -> tuple[str | None, list[LLMToolCall]]:
    """把 OpenAI SDK 返回的 message 对象解析成（文本, 工具调用列表）。

    参数:
        raw_message: ``completion.choices[0].message``，SDK 对象或 dict 风格对象。

    返回:
        ``(content, tool_calls)``；content 可能为 None。

    说明:
        用 getattr 而非属性下标，兼容 SDK 对象与测试用的简单替身；
        缺少 function 的异常项直接跳过，不让脏数据进入后续流程。
    """
    content = getattr(raw_message, "content", None)
    raw_calls = getattr(raw_message, "tool_calls", None) or []
    calls: list[LLMToolCall] = []
    for item in raw_calls:
        function = getattr(item, "function", None)
        if function is None:
            continue
        calls.append(
            LLMToolCall(
                id=getattr(item, "id", "") or "",
                name=getattr(function, "name", "") or "",
                arguments=getattr(function, "arguments", "") or "{}",
            )
        )
    return content, calls


def dumps_for_debug(payload: Any) -> str:
    """把任意对象尽最大努力格式化为可读 JSON，仅用于调试输出。

    参数:
        payload: 待输出的对象（可能含不可序列化的值）。

    返回:
        缩进 2 空格的 JSON 字符串；序列化失败时回退到 repr()。
    """
    try:
        return json.dumps(payload, ensure_ascii=False, indent=2)
    except (TypeError, ValueError):
        return repr(payload)
