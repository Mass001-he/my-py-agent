"""ToolCatalog：工具目录治理与能力面合并（来源无关的内核组件）。

职责（把原先散落在来源适配层里的目录治理收敛到一处）:
    1. 能力面单一所有者：基础能力面（base_profiles）+ 各来源注入的 overlay，
       统一负责合并、未知能力面校验与钉版冲突校验；
    2. 版本治理：判断既有版本是否可复用、为外部工具分配确定性版本号、退役旧版本；
    3. 刷新协调：持有已注册的 ToolRefresher（如 MCPHost、自定义来源），
       在快照前统一 ensure_fresh、在关闭时统一 aclose。

边界:
    本模块不直接执行工具、不做 IO、不认识任何具体外部协议；
    overlay 只影响「能力面钉版」，注册与执行仍分别归 Registry 与 ToolRuntime。
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Mapping

from .capability import CapabilityProfile
from .errors import preview
from .logging_utils import get_logger, log_event
from .models import ToolDefinition, ToolReleaseStatus, ToolSource
from .registry import ToolRegistry
from .sources import ToolRefresher

# 版本号冲突时的退避后缀上限（正常不会触发；防御 schema 指纹前缀碰撞）
MAX_VERSION_ALLOCATION_ATTEMPTS = 100


class ToolCatalogError(ValueError):
    """工具目录治理错误（能力面合并失败、钉版冲突、版本分配失败等）。"""


class ToolCatalog:
    """工具目录与能力面治理中心：overlay 合并、版本治理、刷新协调。"""

    def __init__(
        self,
        registry: ToolRegistry,
        base_profiles: Mapping[str, CapabilityProfile] | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        """注入依赖并初始化空 overlay。

        参数:
            registry: 目标工具注册表（与 Runtime 共用同一份目录）。
            base_profiles: 基础能力面目录（如 tools.DEFAULT_PROFILES）；可留空后续合并时再传。
            logger: 结构化日志 logger；传 None 时使用全局 tool_runtime logger。
        """
        self.registry = registry
        # 复制一份基础能力面映射，避免外部后续修改影响目录行为
        self._base_profiles: dict[str, CapabilityProfile] = dict(base_profiles or {})
        # 来源注入的能力面钉版：profile 名 -> {工具名: 版本}
        self._overlays: dict[str, dict[str, str]] = {}
        # 已登记的刷新器（如 MCPHost），按登记顺序依次刷新/关闭
        self._refreshers: list[ToolRefresher] = []
        self.logger = logger or get_logger()

    # ------------------------------------------------------------------ overlay 治理
    @property
    def overlays(self) -> dict[str, dict[str, str]]:
        """返回当前能力面 overlay 的深拷贝（profile -> {工具名: 版本}），供排查与测试。"""
        return {profile: dict(pins) for profile, pins in self._overlays.items()}

    def pin(self, profile_name: str, tool_name: str, version: str) -> None:
        """把某个工具版本钉进指定能力面的 overlay。

        参数:
            profile_name: 目标能力面名称（合并时校验是否存在）。
            tool_name: 工具名。
            version: 钉住的版本号。
        """
        self._overlays.setdefault(profile_name, {})[tool_name] = version

    def unpin(self, tool_name: str, *, version: str | None = None) -> list[str]:
        """从 overlay 中移除某个工具（可按版本精确匹配），返回受影响的能力面名。

        参数:
            tool_name: 要移除的工具名。
            version: 仅移除钉住该版本的项；None 表示移除该工具在任何版本上的钉版。

        返回:
            被修改的能力面名称列表（已排序）；移除后为空的能力面会同步剪掉。
        """
        affected: list[str] = []
        # 遍历副本，允许循环中删除空能力面
        for profile_name in list(self._overlays):
            pins = self._overlays[profile_name]
            if tool_name not in pins:
                continue
            if version is not None and pins[tool_name] != version:
                continue
            del pins[tool_name]
            if not pins:
                del self._overlays[profile_name]
            affected.append(profile_name)
        return sorted(affected)

    def repin(self, tool_name: str, old_version: str, new_version: str) -> list[str]:
        """把 overlay 中钉在 old_version 的项切换到 new_version，返回受影响的能力面名。

        参数:
            tool_name: 工具名。
            old_version: 当前钉住的旧版本。
            new_version: 目标新版本。

        返回:
            被修改的能力面名称列表（已排序）。
        """
        affected: list[str] = []
        for profile_name, pins in self._overlays.items():
            if pins.get(tool_name) == old_version:
                pins[tool_name] = new_version
                affected.append(profile_name)
        return sorted(affected)

    # ------------------------------------------------------------------ 能力面合并
    def merge_profiles(
        self,
        base_profiles: Mapping[str, CapabilityProfile] | None = None,
    ) -> dict[str, CapabilityProfile]:
        """把 overlay 合并进基础能力面，返回新的能力面目录（不修改任何入参）。

        参数:
            base_profiles: 基础能力面映射；None 时使用构造时注入的基础能力面。

        返回:
            新的 dict[str, CapabilityProfile]：基础能力面 + overlay 注入的工具钉版。

        异常:
            ToolCatalogError: overlay 指向不存在的能力面，或与基础定义钉版冲突。
        """
        bases = self._base_profiles if base_profiles is None else base_profiles
        unknown = sorted(set(self._overlays) - set(bases))
        if unknown:
            raise ToolCatalogError(f"overlay 指向不存在的能力面：{', '.join(unknown)}")

        merged: dict[str, CapabilityProfile] = {}
        for name, profile in bases.items():
            pins = dict(profile.tools)
            for tool_name, version in self._overlays.get(name, {}).items():
                existing = pins.get(tool_name)
                if existing is not None and existing != version:
                    raise ToolCatalogError(
                        f"能力面 {name} 的工具 {tool_name} 同时被基础定义（{existing}）"
                        f"与来源注入（{version}）钉版，出现冲突"
                    )
                pins[tool_name] = version
            merged[name] = CapabilityProfile(name=profile.name, tools=pins)
        return merged

    def profiles(self) -> dict[str, CapabilityProfile]:
        """返回合并后的全部能力面目录（基于构造时注入的基础能力面）。"""
        return self.merge_profiles()

    def profile(self, name: str) -> CapabilityProfile:
        """按名解析合并后的单个能力面（AgentLoop 每轮调用，pin/repin 即时生效）。

        参数:
            name: 能力面名称。

        返回:
            合并后的 CapabilityProfile。

        异常:
            ToolCatalogError: 能力面不存在（错误信息列出已配置名称）。
        """
        merged = self.profiles()
        profile = merged.get(name)
        if profile is None:
            available = ", ".join(sorted(merged)) or "(空)"
            raise ToolCatalogError(f"能力面未定义：{name!r}；已配置：{available}")
        return profile

    # ------------------------------------------------------------------ 刷新协调
    def add_refresher(self, refresher: ToolRefresher) -> None:
        """登记一个刷新器（重复登记同一实例会被忽略）。

        参数:
            refresher: 实现 ToolRefresher 的外部来源对象（如 MCPHost）。
        """
        if refresher not in self._refreshers:
            self._refreshers.append(refresher)

    async def ensure_fresh(self) -> None:
        """依次刷新全部已登记的来源（单个来源失败不影响其它来源，不向循环抛异常）。"""
        for refresher in list(self._refreshers):
            try:
                await refresher.ensure_fresh()
            except asyncio.CancelledError:
                # 取消是外部主动终止，必须继续向上传播
                raise
            except Exception as exc:
                # 双保险：适配层内部已兜底，这里仍隔离单个来源的失败
                log_event(
                    self.logger,
                    "catalog.refresh_failed",
                    level=logging.WARNING,
                    error_type=type(exc).__name__,
                    error=preview(str(exc), 200),
                )

    async def aclose(self) -> None:
        """关闭全部已登记来源（仅对提供 aclose 的刷新器生效，单个失败不影响其它）。"""
        for refresher in list(self._refreshers):
            close = getattr(refresher, "aclose", None)
            if not callable(close):
                continue
            try:
                await close()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log_event(
                    self.logger,
                    "catalog.close_failed",
                    level=logging.WARNING,
                    error_type=type(exc).__name__,
                    error=preview(str(exc), 200),
                )

    # ------------------------------------------------------------------ 版本治理
    def is_reusable_version(
        self,
        name: str,
        version: str,
        *,
        source: ToolSource,
        signature: str,
    ) -> bool:
        """判断 (name, version) 是否可视为“同源同签名且仍可用”的既有版本。

        参数:
            name: 工具名。
            version: 版本号。
            source: 候选定义的来源元数据（必须完全一致才算同源）。
            signature: 候选定义的参数契约指纹。

        返回:
            True 表示该版本已注册、来源与契约一致且未退役，可直接复用（仅续期 TTL）。
        """
        definition = self.registry.get(name, version)
        if definition is None:
            return False
        if definition.source != source:
            return False
        if definition.signature() != signature:
            return False
        return self.registry.release_status(name, version) is not ToolReleaseStatus.RETIRED

    def allocate_version(
        self,
        name: str,
        base_version: str,
        *,
        source: ToolSource,
        signature: str,
        max_attempts: int = MAX_VERSION_ALLOCATION_ATTEMPTS,
    ) -> str:
        """为工具分配版本号：优先用基础版本，占用冲突时追加退避后缀。

        参数:
            name: 工具名。
            base_version: 首选版本号（通常由 schema 指纹派生）。
            source: 候选定义的来源元数据。
            signature: 候选定义的参数契约指纹。
            max_attempts: 最大尝试次数（防御性上限）。

        返回:
            可用或可复用的版本号。

        异常:
            ToolCatalogError: 多次退避后仍无法分配（几乎不可能，属防御）。
        """
        candidate = base_version
        for attempt in range(max_attempts):
            if not self.registry.has_version(name, candidate):
                return candidate
            if self.is_reusable_version(name, candidate, source=source, signature=signature):
                return candidate
            # 已被其它来源/契约/已退役版本占用：追加确定性退避后缀再试
            candidate = f"{base_version}-{attempt + 1}"
        raise ToolCatalogError(
            f"工具 {name} 无法分配版本号（base={base_version}，尝试 {max_attempts} 次）"
        )

    def retire(self, name: str, version: str, reason: str) -> None:
        """退役某工具版本（委托 Registry，统一版本生命周期出口）。

        参数:
            name: 工具名。
            version: 版本号。
            reason: 退役原因，仅落日志。
        """
        self.registry.retire(name, version, reason=reason)
