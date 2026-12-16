"""结构化错误模型。

设计约束：ToolRuntime 的任何失败都必须收敛成一个可 JSON 序列化的 ToolError，
不允许把 Python 异常/堆栈泄漏给 LLM 或上层调用方。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Mapping


class ToolErrorCode(str, Enum):
    """工具调用失败的结构化错误码（模型可据此自我修正）。

    语义分组（三类不可混用，否则会破坏模型的自我纠正策略与排障定位）：
        1. 能力面类：工具根本不在本轮视图里（TOOL_NOT_AVAILABLE / TOOL_RETIRED）
        2. 运维干预类：工具在视图里但被人为关掉（TOOL_DISABLED）
        3. 契约与执行类：参数、权限、审批、超时、业务、内部错误
    """

    # 能力面：工具不在本轮下发给模型的快照中。统一由这一个码表达，
    # 不区分“不存在 / 不属于你的角色 / 你没有权限”，避免模型据此探测能力边界。
    TOOL_NOT_AVAILABLE = "TOOL_NOT_AVAILABLE"
    # 注册表内的“工具确实没注册”，只用于装配期与内部诊断，不再回喂模型
    TOOL_NOT_FOUND = "TOOL_NOT_FOUND"
    # 快照里钉的版本在注册表中找不到：属于配置/装配错误，详情只进日志
    TOOL_VERSION_UNAVAILABLE = "TOOL_VERSION_UNAVAILABLE"
    # 版本已退役：仍可能存在于注册表，但不再对新的快照开放
    TOOL_RETIRED = "TOOL_RETIRED"
    # 工具被运维停用（族级或版本级）
    TOOL_DISABLED = "TOOL_DISABLED"
    # 远端工具定义已过期（TTL 到期尚未刷新完成），模型可稍后重试
    TOOL_EXPIRED = "TOOL_EXPIRED"
    SCHEMA_MISMATCH = "SCHEMA_MISMATCH"
    INVALID_ARGUMENTS = "INVALID_ARGUMENTS"
    PERMISSION_DENIED = "PERMISSION_DENIED"
    RISK_NOT_APPROVED = "RISK_NOT_APPROVED"
    TIMEOUT = "TIMEOUT"
    BUSINESS_ERROR = "BUSINESS_ERROR"
    HANDLER_ERROR = "HANDLER_ERROR"
    INTERNAL_ERROR = "INTERNAL_ERROR"


def jsonable(value: Any) -> Any:
    """把任意对象降级成 json.dumps 可处理的纯数据。

    参数:
        value: 任意 Python 对象（可能是 pydantic 模型、集合、时间、自定义类）。

    返回:
        只包含 dict / list / str / int / float / bool / None 的结构；
        实在无法降级的对象退化为 ``repr()`` 字符串，保证永不会抛异常。
    """
    # 基础类型直接返回，避免无意义递归
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Enum):
        return jsonable(value.value)
    if isinstance(value, Mapping):
        # 键统一转成字符串，因为 JSON 对象的 key 只能是字符串
        return {str(k): jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [jsonable(v) for v in value]
    # pydantic v2 模型：优先用 model_dump() 拿 dict
    model_dump = getattr(value, "model_dump", None)
    if callable(model_dump):
        try:
            return jsonable(model_dump())
        except (TypeError, ValueError):
            return repr(value)
    if hasattr(value, "isoformat"):
        try:
            return value.isoformat()
        except (TypeError, ValueError):
            return repr(value)
    try:
        json.dumps(value)
        return value
    except (TypeError, ValueError):
        return repr(value)


def try_json_dumps(payload: Any) -> str | None:
    """尝试把 payload 序列化为 JSON 文本。

    参数:
        payload: 待序列化的对象（通常是 ToolResultMessage.payload()）。

    返回:
        序列化成功返回 JSON 字符串；失败返回 None，由调用方决定降级策略。
        本项目所有“回喂模型”的内容都会先过这个检查。
    """
    try:
        return json.dumps(payload, ensure_ascii=False)
    except (TypeError, ValueError):
        return None


def preview(raw: str, limit: int = 200) -> str:
    """截断长文本，避免把整段输入塞进错误详情或日志。

    参数:
        raw: 原始文本（可能是很长的 JSON 或异常信息）。
        limit: 保留的最大字符数，默认 200。

    返回:
        原文本（不超限时）或“前缀...(truncated, total=N)”的截断文本。
    """
    if len(raw) <= limit:
        return raw
    return raw[:limit] + f"...(truncated, total={len(raw)})"


@dataclass(frozen=True)
class ToolError:
    """一次工具调用的结构化失败。

    详情分两段，边界由本类强制：
        details          —— 回喂模型的部分，只能包含模型据此能改进调用的信息
        internal_details —— 只进日志与排查，绝不回喂（租户、权限全集、版本表等）
    多租户下这条边界是硬要求：否则模型可以靠错误详情反推出别人的能力面。
    """

    code: ToolErrorCode
    message: str
    details: Mapping[str, Any] = field(default_factory=dict)
    retryable: bool = False
    internal_details: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """转成可 JSON 序列化的 dict（用于 role=tool 消息里的 error 字段）。

        返回:
            ``{"code", "message", "details", "retryable"}``；code 转成字符串，
            details 经 jsonable 降级，确保模型能原样收到。internal_details 不在此输出。
        """
        return {
            "code": self.code.value,
            "message": self.message,
            "details": jsonable(dict(self.details)),
            "retryable": self.retryable,
        }

    def to_audit_dict(self) -> dict[str, Any]:
        """转成带内部诊断信息的 dict，仅供日志与审计使用。

        返回:
            在 to_dict() 基础上合并 internal_details，并显式标注主体与版本，
            使“哪个租户/角色/版本失败”可以直接从日志回答。
        """
        payload = self.to_dict()
        payload["internal_details"] = jsonable(dict(self.internal_details))
        return payload

    def __str__(self) -> str:
        """人类可读形式，主要用于日志：``[CODE] message``。"""
        return f"[{self.code.value}] {self.message}"


class ToolExecutionError(Exception):
    """Handler 主动抛出的结构化失败（业务错误、拒绝执行等）。

    Runtime 会把它原样映射为 ToolError；其它未捕获异常则统一降级为 HANDLER_ERROR。
    """

    def __init__(
        self,
        code: ToolErrorCode,
        message: str,
        details: Mapping[str, Any] | None = None,
        retryable: bool = False,
        internal_details: Mapping[str, Any] | None = None,
    ) -> None:
        """构造一个可由 Runtime 识别的结构化异常。

        参数:
            code: 错误码，决定模型看到哪个 code（如 INVALID_ARGUMENTS / BUSINESS_ERROR）。
            message: 面向模型/用户的简短说明，会原样进入 error.message。
            details: 回喂模型的结构化补充，如 ``{"errors": [...], "supported_cities": [...]}``。
            retryable: 模型是否值得用相同/修正后的参数重试（超时、参数错误通常为 True）。
            internal_details: 只进日志的排查信息（如缺失权限全集、配置错误细节），不回喂模型。
        """
        super().__init__(message)
        self.code = code
        self.message = message
        # 防御 None：统一成 dict，避免调用方拿 details 时还要判空
        self.details = dict(details or {})
        self.retryable = retryable
        self.internal_details = dict(internal_details or {})

    def to_tool_error(self) -> ToolError:
        """转成不可变的 ToolError，供 ToolResultMessage 携带与序列化。"""
        return ToolError(self.code, self.message, self.details, self.retryable, self.internal_details)


def business_error(
    message: str,
    *,
    internal_details: Mapping[str, Any] | None = None,
    **details: Any,
) -> ToolExecutionError:
    """构造一个业务失败（例如城市不在 mock 库中）。

    参数:
        message: 直接给模型看的失败描述，应包含可操作的提示。
        internal_details: 只进日志的排查信息（如租户 id、库路径），不回喂模型。
        **details: 结构化补充（如 supported_cities / hint），模型可据此换参数重试。

    返回:
        带 ``BUSINESS_ERROR`` 码的 ToolExecutionError，由 Runtime 转成结构化结果。
    """
    return ToolExecutionError(ToolErrorCode.BUSINESS_ERROR, message, details, False, internal_details)
