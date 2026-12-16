"""DeepSeek 客户端（OpenAI 兼容协议）。

密钥、base_url、model 全部来自 .env；代码里不出现任何硬编码密钥。
"""

from __future__ import annotations

import logging
from typing import Any

from app.config import Settings

from .adapter import parse_tool_calls
from .base import LLMClient, LLMError, LLMResponse


class DeepSeekClient(LLMClient):
    """DeepSeek 客户端（通过 OpenAI 兼容接口调用）。"""

    name = "deepseek"

    def __init__(self, settings: Settings, logger: logging.Logger | None = None) -> None:
        """构造异步客户端（不会发起网络请求）。

        参数:
            settings: 配置对象，提供 api_key / base_url / model / timeout。
            logger: 可选 logger，目前仅保存以保持接口一致。

        异常:
            RuntimeError: 缺少 DEEPSEEK_API_KEY（由 settings.require_api_key 抛出）。
        """
        # 延迟导入：--offline 模式不应因为未安装 openai 而失败
        from openai import AsyncOpenAI  # 延迟导入：--offline 模式无需构造网络客户端

        self.settings = settings
        self.model = settings.deepseek_model
        self.logger = logger
        self._client = AsyncOpenAI(
            api_key=settings.require_api_key(),
            base_url=settings.deepseek_base_url,
            timeout=settings.request_timeout_s,
            # 只重试 1 次：配合上层轮次控制，避免卡住演示
            max_retries=1,
        )

    async def chat(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None) -> LLMResponse:
        """调用 DeepSeek 完成一轮对话。

        参数:
            messages: 完整对话历史（含历史 tool 消息）。
            tools: 下发给模型的工具 schema；None 或空列表时不传 tools。

        返回:
            归一化的 LLMResponse（含 content / tool_calls / usage）。

        异常:
            LLMError: 网络、鉴权、限流失败，或返回了空 choices。
        """
        kwargs: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "max_tokens": self.settings.max_tokens,
            # 低温度：让工具调用行为更稳定，便于演示与测试
            "temperature": 0.2,
        }
        if tools:
            kwargs["tools"] = tools
            # auto：由模型自行决定是否调用工具
            kwargs["tool_choice"] = "auto"

        try:
            completion = await self._client.chat.completions.create(**kwargs)
        except Exception as exc:  # 网络 / 鉴权 / 限流统一收敛
            # 统一包装成 LLMError，上层无需依赖 openai 的异常体系
            raise LLMError(f"调用 DeepSeek 失败：{type(exc).__name__}: {exc}") from exc

        if not completion.choices:
            raise LLMError("DeepSeek 返回了空的 choices")
        # 本项目不做多候选，只取第一个 choice
        choice = completion.choices[0]
        content, calls = parse_tool_calls(choice.message)
        usage = None
        if getattr(completion, "usage", None) is not None:
            # 只保留三个常用字段，避免把厂商私有字段带进日志
            usage = {
                "prompt_tokens": completion.usage.prompt_tokens,
                "completion_tokens": completion.usage.completion_tokens,
                "total_tokens": completion.usage.total_tokens,
            }
        return LLMResponse(
            content=content,
            tool_calls=calls,
            model=getattr(completion, "model", self.model),
            finish_reason=getattr(choice, "finish_reason", None),
            usage=usage,
        )
