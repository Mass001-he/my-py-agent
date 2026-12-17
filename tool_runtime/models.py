"""L1 契约层。

核心不变量（对应"不要把工具实现直接暴露给模型"）：
    ToolSchema  —— 模型能看到的全部内容：name / description / JSON Schema 参数
    ToolDefinition —— Registry 与 Runtime 私有：额外持有 handler 引用、风险等级、权限、超时
    ToolSnapshot.public_tools() 在结构上只能访问 ToolSchema，取不到 handler。
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Mapping, Protocol, runtime_checkable

from .errors import ToolError, jsonable, try_json_dumps

# 与 OpenAI / DeepSeek function name 限制保持一致（不允许点号），注册期即失败而不是等 API 400
TOOL_NAME_PATTERN = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")


class RiskLevel(str, Enum):
    """工具风险等级；HIGH/CRITICAL 需要显式审批。"""

    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"
    CRITICAL = "CRITICAL"

    @property
    def order(self) -> int:
        """风险等级的数值化排序（LOW=0, MEDIUM=1, HIGH=2, CRITICAL=3）。

        返回:
            整数权重，用于比较两个等级的高低。
        """
        return {"LOW": 0, "MEDIUM": 1, "HIGH": 2, "CRITICAL": 3}[self.value]

    @property
    def requires_approval(self) -> bool:
        """是否需要显式审批。

        返回:
            HIGH / CRITICAL 返回 True；LOW / MEDIUM 返回 False（直接执行）。
        """
        # 阈值 2 对应 HIGH，调整此处即可改变“需审批”的门槛
        return self.order >= 2


class ToolReleaseStatus(str, Enum):
    """工具的发布状态：决定它能否被新的快照选中。

    与 enabled 的区别（两者不可互相代替）：
        enabled        —— 运维的紧急开关，“现在别用它”，可随时恢复
        release_status —— 版本生命周期，RETIRED 表示“不再对外开放”，不可逆
    """

    ACTIVE = "active"
    DEPRECATED = "deprecated"  # 仍可钉版，但构建快照时告警，推动调用方迁移
    RETIRED = "retired"  # 不再进入新快照


# 本地工具默认来源类型；外部来源适配层可自定义 kind（如 "mcp"），内核不枚举来源种类
LOCAL_SOURCE_KIND = "local"


@dataclass(frozen=True)
class ToolSource:
    """工具来源元数据（Registry/Runtime 内部可见，永不下发给模型）。

    作用:
        - 审计与日志归因：回答“这次调用走的是本地工具还是哪个外部来源”；
        - 外部工具调用时还原远端工具名（original_name）；
        - 名称冲突校验：不同来源不允许占用同一个工具名。

    kind 是自由字符串（本地为 ``local``，外部适配层自定义，如 ``mcp``），
    让内核保持来源无关：来源专属的必填项校验由各自适配层负责。
    """

    kind: str = LOCAL_SOURCE_KIND
    server_id: str = ""
    original_name: str = ""
    transport: str = ""

    @property
    def label(self) -> str:
        """人类可读来源标签：无 server_id 时为 kind，否则为 ``<kind>:<server_id>``。"""
        if self.server_id:
            return f"{self.kind}:{self.server_id}"
        return self.kind

    def to_describe_dict(self) -> dict[str, Any]:
        """转成 CLI/describe() 展示用的纯 dict（不含任何实现引用）。"""
        payload: dict[str, Any] = {"kind": self.kind}
        # 仅当带有外部来源定位信息时才附带这三个字段，本地工具保持最简形状
        if self.server_id or self.original_name or self.transport:
            payload.update(
                {
                    "server_id": self.server_id,
                    "original_name": self.original_name,
                    "transport": self.transport,
                }
            )
        return payload


class SchemaMode(str, Enum):
    """参数契约来源与校验方式。

    PYDANTIC    —— 本地工具：schema 由 Handler.ArgsModel 派生，pydantic 校验
    JSON_SCHEMA —— 外部来源工具（如 MCP）：schema 来自外部 JSON Schema，按 JSON Schema 校验
    """

    PYDANTIC = "pydantic"
    JSON_SCHEMA = "json_schema"


@runtime_checkable
class Handler(Protocol):
    """工具实现的统一契约。

    - name / ArgsModel 为类属性，由 Registry 校验与 schema 生成使用
    - handle 必须是 async；阻塞型实现请在内部用 asyncio.to_thread 包装，否则超时无效
    - 参数已由 Runtime 按 schema_mode 校验通过（本地为 pydantic 实例，外部为 dict），
      禁止再信任 arguments_json 原文
    """

    name: str
    ArgsModel: type

    async def handle(self, args: Any, ctx: "ToolContextLike") -> Any:
        """执行工具的真实逻辑（由 runtime 统一调用，模型永远接触不到）。

        参数:
            args: 已通过 Runtime 校验的参数（本地工具为 ArgsModel 实例，外部来源工具为 dict）。
            ctx:  调用上下文，提供 trace_id、权限、预算等信息。

        返回:
            任意可 JSON 序列化的结果；Runtime 会再包一层 ok/data/error 信封。
        """
        ...


class ToolContextLike(Protocol):
    """弱化类型协议，避免 L1 反向依赖 L2 的 context 实现。"""

    trace_id: str
    session_id: str
    user_id: str
    tenant_id: str
    role: str
    profile_name: str
    permissions: frozenset[str]
    approvals: frozenset[str]
    allow_high_risk: bool


def canonical_json(payload: Any) -> str:
    """生成“稳定”的 JSON 字符串，用于计算签名哈希。

    参数:
        payload: 任意可序列化对象（通常是工具的 parameters schema）。

    返回:
        键排序、无空格、保留中文的 JSON 文本。键顺序固定后，同样的 schema
        才能得到同样的 sha256，Snapshot 的 snapshot_id 才能可复现。
    """
    # sort_keys 保证字典顺序不影响哈希；separators 去掉多余空白
    return json.dumps(jsonable(payload), ensure_ascii=False, sort_keys=True, separators=(",", ":"))


@dataclass(frozen=True)
class ToolSchema:
    """模型可见的工具契约。不包含任何实现细节。"""

    name: str
    description: str
    parameters: Mapping[str, Any]

    def to_llm_tool(self) -> dict[str, Any]:
        """转换为 OpenAI / DeepSeek 的 function calling 工具声明。

        返回:
            ``{"type": "function", "function": {name, description, parameters}}``。
            这是全项目唯一面向模型的 schema 出口，不包含 handler、风险等级、权限等内部信息。
        """
        # 只取契约字段；jsonable 保证长出去的 dict 里没有不可序列化对象
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": jsonable(dict(self.parameters)),
            },
        }

    def signature(self) -> str:
        """计算参数契约的指纹（sha256 of canonical parameters）。

        返回:
            十六进制哈希串；参数 schema 一变，指纹就变，Runtime 据此判定 SCHEMA_MISMATCH。
        """
        return hashlib.sha256(canonical_json(self.parameters).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class ToolDefinition:
    """Registry 内部持有的完整工具定义（含实现引用，永不下发给模型）。"""

    schema: ToolSchema
    handler: Handler
    risk_level: RiskLevel = RiskLevel.LOW
    required_permissions: frozenset[str] = frozenset()
    timeout_s: float = 10.0
    # 版本号：与 name 一起构成注册表唯一键，是“多版本共存 + 钉版灰度”的载体。
    # 它只用于选择实现，绝不进入下发给模型的 schema。
    version: str = "1"
    tags: tuple[str, ...] = ()
    # ---- 以下三项是内部元数据：进入 Registry 元数据/日志，绝不进入 public_tools() ----
    # 来源：本地 Handler 还是外部来源工具（决定日志归因与冲突校验）
    source: ToolSource = field(default_factory=ToolSource)
    # 定义有效期（秒）；None 表示永不过期（本地工具默认）。到期后不再进入新快照
    ttl_s: float | None = None
    # 契约与校验方式：本地 pydantic 或外部 JSON Schema
    schema_mode: SchemaMode = SchemaMode.PYDANTIC

    @property
    def name(self) -> str:
        """工具名（等价于 schema.name），便于 Registry/Runtime 直接取用。"""
        return self.schema.name

    def signature(self) -> str:
        """参数契约指纹，委托给 ToolSchema；用于快照漂移检测。"""
        return self.schema.signature()


@dataclass(frozen=True)
class ToolEntry:
    """Snapshot 内的不可变项：只有契约 + 签名 + 钉住的版本，没有 handler。

    version 必须随快照一起交给 Runtime：否则“模型看到 A 版、执行 B 版”
    就无法在结构上被排除，只能靠开发者自觉。
    """

    name: str
    version: str
    description: str
    parameters: Mapping[str, Any]
    risk_level: RiskLevel
    signature_hash: str

    def to_llm_tool(self) -> dict[str, Any]:
        """把快照项还原成下发给模型的标准工具声明。

        返回:
            与 ToolSchema.to_llm_tool() 结构一致的 dict；注意这里重新组包而没有
            直接引用 ToolDefinition，正是为了避免把 handler 带出去。
        """
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": jsonable(dict(self.parameters)),
            },
        }


@dataclass(frozen=True)
class ToolSnapshot:
    """某一时刻的工具视图。模型看它，Runtime 用它复核，日志记录它的 id。

    tenant_id / profile_name 只用于归因与一致性复核，绝不进入 public_tools()。
    """

    snapshot_id: str
    created_at: str
    tenant_id: str = ""
    profile_name: str = ""
    entries: Mapping[str, ToolEntry] = field(default_factory=dict)

    def public_tools(self) -> list[dict[str, Any]]:
        """生成下发给 LLM 的 tools 数组（仅契约）。

        返回:
            按工具名排序的 function 声明列表；排序保证同一工具集的请求体稳定，
            便于缓存与调试对比。
        """
        return [entry.to_llm_tool() for _, entry in sorted(self.entries.items())]

    def get(self, name: str) -> ToolEntry | None:
        """按工具名取快照项。

        参数:
            name: 工具名，如 ``db_query``。

        返回:
            ToolEntry；不存在时返回 None（Runtime 据此判定“不在本轮快照中”）。
        """
        return self.entries.get(name)

    def names(self) -> list[str]:
        """返回排序后的工具名列表，用于日志与错误详情。"""
        return sorted(self.entries)

    def __len__(self) -> int:
        """返回快照内工具数量（len(snapshot)）。"""
        return len(self.entries)


@dataclass(frozen=True)
class ToolCall:
    """由 LLM tool_calls 转换而来；tool_call_id 原样保留。

    这里刻意不携带 version：版本只能由快照绑定决定，
    否则调用方（含被篡改的适配层）就能声称“我要用另一个版本”。
    """

    tool_call_id: str
    name: str
    # 字段名直接点明这是 JSON 文本，不是裸参数结构，避免下游误把 str 当 dict
    arguments_json: str
    snapshot_id: str = ""
    index: int = 0


@dataclass(frozen=True)
class ToolResultMessage:
    """Runtime 的统一输出；to_llm_message() 是唯一的回喂通道。"""

    tool_call_id: str
    name: str
    ok: bool
    content: Mapping[str, Any] | None = None
    error: ToolError | None = None
    risk_level: RiskLevel = RiskLevel.LOW
    duration_ms: float = 0.0
    snapshot_id: str = ""
    truncated: bool = False

    def payload(self) -> dict[str, Any]:
        """组装回喂给模型的统一载荷。

        返回:
            成功：``{"ok": true, "tool": ..., "data": ..., "truncated"?: true}``
            失败：``{"ok": false, "tool": ..., "error": {code, message, details, retryable}}``
            结构固定的好处是模型能稳定读懂“成功还是失败、失败原因是什么”。
        """
        base: dict[str, Any] = {"ok": self.ok, "tool": self.name}
        if self.ok:
            base["data"] = jsonable(self.content)
            if self.truncated:
                base["truncated"] = True
        else:
            # 理论上 ok=False 必带 error；这里做防御，避免带 error=None 时模型收到空错误
            base["error"] = self.error.to_dict() if self.error else {
                "code": "INTERNAL_ERROR",
                "message": "未知错误",
                "details": {},
                "retryable": False,
            }
        return base

    def content_json(self) -> str:
        """把 payload 序列化为字符串（role=tool 消息的 content）。

        返回:
            JSON 文本；若极端情况下仍无法序列化，返回一个 HANDLER_ERROR 形式的
            降级文本，而不是抛异常打断整轮对话。
        """
        text = try_json_dumps(self.payload())
        if text is None:
            # 降级：宁可丢内容，也不能让一次工具调用把整个 Agent 循环搞挂
            text = json.dumps(
                {"ok": False, "tool": self.name, "error": {"code": "HANDLER_ERROR", "message": "结果无法序列化为 JSON"}},
                ensure_ascii=False,
            )
        return text

    def to_llm_message(self) -> dict[str, str]:
        """转换为 OpenAI / DeepSeek 的 role=tool 消息（唯一的回喂通道）。

        返回:
            ``{"role": "tool", "tool_call_id": ..., "name": ..., "content": ...}``。
            tool_call_id 必须与上一轮 assistant.tool_calls[].id 完全一致，
            否则服务端会因“工具结果无法配对”返回 400。
        """
        return {
            "role": "tool",
            "tool_call_id": self.tool_call_id,
            "name": self.name,
            "content": self.content_json(),
        }


def utc_now_iso() -> str:
    """当前 UTC 时间的 ISO8601 字符串（秒级）。

    返回:
        如 ``2026-12-10T13:07:26+00:00``，用于快照的 created_at，保证跨机器可比。
    """
    return datetime.now(timezone.utc).isoformat(timespec="seconds")
