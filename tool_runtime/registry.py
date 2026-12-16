"""ToolRegistry：多版本工具目录、启停状态与能力面快照。

四个职责边界（对应设计中的不变量）：
    1. 注册期做契约校验（名字/版本合法、handler 自证、schema 与 pydantic 同源、超时为正），
       把明显错误挡在启动而不是等 API 400；
    2. 键是 ``(name, version)``：同名多版本共存，这是钉版灰度与秒级回滚的物理基础；
    3. 启停分两级：族级（name，作用于所有版本）与版本级（name@version）；
       发布状态 ACTIVE / DEPRECATED / RETIRED 决定版本能否被新快照选中；
    4. Snapshot 是“模型此刻看到的工具视图”，按 能力面 ∧ 启停 ∧ 权限 三重裁剪，
       默认拒绝：profile 里没有的工具，模型根本看不到。
"""

from __future__ import annotations

import hashlib
import logging
import re
import time
from dataclasses import dataclass
from typing import Any, Callable, Iterable

from pydantic import BaseModel

from .capability import CapabilityProfile
from .context import ToolContext
from .errors import ToolErrorCode, ToolExecutionError, jsonable
from .logging_utils import get_logger, log_event
from .models import (
    TOOL_NAME_PATTERN,
    Handler,
    RiskLevel,
    SchemaMode,
    ToolDefinition,
    ToolEntry,
    ToolReleaseStatus,
    ToolSchema,
    ToolSnapshot,
    ToolSource,
    ToolSourceKind,
    canonical_json,
    utc_now_iso,
)
from .tool_state import FamilyState, ToolStateStore, VersionState, version_key
from .validation import check_external_schema, schema_from_model

# 版本号约束：不解析语义化版本的优先级（本项目只认显式钉版），
# 只保证它可读、可入日志、可安全拼进 name@version 键。
VERSION_PATTERN = re.compile(r"^[0-9A-Za-z][0-9A-Za-z._-]{0,31}$")


@dataclass
class RegisteredTool:
    """注册表内部条目：不可变的 ToolDefinition + 可变的运行期状态。"""

    definition: ToolDefinition
    # 版本级启停：停用后不进入 Snapshot，Runtime 也会返回 TOOL_DISABLED
    enabled: bool = True
    # 停用原因（manual / circuit_breaker / cli_or_env），只用于排查与 CLI 展示
    disabled_reason: str = ""
    # 发布状态：RETIRED 的版本不会被新的快照选中
    release_status: ToolReleaseStatus = ToolReleaseStatus.ACTIVE
    # 运行期时间状态：TTL 到期后不再进入新快照，旧快照调用返回 TOOL_EXPIRED
    registered_at: float = 0.0
    expires_at: float | None = None

    @property
    def name(self) -> str:
        """工具名（族名）。"""
        return self.definition.name

    @property
    def version(self) -> str:
        """该条目的版本号。"""
        return self.definition.version

    @property
    def state_key(self) -> str:
        """持久化用的状态键，形如 ``name@version``。"""
        return version_key(self.name, self.version)


def build_definition(
    *,
    handler: Handler,
    description: str,
    risk_level: RiskLevel,
    required_permissions: Iterable[str] = (),
    timeout_s: float = 10.0,
    version: str = "1",
    tags: Iterable[str] = (),
    name: str | None = None,
    source: ToolSource | None = None,
    ttl_s: float | None = None,
) -> ToolDefinition:
    """工具定义工厂：schema 一律由 Handler.ArgsModel 派生，避免手写 schema 与实现漂移。

    参数:
        handler: 工具的实现对象，必须暴露 ``name`` 与 ``ArgsModel`` 两个属性。
        description: 面向模型的工具说明（非空，模型靠它判断何时调用）。
        risk_level: 风险等级，HIGH / CRITICAL 需要审批后才能执行。
        required_permissions: 调用所需权限集合，由 ToolPolicy 校验。
        timeout_s: 单次执行超时秒数，必须为正数。
        version: 工具版本号，与 name 共同构成注册表唯一键；不参与 schema 下发。
        tags: 分类标签，仅用于展示与检索，不参与鉴权。
        name: 显式指定工具名；传 None 时回退到 ``handler.name``。
        source: 工具来源元数据；本地工具可留空（默认 local）。
        ttl_s: 定义有效期（秒）；None 表示永不过期。到期后不再进入新快照。

    返回:
        组装好的不可变 ToolDefinition。

    异常:
        ValueError: handler 缺少 ArgsModel、版本号格式非法，或 ToolDefinition 校验失败。
    """
    # 工具名优先用显式传入的 name，其次用 handler 自证的名字
    tool_name = name or getattr(handler, "name", "")
    # ArgsModel 是 schema 的唯一来源：没有它就说明 handler 没按契约实现
    args_model: type[BaseModel] = getattr(handler, "ArgsModel", None)  # type: ignore[assignment]
    if args_model is None:
        raise ValueError(f"handler {handler!r} 缺少 ArgsModel")
    # 版本号是注册键的一部分，非法值会让 name@version 键与日志都不可读
    if not VERSION_PATTERN.match(str(version)):
        raise ValueError(f"非法版本号：{version!r}（需匹配 {VERSION_PATTERN.pattern}）")
    # 从 pydantic 模型反射出 JSON Schema，保证"文档"与"校验"永远同源
    schema = schema_from_model(tool_name, description, args_model)
    # 权限与标签统一转成不可变容器，避免外部持有后偷偷改掉
    return ToolDefinition(
        schema=schema,
        handler=handler,
        risk_level=risk_level,
        required_permissions=frozenset(required_permissions),
        timeout_s=timeout_s,
        version=str(version),
        tags=tuple(tags),
        source=source or ToolSource(),
        ttl_s=ttl_s,
        schema_mode=SchemaMode.PYDANTIC,
    )


def build_external_definition(
    *,
    handler: Handler,
    name: str,
    description: str,
    parameters: dict[str, Any],
    risk_level: RiskLevel,
    source: ToolSource,
    ttl_s: float,
    required_permissions: Iterable[str] = (),
    timeout_s: float = 10.0,
    version: str = "1",
    tags: Iterable[str] = (),
) -> ToolDefinition:
    """远端工具（MCP）定义工厂：schema 来自外部 JSON Schema，不由 pydantic 派生。

    参数:
        handler: 远端工具的实现代理（负责转发调用），必须暴露与 name 一致的 ``name``。
        name: 映射后的合法工具名（符合 TOOL_NAME_PATTERN）。
        description: 面向模型的说明（非空）。
        parameters: 已规范化的 JSON Schema（顶层必须是 object）。
        risk_level: 风险等级（由 Host 配置决定，绝不采信远端自报）。
        source: 来源元数据（必须标明 MCP server 与原始工具名）。
        ttl_s: 定义有效期（秒），必须为正数。
        required_permissions: 调用所需权限集合。
        timeout_s: 单次执行超时秒数。
        version: 工具版本号（通常由 schema 指纹派生）。
        tags: 分类标签。

    返回:
        组装好的不可变 ToolDefinition（schema_mode=JSON_SCHEMA）。

    异常:
        ValueError: 工具名非法、版本号非法或 schema 不是合法 JSON Schema。
    """
    # 外部工具不依赖 ArgsModel，但仍要求 handler 自证名字，便于 Registry 做一致性校验
    if not TOOL_NAME_PATTERN.match(name):
        raise ValueError(f"非法工具名：{name!r}（需匹配 {TOOL_NAME_PATTERN.pattern}）")
    if not VERSION_PATTERN.match(str(version)):
        raise ValueError(f"非法版本号：{version!r}（需匹配 {VERSION_PATTERN.pattern}）")
    if not isinstance(parameters, dict):
        raise ValueError(f"{name} 的 parameters 必须是 JSON Schema 对象（dict）")
    schema = ToolSchema(
        name=name,
        description=description,
        parameters=jsonable(dict(parameters)),
    )
    return ToolDefinition(
        schema=schema,
        handler=handler,
        risk_level=risk_level,
        required_permissions=frozenset(required_permissions),
        timeout_s=timeout_s,
        version=str(version),
        tags=tuple(tags),
        source=source,
        ttl_s=ttl_s,
        schema_mode=SchemaMode.JSON_SCHEMA,
    )


class ToolRegistry:
    """进程内多版本工具目录。Runtime 只通过它 + 快照解析工具，绝不直接接触 Handler。"""

    def __init__(
        self,
        logger: logging.Logger | None = None,
        state_store: ToolStateStore | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        """初始化注册表（纯内存，状态来源可选持久化）。

        参数:
            logger: 结构化日志 logger；传 None 时使用全局 tool_runtime logger。
            state_store: 启停/发布状态的持久化存储；传 None 表示状态只存内存
                （测试与纯演示场景），生产装配应传入，否则重启即丢失运维操作。
            clock: 单调时钟函数（秒），用于 TTL 过期判定；传 None 时用 time.monotonic。

        说明:
            注册表按单进程单事件循环使用，未加锁。
        """
        # 以 (name, version) 为键：这是多版本共存的最小充分表达
        self._registered_tools: dict[tuple[str, str], RegisteredTool] = {}
        # 族级状态：作用于同名下的所有版本，运维最常用的"整个工具下线"
        self._family_states: dict[str, FamilyState] = {}
        # 构造时先读出的版本状态；register() 时按 key 应用到具体条目
        self._pending_version_states: dict[str, VersionState] = {}
        self._state_store = state_store
        self._clock = clock or time.monotonic
        self.logger = logger or get_logger()
        if state_store is not None:
            self._family_states = state_store.load_families()
            self._pending_version_states = state_store.load_versions()

    # ---------- 注册 / 注销 ----------
    def register(self, definition: ToolDefinition) -> ToolDefinition:
        """注册一个工具版本；不合法的定义会被挡在注册期。

        参数:
            definition: 由 build_definition() 生成的工具定义。

        返回:
            原样返回传入的 definition，便于链式调用。

        异常:
            ValueError: 契约校验不通过，或 ``name@version`` 重复注册。
        """
        # 先校验契约再判重：非法定义不应占用注册键
        self._validate(definition)
        key = (definition.name, definition.version)
        if key in self._registered_tools:
            raise ValueError(f"工具重复注册：{definition.name}@{definition.version}")
        entry = RegisteredTool(definition=definition)
        # TTL 按注册时刻起算；ttl_s=None 表示永不过期（本地工具默认）
        now = self._clock()
        entry.registered_at = now
        entry.expires_at = now + definition.ttl_s if definition.ttl_s is not None else None
        # 把启动时读到的持久化状态应用到新注册的条目上（重启后运维操作不丢）
        pending = self._pending_version_states.pop(entry.state_key, None)
        if pending is not None:
            entry.enabled = pending.enabled
            entry.disabled_reason = pending.reason
            entry.release_status = pending.status
        self._registered_tools[key] = entry
        # 只记录元信息（名字/版本/风险/权限/超时），绝不记录 handler 与参数值
        log_event(
            self.logger,
            "tool.register",
            name=definition.name,
            version=definition.version,
            risk=definition.risk_level.value,
            permissions=sorted(definition.required_permissions),
            timeout_s=definition.timeout_s,
            release_status=entry.release_status.value,
            source_kind=definition.source.kind.value,
            server_id=definition.source.server_id or None,
            ttl_s=definition.ttl_s,
        )
        return definition

    def register_many(self, definitions: Iterable[ToolDefinition]) -> None:
        """批量注册（逐个走 register，因此第一个失败会中断整批）。

        参数:
            definitions: 工具定义的可迭代对象。

        异常:
            ValueError: 任一工具校验失败或重复；已注册成功的不回滚。
        """
        for definition in definitions:
            self.register(definition)

    def unregister(self, name: str, version: str) -> None:
        """彻底移除某个工具版本（区别于只改状态的 disable）。

        参数:
            name: 工具名。
            version: 版本号。

        异常:
            KeyError: 该版本不存在（注册表是纯内存结构，这里用 KeyError）。
        """
        key = (name, version)
        if key not in self._registered_tools:
            raise KeyError(f"工具不存在：{name}@{version}")
        del self._registered_tools[key]
        log_event(self.logger, "tool.unregister", name=name, version=version)

    def _validate(self, definition: ToolDefinition) -> None:
        """注册期契约校验：把明显错误挡在注册阶段，而不是等 API 400 或调用时才炸。

        参数:
            definition: 待校验的工具定义。

        异常:
            ValueError: 任一校验项不通过，错误信息会指出具体违规点。

        校验项:
            1. 工具名匹配 TOOL_NAME_PATTERN（function.name 不允许点号）。
            2. 版本号匹配 VERSION_PATTERN 且非空。
            3. handler.name 与 schema.name 完全一致，防止"名字与实现"错配。
            4. parameters.type 必须为 object。
            5. additionalProperties 必须为 false。
            6. timeout_s 为正数。
            7. description 非空。
        """
        name = definition.name
        # 1) 名字合法性：提前失败，避免真实请求时才被 API 拒绝
        if not TOOL_NAME_PATTERN.match(name):
            raise ValueError(f"非法工具名：{name!r}")
        # 2) 版本合法性：它是注册键的一半，非法会让状态键与日志都不可用
        if not VERSION_PATTERN.match(str(definition.version)):
            raise ValueError(f"{name} 的版本号非法：{definition.version!r}")
        # 3) 自证一致：handler 必须自己报出与 schema 相同的名字
        handler_name = getattr(definition.handler, "name", None)
        if handler_name != name:
            raise ValueError(f"handler.name({handler_name!r}) 与 schema.name({name!r}) 不一致")
        # 4)(5) 参数结构：顶层必须是 object；本地 pydantic 工具还禁止额外字段
        params = definition.schema.parameters
        if params.get("type") != "object":
            raise ValueError(f"{name} 的 parameters.type 必须是 object")
        if definition.schema_mode is SchemaMode.PYDANTIC:
            if params.get("additionalProperties") is not False:
                raise ValueError(f"{name} 的 parameters.additionalProperties 必须为 false")
        else:
            # 外部 JSON Schema（MCP）：不篡改其 additionalProperties 语义，但要求 schema 本身合法
            check_external_schema(params)
        # 6) 超时必须为正，否则 asyncio.wait_for 会立刻判超时
        if definition.timeout_s is None or definition.timeout_s <= 0:
            raise ValueError(f"{name} 的 timeout_s 必须为正数")
        # 7) 说明不能为空，否则模型无法判断该工具的用途
        if not definition.schema.description.strip():
            raise ValueError(f"{name} 缺少 description（模型需要它来决策是否调用）")
        # 8) TTL 若声明则必须为正数（None 表示永不过期）
        if definition.ttl_s is not None and definition.ttl_s <= 0:
            raise ValueError(f"{name} 的 ttl_s 必须为正数或 None")
        # 9) MCP 来源必须带齐 server_id 与原始工具名，否则无法归因也无法调用远端
        if definition.source.kind is ToolSourceKind.MCP and not (definition.source.server_id and definition.source.original_name):
            raise ValueError(f"{name} 标为 mcp 来源，但缺少 server_id/original_name")

    # ---------- 启停（两级：族 / 版本） ----------
    def disable(self, name: str, version: str | None = None, reason: str = "manual") -> None:
        """停用工具：version 为 None 时停用整个工具族（所有版本）。

        参数:
            name: 工具名。
            version: 版本号；None 表示“整个工具一起停”，这是运维最常用的粒度。
            reason: 停用原因，会写进状态并落日志。

        异常:
            ToolExecutionError(TOOL_NOT_FOUND): 工具族或该版本未注册。

        效果:
            从下一次 build_snapshot() 起，该工具不再出现在模型可见视图；
            即使模型从旧快照拿到名字，Runtime 也会返回 TOOL_DISABLED。
        """
        if version is None:
            self._require_family(name)
            self._family_states[name] = FamilyState(enabled=False, reason=reason)
            self._persist()
            log_event(self.logger, "tool.disable", name=name, scope="family", reason=reason, level=logging.WARNING)
            return
        entry = self._require(name, version)
        entry.enabled = False
        entry.disabled_reason = reason
        self._persist()
        log_event(
            self.logger,
            "tool.disable",
            name=name,
            version=version,
            scope="version",
            reason=reason,
            level=logging.WARNING,
        )

    def enable(self, name: str, version: str | None = None) -> None:
        """重新启用工具（disable 的逆向操作，定义本身未被修改）。

        参数:
            name: 工具名。
            version: 版本号；None 表示恢复整个工具族。

        异常:
            ToolExecutionError(TOOL_NOT_FOUND): 工具族或该版本未注册。
        """
        if version is None:
            self._require_family(name)
            self._family_states[name] = FamilyState(enabled=True, reason="")
            self._persist()
            log_event(self.logger, "tool.enable", name=name, scope="family")
            return
        entry = self._require(name, version)
        entry.enabled = True
        # 启用后清空旧原因，避免 CLI 展示残留的停用说明
        entry.disabled_reason = ""
        self._persist()
        log_event(self.logger, "tool.enable", name=name, version=version, scope="version")

    def retire(self, name: str, version: str, reason: str = "manual") -> None:
        """把某个版本标记为退役：不再进入新快照，但仍保留定义用于在途调用。

        参数:
            name: 工具名。
            version: 版本号。
            reason: 退役原因，仅落日志。

        异常:
            ToolExecutionError(TOOL_NOT_FOUND): 该版本未注册。

        说明:
            退役与停用的区别：退役是“不再对外提供这个版本”，不可逆；
            停用是“现在先别用”，随时可恢复。两者都不删除定义。
        """
        entry = self._require(name, version)
        entry.release_status = ToolReleaseStatus.RETIRED
        self._persist()
        log_event(
            self.logger,
            "tool.retire",
            name=name,
            version=version,
            reason=reason,
            level=logging.WARNING,
        )

    def set_release_status(self, name: str, version: str, status: ToolReleaseStatus) -> None:
        """设置发布状态（ACTIVE / DEPRECATED / RETIRED），用于灰度推进与回滚。

        参数:
            name: 工具名。
            version: 版本号。
            status: 目标发布状态。

        异常:
            ToolExecutionError(TOOL_NOT_FOUND): 该版本未注册。
        """
        entry = self._require(name, version)
        entry.release_status = status
        self._persist()
        log_event(self.logger, "tool.release_status", name=name, version=version, status=status.value)

    def is_enabled(self, name: str, version: str | None = None) -> bool:
        """判断工具是否处于启用状态（族级与版本级都要满足）。

        参数:
            name: 工具名。
            version: 版本号；None 时只判断族级状态。

        返回:
            True 表示已注册且族级、版本级都启用；未注册一律 False。
        """
        family = self._family_states.get(name)
        if family is not None and not family.enabled:
            return False
        if version is None:
            return True
        entry = self._registered_tools.get((name, version))
        return bool(entry and entry.enabled)

    def family_enabled(self, name: str) -> bool:
        """判断整个工具族是否启用（不看版本级状态）。

        参数:
            name: 工具名。

        返回:
            True 表示族级未被停用（或该族没有任何状态记录）。
        """
        family = self._family_states.get(name)
        return True if family is None else family.enabled

    def disabled_reason(self, name: str, version: str | None = None) -> str:
        """读取停用原因，族级优先于版本级。

        参数:
            name: 工具名。
            version: 版本号；None 时只看族级原因。

        返回:
            停用原因字符串；未停用或未注册时返回空字符串。
        """
        family = self._family_states.get(name)
        if family is not None and not family.enabled:
            return family.reason or "family_disabled"
        if version is None:
            return ""
        entry = self._registered_tools.get((name, version))
        return entry.disabled_reason if entry else ""

    def release_status(self, name: str, version: str) -> ToolReleaseStatus | None:
        """读取某版本的发布状态。

        参数:
            name: 工具名。
            version: 版本号。

        返回:
            发布状态；该版本未注册时返回 None。
        """
        entry = self._registered_tools.get((name, version))
        return entry.release_status if entry else None

    # ---------- TTL ----------
    def now(self) -> float:
        """当前单调时钟读数（供 Host 等外部组件与注册表共用同一时间源）。"""
        return self._clock()

    def expires_at(self, name: str, version: str) -> float | None:
        """读取某版本的过期时刻（单调时钟秒）；未注册或不过期时返回 None。"""
        entry = self._registered_tools.get((name, version))
        return entry.expires_at if entry else None

    def is_expired(self, name: str, version: str) -> bool:
        """判断某版本是否已超过 TTL（未注册或 ttl=None 一律视为未过期）。"""
        entry = self._registered_tools.get((name, version))
        if entry is None or entry.expires_at is None:
            return False
        return self._clock() >= entry.expires_at

    def renew_ttl(self, name: str, version: str, ttl_s: float | None = None) -> float | None:
        """续期某版本的 TTL（刷新发现结果但契约未变时使用，不改变快照内容）。

        参数:
            name: 工具名。
            version: 版本号。
            ttl_s: 新的有效期；传 None 时沿用定义上的 ttl_s。

        返回:
            新的过期时刻（单调时钟秒）；若仍未设置 TTL 则返回 None。

        异常:
            ToolExecutionError(TOOL_NOT_FOUND): 该版本未注册。
            ValueError: ttl_s 不是正数。
        """
        entry = self._require(name, version)
        effective = ttl_s if ttl_s is not None else entry.definition.ttl_s
        if effective is not None and effective <= 0:
            raise ValueError(f"{name}@{version} 的 ttl_s 必须为正数")
        entry.expires_at = self._clock() + effective if effective is not None else None
        log_event(self.logger, "tool.ttl_renew", name=name, version=version, ttl_s=effective)
        return entry.expires_at

    # ---------- 查询 ----------
    def get(self, name: str, version: str) -> ToolDefinition | None:
        """按 (name, version) 获取工具定义（不存在返回 None，不抛异常）。

        参数:
            name: 工具名。
            version: 版本号（必填：多版本下“只给名字”无法唯一确定实现）。

        返回:
            ToolDefinition，或 None 表示未注册。注意：不判断启用状态。
        """
        entry = self._registered_tools.get((name, version))
        return entry.definition if entry else None

    def require(self, name: str, version: str) -> ToolDefinition:
        """按 (name, version) 获取工具定义（不存在则抛结构化错误）。

        参数:
            name: 工具名。
            version: 版本号。

        返回:
            ToolDefinition。

        异常:
            ToolExecutionError(TOOL_NOT_FOUND): 该版本未注册，details 带可用版本。
        """
        return self._require(name, version).definition

    def _require(self, name: str, version: str) -> RegisteredTool:
        """内部统一入口：拿到某版本的注册条目，不存在则抛 TOOL_NOT_FOUND。

        参数:
            name: 工具名。
            version: 版本号。

        返回:
            RegisteredTool（带启停与发布状态）。

        异常:
            ToolExecutionError(TOOL_NOT_FOUND): 该版本未注册。
        """
        entry = self._registered_tools.get((name, version))
        if entry is None:
            raise ToolExecutionError(
                ToolErrorCode.TOOL_NOT_FOUND,
                f"工具未注册：{name}@{version}",
                {"available_versions": self.versions(name)},
            )
        return entry

    def _require_family(self, name: str) -> None:
        """确认某个工具族至少有一个版本已注册。

        参数:
            name: 工具名。

        异常:
            ToolExecutionError(TOOL_NOT_FOUND): 整个工具族都不存在。
        """
        if not self.versions(name):
            raise ToolExecutionError(
                ToolErrorCode.TOOL_NOT_FOUND,
                f"工具族未注册：{name}",
                {"available_tools": self.names()},
            )

    def names(self) -> list[str]:
        """列出全部工具族名（去重、含已停用，已排序）。"""
        return sorted({name for name, _ in self._registered_tools})

    def versions(self, name: str) -> list[str]:
        """列出某工具族下已注册的所有版本（已排序）。

        参数:
            name: 工具名。

        返回:
            版本字符串列表；工具族不存在时返回空列表。
        """
        return sorted(version for tool_name, version in self._registered_tools if tool_name == name)

    def registered_keys(self) -> list[tuple[str, str]]:
        """列出全部 (name, version) 注册键（已排序），便于装配期校验与测试断言。"""
        return sorted(self._registered_tools)

    def definitions(self) -> list[ToolDefinition]:
        """按 (name, version) 排序返回全部定义（含已停用/已退役）。"""
        return [entry.definition for _, entry in sorted(self._registered_tools.items())]

    def __len__(self) -> int:
        """已注册的版本数量（含已停用、已退役）。"""
        return len(self._registered_tools)

    def __contains__(self, name: object) -> bool:
        """支持 ``name in registry``：判断工具族是否存在（不看版本）。"""
        return isinstance(name, str) and bool(self.versions(name))

    def has_version(self, name: str, version: str) -> bool:
        """判断某个具体版本是否已注册。

        参数:
            name: 工具名。
            version: 版本号。

        返回:
            True 表示该组合键存在。
        """
        return (name, version) in self._registered_tools

    # ---------- Snapshot ----------
    def build_snapshot(self, *, profile: CapabilityProfile, ctx: ToolContext) -> ToolSnapshot:
        """按能力面构建当前工具视图快照。

        参数:
            profile: 该调用者的能力面（工具名 -> 钉住的版本）。**白名单**：不在表里即不可见。
            ctx: 调用上下文，提供 tenant_id（进指纹）、role 与已授予权限（参与裁剪）。

        返回:
            ToolSnapshot，含 snapshot_id、tenant_id、profile_name 与 entries。

        说明:
            - 每次调用 LLM 前都要重建，这样子会话/下一轮能立刻看到能力面与启停变化；
            - 三重裁剪顺序：族级启停 → 版本存在且启用/未退役 → 权限。
              权限在快照期就裁剪掉，是为了避免“下发一个必然 PERMISSION_DENIED 的工具”
              （既浪费 token，也诱导模型反复试探）；执行期的权限检查仍保留作为 TOCTOU 兜底；
            - snapshot_id 覆盖 tenant / profile / 每个工具的版本与签名，
              因此“同 id”严格等价于“模型看到完全相同的视图”。
        """
        entries: dict[str, ToolEntry] = {}
        skipped: dict[str, list[str]] = {
            "family_disabled": [],
            "version_disabled": [],
            "retired": [],
            "expired": [],
            "missing_version": [],
            "missing_permission": [],
        }

        for name in profile.tool_names():
            version = str(profile.tools[name])
            # 1) 族级：运维“整个工具下线”必须压过 profile 的钉版
            family = self._family_states.get(name)
            if family is not None and not family.enabled:
                skipped["family_disabled"].append(f"{name}@{version}")
                continue
            # 2) 版本必须已注册：配置错版本号时只让该工具本轮不可见，而不是炸掉整轮
            entry = self._registered_tools.get((name, version))
            if entry is None:
                skipped["missing_version"].append(f"{name}@{version}")
                continue
            if not entry.enabled:
                skipped["version_disabled"].append(f"{name}@{version}")
                continue
            if entry.release_status is ToolReleaseStatus.RETIRED:
                skipped["retired"].append(f"{name}@{version}")
                continue
            # 过期默认不可见：避免模型拿着过期的远端契约做决策；刷新由 Host 在快照前完成
            if entry.expires_at is not None and self._clock() >= entry.expires_at:
                skipped["expired"].append(f"{name}@{version}")
                continue
            definition = entry.definition
            # 3) 权限：快照期裁剪，避免把必然失败的工具有效地下发出去
            missing = sorted(perm for perm in definition.required_permissions if not ctx.has_permission(perm))
            if missing:
                skipped["missing_permission"].append(f"{name}@{version}")
                log_event(
                    self.logger,
                    "snapshot.tool_hidden",
                    level=logging.WARNING,
                    name=name,
                    version=version,
                    tenant_id=ctx.tenant_id,
                    role=ctx.role,
                    profile=profile.name,
                    missing_permission_count=len(missing),
                )
                continue
            if entry.release_status is ToolReleaseStatus.DEPRECATED:
                log_event(
                    self.logger,
                    "snapshot.deprecated_tool",
                    level=logging.WARNING,
                    name=name,
                    version=version,
                    profile=profile.name,
                )
            entries[name] = ToolEntry(
                name=name,
                version=version,
                description=definition.schema.description,
                # 深拷贝成纯 JSON 结构，避免快照与注册表共享可变对象
                parameters=jsonable(dict(definition.schema.parameters)),
                risk_level=definition.risk_level,
                # 签名 hash 用于后续检测“模型看到的 schema”是否已变
                signature_hash=definition.signature(),
            )

        snapshot_id = self._snapshot_id(entries, tenant_id=ctx.tenant_id, profile_name=profile.name)
        snapshot = ToolSnapshot(
            snapshot_id=snapshot_id,
            created_at=utc_now_iso(),
            tenant_id=ctx.tenant_id,
            profile_name=profile.name,
            entries=entries,
        )
        log_event(
            self.logger,
            "snapshot.build",
            snapshot_id=snapshot_id,
            tenant_id=ctx.tenant_id,
            role=ctx.role,
            profile=profile.name,
            tools=snapshot.names(),
            skipped={key: value for key, value in skipped.items() if value},
            empty=not entries,
            level=logging.WARNING if not entries else logging.INFO,
        )
        return snapshot

    @staticmethod
    def _snapshot_id(
        entries: dict[str, ToolEntry],
        *,
        tenant_id: str,
        profile_name: str,
    ) -> str:
        """由快照内容计算稳定指纹（同内容 => 同 id）。

        参数:
            entries: 快照条目，key 为工具名。
            tenant_id: 租户标识（不同租户即不同视图，必须进指纹）。
            profile_name: 能力面名称。

        返回:
            ``snap-<sha256 前 12 位>`` 形式的字符串。

        说明:
            材料必须包含 tenant / profile / version：
            否则“换了租户”或“换了版本但参数没变”会得到同一个 id，日志无法归因。
        """
        material = {
            "tenant": tenant_id,
            "profile": profile_name,
            "tools": [
                (name, entry.version, entry.signature_hash, entry.risk_level.value)
                for name, entry in sorted(entries.items())
            ],
        }
        digest = hashlib.sha256(canonical_json(material).encode("utf-8")).hexdigest()
        return f"snap-{digest[:12]}"

    # ---------- 状态持久化 ----------
    def _persist(self) -> None:
        """把当前启停/发布状态全量写回存储（未配置 store 时是空操作）。"""
        if self._state_store is None:
            return
        versions = {
            entry.state_key: VersionState(
                enabled=entry.enabled,
                reason=entry.disabled_reason,
                status=entry.release_status,
            )
            for entry in self._registered_tools.values()
        }
        self._state_store.write(self._family_states, versions)

    # ---------- 展示 ----------
    def describe(self) -> list[dict[str, Any]]:
        """供 CLI / API 展示的元信息表格（不含 handler，因此可安全输出）。

        返回:
            dict 列表，每项包含 name / version / description / risk / permissions /
            timeout_s / enabled / family_enabled / disabled_reason / release_status /
            tags / schema，按 (name, version) 排序。
        """
        rows: list[dict[str, Any]] = []
        for _, entry in sorted(self._registered_tools.items()):
            definition = entry.definition
            rows.append(
                {
                    "name": definition.name,
                    "version": definition.version,
                    "description": definition.schema.description,
                    "risk": definition.risk_level.value,
                    "permissions": sorted(definition.required_permissions),
                    "timeout_s": definition.timeout_s,
                    "enabled": entry.enabled,
                    "family_enabled": self.family_enabled(definition.name),
                    "disabled_reason": self.disabled_reason(definition.name, definition.version),
                    "release_status": entry.release_status.value,
                    "tags": list(definition.tags),
                    "source": definition.source.to_describe_dict(),
                    "ttl_s": definition.ttl_s,
                    "expired": self.is_expired(definition.name, definition.version),
                    "schema_mode": definition.schema_mode.value,
                    "schema": jsonable(dict(definition.schema.parameters)),
                }
            )
        return rows
