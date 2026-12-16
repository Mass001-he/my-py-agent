"""LLM 工厂：按运行模式返回 DeepSeek 或 Fake 客户端。"""

from __future__ import annotations

from app.config import Settings

from .base import LLMClient, LLMError, LLMResponse, LLMToolCall
from .fake import FakeLLMClient, build_offline_demo_script

__all__ = ["FakeLLMClient", "LLMClient", "LLMError", "LLMResponse", "LLMToolCall", "create_llm_client"]


def create_llm_client(settings: Settings, offline: bool = False) -> LLMClient:
    """按运行模式创建 LLM 客户端。

    参数:
        settings: 配置对象（离线模式不读取其中的密钥）。
        offline: True 返回脚本化 Fake 客户端（零网络），False 返回真实 DeepSeek 客户端。

    返回:
        实现了 LLMClient 协议的实例。
    """
    if offline:
        # 离线模式：用内置脚本驱动一次完整闭环，不需要 API Key
        return FakeLLMClient(script=build_offline_demo_script())
    # 延迟导入：避免离线模式也必须安装 openai 才能启动
    from .deepseek import DeepSeekClient

    return DeepSeekClient(settings)
