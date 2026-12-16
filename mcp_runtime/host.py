"""MCPHost：MCP 接入的宿主编排层。

职责（对应 MCP 三概念中的 Host / Client / Server）:
    - Host（本类）：按配置创建并持有一个 server 一条连接（Client），
      负责 initialize → tools/list 发现、白名单过滤、名称映射、schema 规范化与限制、
      统一注册进 ToolRegistry（标注 source 与 ttl）、能力面 overlay 合并、TTL 刷新与关闭；
    - Client（MCPClientProtocol）：只负责单条连接的协议细节，可替换为真实 SDK 适配器；
    - Server（外部进程/HTTP 服务）：其工具清单、描述与 inputSchema 一律视为不可信输入。

关键不变量:
    1. MCP 工具必须经 Registry → Snapshot → Runtime 执行，不存在旁路；
    2. 风险等级、权限、超时、TTL 全部由宿主配置决定，绝不采信 server 自报；
    3. include_tools 默认空 = 不暴露任何工具（默认拒绝）；
    4. profile 注入走 overlay（不修改基础能力面定义），构建快照前由 ensure_fresh 刷新，
       刷新时 schema 变化必须“新版本注册 + 旧版本退役”，由 on_schema_change 决定是否重钉版；
    5. 刷新失败不续期：工具保持过期状态（快照不可见），下轮再重试，不静默使用过期契约。

注意:
    本模块按单事件循环使用，未加锁；确保 ensure_fresh 单飞（同一 server 同时只有一个刷新任务）。
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any, Callable, Mapping

from tool_runtime.capability import CapabilityProfile
from tool_runtime.errors import preview
from tool_runtime.logging_utils import get_logger, log_event
from tool_runtime.models import ToolDefinition, ToolReleaseStatus, ToolSource, ToolSourceKind
from tool_runtime.registry import ToolRegistry, build_external_definition

from .config import MCPConfig, MCPServerConfig
from .handler import MCPToolHandler
from .naming import map_tool_name
from .protocol import MCPClientProtocol, MCPToolInfo
from .schema import MCPSchemaError, normalize_input_schema, schema_signature, version_from_signature

# 远端描述回喂模型的上限：防止恶意/超长描述挤占上下文
MAX_DESCRIPTION_CHARS = 1000
# 版本号冲突时的退避后缀上限（正常不会触发；防御 schema 指纹前缀碰撞）
MAX_VERSION_ALLOCATION_ATTEMPTS = 100

ClientFactory = Callable[[MCPServerConfig], MCPClientProtocol]


class MCPHostError(RuntimeError):
    """MCP 宿主级错误（启动失败、名称冲突、profile 合并失败等）。"""


@dataclass(frozen=True)
class _ToolRecord:
    """Host 对某个已注册 MCP 工具版本的追踪记录。"""

    name: str
    remote_name: str
    version: str
    signature: str


@dataclass(frozen=True)
class _PreparedTool:
    """通过纯校验（过滤/映射/schema/冲突）待落地的工具（尚未改动注册表）。"""

    mapped_name: str
    remote_name: str
    info: MCPToolInfo
    parameters: dict[str, Any]
    signature: str
    description: str


class MCPHost:
    """MCP 宿主：发现远端工具并统一注册进 ToolRegistry，负责刷新与生命周期。"""

    def __init__(
        self,
        registry: ToolRegistry,
        config: MCPConfig,
        client_factory: ClientFactory,
        logger: logging.Logger | None = None,
    ) -> None:
        """注入依赖（全部构造注入，便于测试用 FakeMCPClient 替换真实传输）。

        参数:
            registry: 目标工具注册表（MCP 工具与本地工具共用同一目录与执行通道）。
            config: MCP server 配置集合（已通过 load_mcp_config 校验）。
            client_factory: 按 server 配置创建 MCP 客户端的工厂函数。
            logger: 结构化日志 logger；None 时使用全局 tool_runtime logger。
        """
        self.registry = registry
        self.config = config
        self.client_factory = client_factory
        self.logger = logger or get_logger()

        # 已成功连接的 server：id -> client（生命周期由 Host 持有）
        self._clients: dict[str, MCPClientProtocol] = {}
        # 启用且连接成功的 server 配置：id -> 配置
        self._server_configs: dict[str, MCPServerConfig] = {}
        # 每个 server 当前生效的工具记录：server_id -> {映射名: 记录}
        self._tools: dict[str, dict[str, _ToolRecord]] = {}
        # 能力面 overlay：profile 名 -> {映射名: 版本}；与基础能力面在 build_profiles 合并
        self._overlays: dict[str, dict[str, str]] = {}
        # 单飞刷新任务：server_id -> asyncio.Task
        self._refresh_tasks: dict[str, asyncio.Task[None]] = {}
        # server 级 TTL 到期时刻（与 Registry 共用同一时钟），到期后 ensure_fresh 才刷新
        self._server_expires_at: dict[str, float] = {}
        self._started = False

    # ------------------------------------------------------------------ 生命周期
    @property
    def is_started(self) -> bool:
        """Host 是否已完成启动（成功连接并注册）。"""
        return self._started

    async def __aenter__(self) -> "MCPHost":
        """异步上下文入口：启动 Host。"""
        await self.start()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        """异步上下文出口：关闭全部连接与刷新任务。"""
        await self.aclose()

    async def start(self) -> None:
        """连接全部启用的 server、发现并注册工具。

        异常:
            MCPHostError: fail_policy=fail_fast 的 server 连接失败，或工具名冲突/注册失败。
                启动失败时会关闭已建立的连接，避免资源泄漏。

        说明:
            fail_policy=skip 的 server 连接/发现失败时仅告警并跳过，不影响其它 server；
            单个工具的 inputSchema 非法只拒绝该工具并告警，不中断同 server 其它工具。
        """
        if self._started:
            return
        try:
            for cfg in self.config.servers:
                if not cfg.enabled:
                    continue
                await self._connect_and_discover(cfg)
            self._started = True
        except BaseException:
            # fail_fast 或冲突等装配错误：不留下半开的连接
            await self.aclose()
            raise

    async def aclose(self) -> None:
        """取消刷新任务并关闭全部客户端连接（幂等）。"""
        tasks = list(self._refresh_tasks.values())
        self._refresh_tasks.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            # return_exceptions=True：被取消任务的 CancelledError 不作为异常抛出
            await asyncio.gather(*tasks, return_exceptions=True)
        clients = list(self._clients.values())
        self._clients.clear()
        for client in clients:
            await _safe_close(client)
        self._started = False

    async def _connect_and_discover(self, cfg: MCPServerConfig) -> None:
        """连接单个 server 并完成首次发现与注册。

        参数:
            cfg: server 配置（enabled=True）。

        异常:
            MCPHostError: fail_fast 下连接/发现失败，或注册阶段名冲突。
        """
        client = self.client_factory(cfg)
        try:
            await client.initialize()
            infos = await client.list_tools()
        except asyncio.CancelledError:
            await _safe_close(client)
            raise
        except Exception as exc:
            await _safe_close(client)
            log_event(
                self.logger,
                "mcp.connect_failed",
                level=logging.ERROR if cfg.fail_policy == "fail_fast" else logging.WARNING,
                server_id=cfg.id,
                transport=cfg.transport,
                fail_policy=cfg.fail_policy,
                error_type=type(exc).__name__,
                error=preview(str(exc), 200),
            )
            if cfg.fail_policy == "skip":
                return
            raise MCPHostError(f"MCP server {cfg.id} 连接/发现失败：{exc}") from exc

        try:
            self._apply_tool_list(cfg, client, infos, initial=True)
        except BaseException:
            # 注册阶段失败（名冲突/注册校验失败）：关闭该连接后向上传播
            await _safe_close(client)
            raise

        self._clients[cfg.id] = client
        self._server_configs[cfg.id] = cfg
        self._server_expires_at[cfg.id] = self.registry.now() + cfg.ttl_s
        log_event(
            self.logger,
            "mcp.server_started",
            server_id=cfg.id,
            transport=cfg.transport,
            tools=len(self._tools.get(cfg.id, {})),
            ttl_s=cfg.ttl_s,
        )

    # ------------------------------------------------------------------ TTL 刷新
    async def ensure_fresh(self) -> None:
        """刷新到期的 server（AgentLoop 在每轮构建快照前调用）。

        说明:
            - 仅刷新 server 级 TTL 已到期的连接；未到期时零开销直接返回；
            - 单飞：同一 server 已有在途刷新任务时直接复用，避免并发重复 list_tools；
            - 单个 server 刷新失败只告警并保持过期状态，绝不打断 Agent 循环。
        """
        if not self._started:
            return
        now = self.registry.now()
        due = [
            server_id
            for server_id in list(self._clients)
            if self._server_expires_at.get(server_id, 0.0) <= now
        ]
        for server_id in due:
            task = self._refresh_tasks.get(server_id)
            if task is None or task.done():
                task = asyncio.create_task(self._refresh_server(server_id))
                self._refresh_tasks[server_id] = task
            try:
                await task
            except asyncio.CancelledError:
                raise
            except Exception:
                # _refresh_server 内部已兜底；这里双保险，刷新失败不影响主流程
                pass

    async def _refresh_server(self, server_id: str) -> None:
        """拉取某 server 最新工具清单并增量应用（失败不续期）。

        参数:
            server_id: 要刷新的 server id。
        """
        try:
            cfg = self._server_configs.get(server_id)
            client = self._clients.get(server_id)
            if cfg is None or client is None:
                return
            try:
                infos = await client.list_tools()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # 失败不续期：工具保持过期（快照不可见），下轮 ensure_fresh 再重试
                log_event(
                    self.logger,
                    "mcp.refresh_failed",
                    level=logging.WARNING,
                    server_id=server_id,
                    error_type=type(exc).__name__,
                    error=preview(str(exc), 200),
                )
                return
            try:
                self._apply_tool_list(cfg, client, infos, initial=False)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log_event(
                    self.logger,
                    "mcp.refresh_apply_failed",
                    level=logging.ERROR,
                    server_id=server_id,
                    error_type=type(exc).__name__,
                    error=preview(str(exc), 200),
                )
                return
            self._server_expires_at[server_id] = self.registry.now() + cfg.ttl_s
            log_event(
                self.logger,
                "mcp.refreshed",
                server_id=server_id,
                tools=len(self._tools.get(server_id, {})),
                ttl_s=cfg.ttl_s,
            )
        finally:
            # 仅清理自己这个任务（避免把后来者顶掉）
            current = asyncio.current_task()
            if self._refresh_tasks.get(server_id) is current:
                self._refresh_tasks.pop(server_id, None)

    # ------------------------------------------------------------------ 工具清单应用
    def _apply_tool_list(
        self,
        cfg: MCPServerConfig,
        client: MCPClientProtocol,
        infos: list[MCPToolInfo],
        *,
        initial: bool,
    ) -> None:
        """把一次 tools/list 结果增量应用到 Registry 与能力面 overlay。

        参数:
            cfg: 该 server 配置。
            client: 已连接的客户端（新注册的 Handler 持它作为调用通道）。
            infos: 远端返回的工具清单（不可信输入）。
            initial: 是否首次发现（决定新工具是否直接暴露给 configure 的 profile）。

        分两阶段:
            1. 纯校验阶段：过滤、映射、schema 规范化、冲突检测——不修改任何状态，
               任一致命错误（重名冲突）在落库前就抛出，避免半更新；
            2. 落地阶段：续期 / 新版本注册 / 旧版本退役 / overlay 调整。
        """
        # ---------- 阶段 1：纯校验 ----------
        filtered: list[str] = []
        selected: list[MCPToolInfo] = []
        for info in infos:
            remote_name = str(getattr(info, "name", "") or "").strip()
            if not remote_name:
                log_event(
                    self.logger,
                    "mcp.tool_rejected",
                    level=logging.WARNING,
                    server_id=cfg.id,
                    reason="empty_tool_name",
                )
                continue
            if not cfg.allows_tool(remote_name):
                filtered.append(remote_name)
                continue
            selected.append(info)
        if filtered:
            log_event(
                self.logger,
                "mcp.tools_filtered",
                server_id=cfg.id,
                filtered=sorted(filtered),
                filtered_count=len(filtered),
            )

        prepared: list[_PreparedTool] = []
        seen_mapped: dict[str, str] = {}
        for info in selected:
            remote_name = str(info.name).strip()
            mapped = map_tool_name(cfg.id, remote_name)
            if mapped in seen_mapped:
                raise MCPHostError(
                    f"MCP server {cfg.id} 的工具 {remote_name!r} 与 {seen_mapped[mapped]!r}"
                    f" 映射到相同名称 {mapped}"
                )
            seen_mapped[mapped] = remote_name
            try:
                parameters = normalize_input_schema(info.input_schema)
            except MCPSchemaError as exc:
                # 坏 schema 只拒绝该工具并告警，不中断同 server 其它工具；
                # 若该工具此前存在，会因不在新清单中走“消失”分支被退役
                log_event(
                    self.logger,
                    "mcp.tool_rejected",
                    level=logging.WARNING,
                    server_id=cfg.id,
                    tool=mapped,
                    remote_name=remote_name,
                    reason=str(exc),
                )
                continue
            try:
                self._check_name_conflict(cfg, mapped, remote_name)
            except MCPHostError as exc:
                log_event(self.logger, "mcp.name_conflict", level=logging.ERROR, server_id=cfg.id, tool=mapped, reason=str(exc))
                raise
            prepared.append(
                _PreparedTool(
                    mapped_name=mapped,
                    remote_name=remote_name,
                    info=info,
                    parameters=parameters,
                    signature=schema_signature(parameters),
                    description=_normalize_description(info, cfg.id),
                )
            )

        # ---------- 阶段 2：落地 ----------
        previous = dict(self._tools.get(cfg.id, {}))
        new_records: dict[str, _ToolRecord] = {}
        brand_new: list[str] = []

        for item in prepared:
            mapped = item.mapped_name
            existing_prev = previous.get(mapped)
            if (
                existing_prev is not None
                and existing_prev.signature == item.signature
                and self._is_reusable_version(cfg, mapped, existing_prev.version, item.remote_name, item.signature)
            ):
                # 契约未变：仅续期 TTL，不新增版本、不改快照内容
                self.registry.renew_ttl(mapped, existing_prev.version, cfg.ttl_s)
                new_records[mapped] = existing_prev
                continue

            version = self._allocate_version(item, cfg)
            if self.registry.has_version(mapped, version):
                # 同源同签名版本已存在（幂等刷新 / 复用）：仅续期
                self.registry.renew_ttl(mapped, version, cfg.ttl_s)
            else:
                self._register_tool(cfg, client, item, version)
            new_records[mapped] = _ToolRecord(
                name=mapped,
                remote_name=item.remote_name,
                version=version,
                signature=item.signature,
            )

            if existing_prev is None:
                brand_new.append(mapped)
            elif existing_prev.version != version:
                # schema 变化：旧版本退役（不再进入新快照），再按策略决定是否重新钉版
                self.registry.retire(mapped, existing_prev.version, reason="mcp_schema_changed")
                self._handle_schema_change(cfg, mapped, old=existing_prev.version, new=version)

        # 新工具暴露策略：首次发现直接按 expose_to_profiles 注入；
        # 运行期新增仅当 auto_expose_new_tools=True 才暴露（默认不自动扩张能力面）
        for mapped in brand_new:
            version = new_records[mapped].version
            if initial or cfg.auto_expose_new_tools:
                for profile_name in cfg.expose_to_profiles:
                    self._overlays.setdefault(profile_name, {})[mapped] = version
                    log_event(
                        self.logger,
                        "mcp.tool_exposed",
                        server_id=cfg.id,
                        tool=mapped,
                        version=version,
                        profile=profile_name,
                    )
            else:
                log_event(
                    self.logger,
                    "mcp.new_tool_unexposed",
                    server_id=cfg.id,
                    tool=mapped,
                    version=version,
                )

        # 远端已消失的工具：退役旧版本并从所有 overlay 移除
        for mapped, old in previous.items():
            if mapped in new_records:
                continue
            self.registry.retire(mapped, old.version, reason="mcp_tool_removed")
            for profile_name, pins in self._overlays.items():
                if pins.get(mapped) == old.version:
                    del pins[mapped]
                    log_event(
                        self.logger,
                        "mcp.tool_unexposed",
                        server_id=cfg.id,
                        tool=mapped,
                        version=old.version,
                        profile=profile_name,
                    )
            log_event(
                self.logger,
                "mcp.tool_removed",
                level=logging.WARNING,
                server_id=cfg.id,
                tool=mapped,
                version=old.version,
            )

        self._tools[cfg.id] = new_records

    def _check_name_conflict(self, cfg: MCPServerConfig, mapped: str, remote_name: str) -> None:
        """检查映射后的工具名是否已被其它来源占用。

        参数:
            cfg: 当前 server 配置。
            mapped: 映射后的本地工具名。
            remote_name: 远端工具原名。

        异常:
            MCPHostError: 注册表中同名版本来自本地工具、其它 server 或其它远端工具名。
        """
        for version in self.registry.versions(mapped):
            definition = self.registry.get(mapped, version)
            if definition is None:
                continue
            if not _same_source(definition, cfg.id, remote_name):
                raise MCPHostError(
                    f"MCP 工具名冲突：{mapped}（server={cfg.id}, tool={remote_name}）"
                    f" 已被 {definition.source.label}:{definition.source.original_name or '-'}@{version} 占用"
                )

    def _is_reusable_version(
        self,
        cfg: MCPServerConfig,
        mapped: str,
        version: str,
        remote_name: str,
        signature: str,
    ) -> bool:
        """判断 (name, version) 是否可视为“同源同签名且仍可用”的既有版本。"""
        definition = self.registry.get(mapped, version)
        if definition is None:
            return False
        if not _same_source(definition, cfg.id, remote_name):
            return False
        if definition.signature() != signature:
            return False
        return self.registry.release_status(mapped, version) is not ToolReleaseStatus.RETIRED

    def _allocate_version(self, item: _PreparedTool, cfg: MCPServerConfig) -> str:
        """为工具分配版本号：优先用 schema 指纹派生的确定性版本，冲突时追加退避后缀。

        参数:
            item: 待落地的工具（已含 signature）。
            cfg: 所属 server 配置。

        返回:
            可用且未退役可复用的版本号；若同源同签名版本已存在但已退役，则分配新版本。

        异常:
            MCPHostError: 多次退避后仍无法分配（几乎不可能，属防御）。
        """
        base = version_from_signature(item.parameters)
        candidate = base
        for attempt in range(MAX_VERSION_ALLOCATION_ATTEMPTS):
            if not self.registry.has_version(item.mapped_name, candidate):
                return candidate
            if self._is_reusable_version(cfg, item.mapped_name, candidate, item.remote_name, item.signature):
                return candidate
            candidate = f"{base}-{attempt + 1}"
        raise MCPHostError(
            f"MCP 工具 {item.mapped_name} 无法分配版本号（base={base}，尝试 {MAX_VERSION_ALLOCATION_ATTEMPTS} 次）"
        )

    def _register_tool(
        self,
        cfg: MCPServerConfig,
        client: MCPClientProtocol,
        item: _PreparedTool,
        version: str,
    ) -> None:
        """构造外部定义并注册为 MCP 工具（source/ttl/风险/权限全部来自宿主配置）。

        异常:
            MCPHostError: 注册期契约校验失败。
        """
        handler = MCPToolHandler(
            name=item.mapped_name,
            remote_name=item.remote_name,
            server_id=cfg.id,
            client=client,
        )
        definition = build_external_definition(
            handler=handler,
            name=item.mapped_name,
            description=item.description,
            parameters=item.parameters,
            risk_level=cfg.default_risk,
            source=ToolSource(
                kind=ToolSourceKind.MCP,
                server_id=cfg.id,
                original_name=item.remote_name,
                transport=cfg.transport,
            ),
            ttl_s=cfg.ttl_s,
            required_permissions=cfg.resolved_permissions(),
            timeout_s=cfg.timeout_s,
            version=version,
            tags=("mcp", cfg.id, cfg.transport),
        )
        try:
            self.registry.register(definition)
        except ValueError as exc:
            raise MCPHostError(f"注册 MCP 工具 {item.mapped_name}@{version} 失败：{exc}") from exc
        log_event(
            self.logger,
            "mcp.tool_registered",
            server_id=cfg.id,
            tool=item.mapped_name,
            remote_name=item.remote_name,
            version=version,
            risk=cfg.default_risk.value,
            ttl_s=cfg.ttl_s,
        )

    def _handle_schema_change(self, cfg: MCPServerConfig, mapped: str, *, old: str, new: str) -> None:
        """schema 变化后的钉版策略：repin 更新 overlay 钉到新版本；freeze 保持旧钉版并告警。"""
        if cfg.on_schema_change == "repin":
            for profile_name, pins in self._overlays.items():
                if pins.get(mapped) == old:
                    pins[mapped] = new
                    log_event(
                        self.logger,
                        "mcp.tool_repinned",
                        level=logging.WARNING,
                        server_id=cfg.id,
                        tool=mapped,
                        profile=profile_name,
                        old_version=old,
                        new_version=new,
                    )
            return
        frozen_profiles = sorted(p for p, pins in self._overlays.items() if pins.get(mapped) == old)
        log_event(
            self.logger,
            "mcp.tool_frozen",
            level=logging.WARNING,
            server_id=cfg.id,
            tool=mapped,
            old_version=old,
            new_version=new,
            profiles=frozen_profiles,
        )

    # ------------------------------------------------------------------ 能力面合并
    def profile_overlays(self) -> dict[str, dict[str, str]]:
        """返回当前能力面 overlay 的深拷贝（profile -> {映射工具名: 版本}），供排查与测试。"""
        return {profile: dict(pins) for profile, pins in self._overlays.items()}

    def build_profiles(self, base_profiles: Mapping[str, CapabilityProfile]) -> dict[str, CapabilityProfile]:
        """把 MCP 工具 overlay 合并进基础能力面，返回新的能力面目录（不修改入参）。

        参数:
            base_profiles: 基础能力面映射（如 tools.DEFAULT_PROFILES）。

        返回:
            新的 dict[str, CapabilityProfile]：基础能力面 + overlay 注入的工具钉版。

        异常:
            MCPHostError: overlay 指向不存在的基础能力面，或与基础定义钉版冲突。
        """
        unknown = sorted(set(self._overlays) - set(base_profiles))
        if unknown:
            raise MCPHostError(f"MCP expose_to_profiles 指向不存在的能力面：{', '.join(unknown)}")

        merged: dict[str, CapabilityProfile] = {}
        for name, profile in base_profiles.items():
            pins = dict(profile.tools)
            for tool_name, version in self._overlays.get(name, {}).items():
                existing = pins.get(tool_name)
                if existing is not None and existing != version:
                    raise MCPHostError(
                        f"能力面 {name} 的工具 {tool_name} 同时被基础定义（{existing}）"
                        f"与 MCP 注入（{version}）钉版，出现冲突"
                    )
                pins[tool_name] = version
            merged[name] = CapabilityProfile(name=profile.name, tools=pins)
        return merged


def _same_source(definition: ToolDefinition, server_id: str, remote_name: str) -> bool:
    """判断注册表里的定义是否来自同一个 MCP server 的同一个远端工具。"""
    source = definition.source
    return (
        source.kind is ToolSourceKind.MCP
        and source.server_id == server_id
        and source.original_name == remote_name
    )


def _normalize_description(info: MCPToolInfo, server_id: str) -> str:
    """规整远端工具描述：去空白、空描述用默认文案兜底、超长截断。"""
    raw = info.description if isinstance(info.description, str) else ""
    description = raw.strip()
    if not description:
        description = f"MCP 工具 {info.name}（server {server_id}）"
    if len(description) > MAX_DESCRIPTION_CHARS:
        description = description[: MAX_DESCRIPTION_CHARS - 3].rstrip() + "..."
    return description


async def _safe_close(client: MCPClientProtocol) -> None:
    """容错关闭客户端：close 约定不抛异常，但这里仍兜底避免清理流程中断。"""
    try:
        await client.close()
    except Exception:
        pass
