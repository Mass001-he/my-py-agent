"""Fake LLM 客户端：脚本化响应，用于离线演示与单元测试（零网络）。"""

from __future__ import annotations

import copy
from typing import Any, Sequence

from .base import LLMClient, LLMResponse, LLMToolCall


class FakeLLMClient(LLMClient):
    """按对话轮次依次吐出预设响应；脚本用尽后返回默认文本。

    属性:
        calls: 每次 chat() 的请求快照（深拷贝），供测试断言“发给了模型什么”。
    """

    name = "fake"

    def __init__(
        self,
        script: Sequence[LLMResponse] | None = None,
        default_content: str = "（离线模式）演示脚本已结束。",
    ) -> None:
        """初始化脚本化客户端。

        参数:
            script: 按轮次排列的预设响应；None 表示无脚本（总是返回默认文本）。
            default_content: 脚本用尽后返回的文本内容。
        """
        self._script = list(script or [])
        self._default_content = default_content
        self.calls: list[dict[str, Any]] = []  # 记录每次请求，供测试断言

    async def chat(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None) -> LLMResponse:
        """返回脚本中对应轮次的响应（不发起任何网络请求）。

        参数:
            messages: 对话历史，仅记录不解析。
            tools: 本轮工具 schema，仅记录不解析。

        返回:
            第 n 次调用返回 script[n]；超出脚本长度后返回默认文本响应。
        """
        # 深拷贝入参：避免后续轮次修改 messages 时回填到历史记录中
        self.calls.append({"messages": copy.deepcopy(messages), "tools": copy.deepcopy(tools or [])})
        index = len(self.calls) - 1
        if index < len(self._script):
            return self._script[index]
        return LLMResponse(content=self._default_content, model="fake")


def tool_call_response(*calls: LLMToolCall, content: str | None = None) -> LLMResponse:
    """快速构造一个“带工具调用”的假响应。

    参数:
        *calls: 一个或多个工具调用。
        content: 可选的伴随文本（模拟模型“边说边调”）。

    返回:
        model="fake" 的 LLMResponse。
    """
    return LLMResponse(content=content, tool_calls=list(calls), model="fake")


def call(call_id: str, name: str, arguments: str) -> LLMToolCall:
    """快速构造一次工具调用（arguments 直接传 JSON 字符串）。

    参数:
        call_id: 调用 id，必须与后续 tool 消息配对。
        name: 工具名。
        arguments: 参数 JSON 字符串，不做校验（故意可构造非法值用于测试）。
    """
    return LLMToolCall(id=call_id, name=name, arguments=arguments)


def build_offline_demo_script() -> list[LLMResponse]:
    """构造离线演示脚本：一轮查天气、一轮查数据库、最后一轮给出总结。

    返回:
        三轮响应：两个 tool_calls 轮次 + 一个纯文本收尾轮次。
    """
    return [
        tool_call_response(
            call("call_offline_weather", "weather_get_weather", '{"city": "北京", "unit": "c"}'),
            content="我先查一下北京天气。",
        ),
        tool_call_response(
            call(
                "call_offline_db",
                "db_query",
                '{"sql": "SELECT COUNT(*) AS user_count FROM users", "limit": 10}',
            ),
            content="再查一下用户数量。",
        ),
        LLMResponse(
            content=(
                "（离线演示）已通过 Tool Runtime 完成两次工具调用："
                "weather_get_weather 返回北京天气，db_query 返回 users 表行数。"
                "整条链路为 LLM → Tool Call → Tool Runtime → Handler → Tool Result → 下一轮 LLM。"
            ),
            model="fake",
        ),
    ]
