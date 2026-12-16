"""ToolRuntime：工具执行的唯一入口。

执行流水线（顺序硬编码，任何一步失败都返回结构化的 ToolResultMessage）：

    0. tool_call_id 非空校验                        -> INTERNAL_ERROR
    1. Snapshot 绑定解析（不在本轮视图 / 能力面外）    -> TOOL_NOT_AVAILABLE
    2. 按绑定版本取定义（配置错版本）                  -> TOOL_VERSION_UNAVAILABLE
    3. 族级/版本级启停                               -> TOOL_DISABLED
    4. 版本已退役                                    -> TOOL_RETIRED
    5. Snapshot 一致性复核（防 TOCTOU / 漂移）        -> SCHEMA_MISMATCH
    6. 参数解析 + pydantic 校验（用绑定版本的模型）    -> INVALID_ARGUMENTS
    7. 权限检查（执行期兜底，快照期已裁过一轮）         -> PERMISSION_DENIED
    8. 风险等级审批                                  -> RISK_NOT_APPROVED
    9. 带超时执行 handler                            -> TIMEOUT / BUSINESS_ERROR / HANDLER_ERROR
    10. 结果序列化 / 截断，落结构化日志
    11. 返回 ToolResultMessage（永不向上抛异常）

两条结构性约束（多租户与多版本的前提）：
    - 解析工具一律走快照绑定（含钉住的版本），**不再**回答“注册表里现在叫什么”；
      registry 只用于取定义与执行期兜底，从而结构上排除“模型看 A 版、执行 B 版”。
    - snapshot 参数必填。留一个 None 后门等于允许任何调用方绕过能力面裁剪。

为什么“永不抛异常”是硬约束:
    本文件的上游是 AgentLoop，后者要把结果回喂给模型。如果这里抛异常，
    轻则丢一个 tool 消息导致 LLM 请求 400，重则整轮对话崩掉；
    所以所有可预期失败（未注册/停用/退役/超时/参数错/无权限/未审批）
    一律造一个带 error.code 的 ToolResultMessage，既能回喂也能入日志。

错误码就是“对外契约”:
    每个阶段固定对应一个 ToolErrorCode，调用方（或模型）只看 code 就能分流：
    参数错就改参数，权限错就别重试，超时错可重试，SCHEMA_MISMATCH 要重新拿快照。
"""

# 让类型注解延后求值，可以放心使用 X | None
from __future__ import annotations

import asyncio  # wait_for 做超时；CancelledError 是唯一向上传播的异常
import json  # 仅用于“日志里偷看一眼参数”，不影响主流程
import logging  # 日志级别（成功 INFO / 失败 WARNING）
import time  # perf_counter 计单次调用耗时
from typing import Any, Mapping, Sequence  # 返回值归一化与批量执行

# ---- 以下全部是同级模块：本文件位于依赖图最上层（L3），只向下依赖 ----
from .context import ToolContext  # 身份 / 权限 / 审批 / 预算
from .errors import ToolError, ToolErrorCode, ToolExecutionError, preview, try_json_dumps
from .logging_utils import get_logger, log_event, summarize_arguments
from .models import RiskLevel, SchemaMode, ToolCall, ToolDefinition, ToolReleaseStatus, ToolResultMessage, ToolSnapshot
from .policy import ToolPolicy  # 权限 + 风险审批
from .registry import ToolRegistry  # 只用来“按快照钉住的版本取定义”
from .validation import validate_arguments, validate_external_arguments  # pydantic / 外部 JSON Schema 校验


class ToolRuntime:
    """工具执行器：全项目唯一调用 Handler.handle() 的地方。

    职责：把一次 ToolCall 走完整条流水线，并保证无论成功失败都返回
    ToolResultMessage（不向调用方抛异常，CancelledError 除外）。

    在本项目中的位置:
        AgentLoop.run() 每轮调一次 execute_many()，把模型提的 tool_calls 交过来；
        它自己拿快照（能力面 + 钉版）做绑定，不去问 registry“现在最新版是什么”，
        这就是“模型看 A 版、就不可能执行成 B 版”的结构性保证。
    """

    def __init__(
        self,
        registry: ToolRegistry,
        policy: ToolPolicy | None = None,
        logger: logging.Logger | None = None,
        max_result_chars: int = 4000,
        default_timeout_s: float = 10.0,
    ) -> None:
        """组装执行器依赖（全部通过构造注入，便于测试替身）。

        参数:
            registry: 多版本工具目录，Runtime 从中按“快照钉住的版本”取定义。
            policy: 权限与风险策略；传 None 时用默认策略（全部拒绝高风险）。
            logger: 结构化日志 logger；传 None 时用全局 logger。
            max_result_chars: 返回内容的最大字符数，超出则截断并标记 truncated。
            default_timeout_s: 工具未显式声明超时时的兜底值（秒）。
        """
        # 依赖全部是注入的：测试可传临时 registry / 严格 policy，生产由 main.build_state 装配
        self.registry = registry  # 按 (name, version) 取定义的目录
        self.policy = policy or ToolPolicy()  # 未注入时用默认策略（高风险默认拒绝）
        self.logger = logger or get_logger()  # 未注入时落到全局 tool_runtime logger
        self.max_result_chars = max_result_chars  # 截断阈值：保护模型上下文窗口
        self.default_timeout_s = default_timeout_s  # 工具未声明 timeout_s 时的兜底

    # ------------------------------------------------------------------ 公共 API
    async def execute(
        self,
        call: ToolCall,
        ctx: ToolContext,
        snapshot: ToolSnapshot,
    ) -> ToolResultMessage:
        """执行一次工具调用（核心入口，永不向上抛业务异常）。

        参数:
            call: 模型返回的单次工具调用（含 tool_call_id / name / arguments_json）。
            ctx: 调用上下文，提供权限、审批、租户、角色与总超时预算。
            snapshot: 本轮下发给模型的快照。必填：它是能力面与版本绑定的唯一来源。

        返回:
            ToolResultMessage：无论成功或失败都返回该结构，
            失败时 ok=False 且 error 携带结构化错误码，方便直接回喂 LLM。

        异常:
            asyncio.CancelledError: 唯一向上传播的异常（取消不是业务失败）。
        """
        # 计时起点：后面所有 success / fail 分支都用它算 duration_ms
        started = time.perf_counter()
        # stage 记录“卡在哪一步”，既写日志也作为错误定位依据
        # 初值 init 表示“连第一阶段都没走到”（例如 tool_call_id 为空）
        stage = "init"
        # 提早在外部声明：失败早退时可能还没解析出定义，_finish 里需要它来填 risk/name/version
        definition: ToolDefinition | None = None

        def fail(error: ToolError, st: str = stage) -> ToolResultMessage:
            """内部快捷出口：把 ToolError 统一包装成失败结果并落日志。

            参数:
                error: 结构化错误（带错误码、模型可见 details 与内部 details）。
                st: 出错阶段名，默认当前 stage（可在早退时显式覆盖）。
            """
            # 注意 st 的默认值是“定义函数时的 stage”，所以早退时也能拿到正确的阶段名
            return self._finish(
                call=call,
                ctx=ctx,
                snapshot=snapshot,
                definition=definition,
                started=started,
                ok=False,
                content=None,
                error=error,
                truncated=False,
                stage=st,
            )

        try:
            # 0. tool_call_id 是回喂 LLM 的唯一关联键，缺失则无法闭环
            if not call.tool_call_id:
                return fail(
                    ToolError(
                        ToolErrorCode.INTERNAL_ERROR,
                        "tool_call_id 为空，无法关联 LLM 的 tool_calls",
                        {"tool": call.name},
                    )
                )

            # 1. 快照绑定解析：不在本轮视图里的工具，一律走同一个码与同一句话，
            #    使“不存在 / 不属于你的角色 / 没被授予权限”对模型不可区分（防探测）
            stage = "snapshot_binding"
            entry = snapshot.get(call.name)
            if entry is None:
                # 关键：这里不回退到 registry 查全局，否则能力面白名单就形同虚设
                return fail(
                    ToolError(
                        ToolErrorCode.TOOL_NOT_AVAILABLE,
                        f"工具 {call.name} 当前不可用",
                        # available_tools 等于快照内的工具名，模型本来就能从 tools 数组看到，
                        # 因此回喂它不会扩大信息面，却能帮助模型立刻改用可用工具
                        {"tool": call.name, "available_tools": snapshot.names()},
                        # internal_details 只进日志：不向模型泄露租户/角色/能力面信息
                        internal_details={
                            "reason": "not_in_snapshot",
                            "tenant_id": ctx.tenant_id,
                            "role": ctx.role,
                            "profile": snapshot.profile_name,
                        },
                    )
                )

            # 2. 按快照钉住的版本取定义（执行期绝不重新读“最新版”指针）
            #    entry.version 来自快照，所以“模型看到哪版”=“实际执行哪版”
            stage = "version_binding"
            definition = self.registry.get(call.name, entry.version)
            if definition is None:
                # 能走到这里说明配置/热更新不一致：快照里有，注册表里没了
                return fail(
                    ToolError(
                        ToolErrorCode.TOOL_VERSION_UNAVAILABLE,
                        f"工具 {call.name} 的版本 {entry.version} 不可用",
                        {"tool": call.name},
                        internal_details={
                            "reason": "version_not_registered",
                            "version": entry.version,
                            "snapshot_id": snapshot.snapshot_id,
                        },
                    )
                )

            # 3. 启停兜底：快照可能是几秒前生成的，这期间运维可能已下线该工具
            #    族级（name）或版本级（name@version）任一停用，is_enabled 都返回 False
            stage = "enabled"
            if not self.registry.is_enabled(call.name, entry.version):
                return fail(
                    ToolError(
                        ToolErrorCode.TOOL_DISABLED,
                        f"工具 {call.name} 已停用",
                        {
                            "tool": call.name,
                            # 把停用原因告诉模型（例如 circuit_breaker），便于它换个工具
                            "disabled_reason": self.registry.disabled_reason(call.name, entry.version) or "manual",
                        },
                    )
                )

            # 4. 退役兜底：退役只阻止新快照选入，但旧快照仍可能拿它发起调用
            stage = "release_status"
            if self.registry.release_status(call.name, entry.version) is ToolReleaseStatus.RETIRED:
                return fail(
                    ToolError(
                        ToolErrorCode.TOOL_RETIRED,
                        f"工具 {call.name} 的版本 {entry.version} 已退役，请改用当前可用版本",
                        {"tool": call.name, "version": entry.version},
                    )
                )

            # 4.5 TTL 到期兜底：新快照已不会选入过期工具，但旧快照仍可能引用它
            #     不静默使用过期契约：返回可重试的 TOOL_EXPIRED，等待 Host 刷新完成
            stage = "ttl"
            if self.registry.is_expired(call.name, entry.version):
                return fail(
                    ToolError(
                        ToolErrorCode.TOOL_EXPIRED,
                        f"工具 {call.name} 的定义已过期，正在刷新，请稍后重试",
                        {"tool": call.name},
                        retryable=True,
                        internal_details={
                            "reason": "ttl_expired",
                            "version": entry.version,
                            "snapshot_id": snapshot.snapshot_id,
                        },
                    )
                )

            # 5. 快照一致性复核（整个视图漂移 / 单工具契约漂移）
            #    这一步只处理“漂移”，不重复处理上面的“未注册/已停用/已退役”
            stage = "snapshot_check"
            drift = self._check_snapshot(call, definition, snapshot)
            if drift is not None:
                return fail(drift)

            # 6. 参数解析 + pydantic 校验（用绑定版本自己的 ArgsModel）
            #    关键：用的是 definition.handler.ArgsModel，而不是“当前最新版”的模型，
            #    所以即使 schema 已热更新，旧快照的调用仍按旧版本校验（要么成功，要么漂移报错）
            stage = "validation"
            try:
                # 本地工具用绑定版本的 ArgsModel；MCP 远端工具按外部 JSON Schema 校验
                if definition.schema_mode is SchemaMode.JSON_SCHEMA:
                    args = validate_external_arguments(definition.schema.parameters, call.arguments_json)
                else:
                    args = validate_arguments(definition.handler.ArgsModel, call.arguments_json)
            except ToolExecutionError as exc:
                # 参数错是“模型可自我修正”的错误，details 里带字段级信息
                return fail(exc.to_tool_error())

            # 7. 权限检查（执行期兜底：快照期已裁剪，这里防的是“快照后被撤权”）
            #    权限只来自 ctx（宿主注入），模型无法通过参数自我提权
            stage = "permission"
            permission_error = self.policy.check_permission(definition, ctx)
            if permission_error is not None:
                return fail(permission_error)

            # 8. 风险等级审批
            #    LOW / MEDIUM 直接放行；HIGH / CRITICAL 需 approvals 或 allow_high_risk
            stage = "risk"
            risk_error = self.policy.check_risk(definition, ctx)
            if risk_error is not None:
                return fail(risk_error)

            # 9. 带超时执行
            stage = "handler"
            # 实际超时 = min(工具自定义超时, 本轮剩余预算)，避免单次调用吃光整轮时间
            budget = self._budget(definition, ctx)
            if budget <= 0:
                # 预算已耗尽：不启动 handler，直接返回可重试的 TIMEOUT
                return fail(
                    ToolError(
                        ToolErrorCode.TIMEOUT,
                        f"工具 {definition.name} 剩余预算不足，已跳过执行",
                        {"tool": definition.name, "remaining_s": round(budget, 3)},
                        retryable=True,
                    )
                )
            try:
                # 全项目唯一真正调用 handler 的地方：asyncio.wait_for 负责硬超时
                raw = await asyncio.wait_for(definition.handler.handle(args, ctx), timeout=budget)
            except TimeoutError:
                # wait_for 超时抛 TimeoutError，统一映射为 TIMEOUT（可重试）
                return fail(
                    ToolError(
                        ToolErrorCode.TIMEOUT,
                        f"工具 {definition.name} 执行超时（>{budget:.2f}s）",
                        {"tool": definition.name, "timeout_s": round(budget, 3)},
                        retryable=True,
                    )
                )
            except ToolExecutionError as exc:
                # handler 主动抛的“业务错”（如城市不存在、SQL 被拦截）
                return fail(exc.to_tool_error())
            except asyncio.CancelledError:
                # 取消是外部主动终止，不是工具失败，必须继续向上传播
                raise
            except Exception as exc:  # 未捕获异常一律降级，堆栈不外泄
                # 堆栈只进日志：它可能包含 SQL、路径、甚至凭据
                self.logger.exception(
                    "handler 未捕获异常",
                    extra={"event": "tool.exception", "fields": {"tool": definition.name}},
                )
                return fail(
                    ToolError(
                        ToolErrorCode.HANDLER_ERROR,
                        f"工具 {definition.name} 内部错误，请勿重复重试相同参数",
                        {"tool": definition.name, "exception_type": type(exc).__name__},
                        retryable=False,  # 实现 bug 重试无用，让模型换策略
                        # 异常原文只进日志：可能含凭据、SQL、内部路径
                        internal_details={"exception_message": preview(str(exc), 200)},
                    )
                )

            # 10. 结果归一化 / 截断
            #     _finish 负责：序列化探测、超长截断、构造 ToolResultMessage、落结构化日志
            stage = "serialize"
            return self._finish(
                call=call,
                ctx=ctx,
                snapshot=snapshot,
                definition=definition,
                started=started,
                ok=True,
                content=self._normalize_result(raw),
                error=None,
                truncated=False,
                stage=stage,
            )
        except asyncio.CancelledError:
            # 取消不是业务失败，绝不能包成 ToolResultMessage（否则调用方会当普通结果回喂）
            raise
        except Exception as exc:  # Runtime 自身兜底
            # 连 Runtime 自己都出 bug 了：仍然给调用方一个结构化结果，保证闭环不断
            self.logger.exception(
                "runtime 内部异常",
                extra={"event": "runtime.exception", "fields": {"tool": call.name}},
            )
            return fail(
                ToolError(
                    ToolErrorCode.INTERNAL_ERROR,
                    "Tool Runtime 内部错误",
                    {"tool": call.name, "exception_type": type(exc).__name__},
                )
            )

    async def execute_many(
        self,
        calls: Sequence[ToolCall],
        ctx: ToolContext,
        snapshot: ToolSnapshot,
    ) -> list[ToolResultMessage]:
        """顺序执行一轮中的多个工具调用。

        参数:
            calls: 模型返回的工具调用列表（可能为空）。
            ctx: 调用上下文（被所有调用共享）。
            snapshot: 本轮快照（必填），传给单次 execute 做绑定解析与一致性复核。

        返回:
            ToolResultMessage 列表，严格保持与 calls 相同的顺序。

        为何串行不并发:
            并发假设工具间无依赖，而真实工具可能改同一份状态；
            更重要的是 OpenAI / DeepSeek 要求 tool 消息顺序与 tool_calls 一致，
            串行能直接保证配对关系不错位。
        """
        results: list[ToolResultMessage] = []
        for call in calls:
            # 单个失败不影响后续：execute 永不抛业务异常，只会返回 ok=False
            results.append(await self.execute(call, ctx, snapshot))
        return results

    # ------------------------------------------------------------------ 内部实现
    def _check_snapshot(
        self,
        call: ToolCall,
        definition: ToolDefinition,
        snapshot: ToolSnapshot,
    ) -> ToolError | None:
        """比对“模型当初看到的工具”与“现在要执行的工具”是否一致。

        参数:
            call: 本次工具调用（携带模型回传的 snapshot_id）。
            definition: 快照钉住的版本对应的当前定义。
            snapshot: 本轮下发快照。

        返回:
            None 表示一致；否则返回 SCHEMA_MISMATCH 错误。

        说明:
            这里只处理“漂移”，不处理“未注册 / 已停用 / 已退役”——
            那三种情况在前面几步已有专门错误码，混在这里会让错误语义失真。

        三层校验的用意:
            第一层（整份快照指纹）—— 防“整轮视图变了”：增删工具、换租户、换能力面都会改 id；
            第二层（工具在不在）—— 防御性检查，主流路径已被第 1 步拦住；
            第三层（单工具契约）—— 防“只改了一个工具”：同名不同版、或同名同版但参数变了。
        """
        # 第一层：整个快照已变更（增删工具 / 改定义 / 换租户或能力面都会改变 id）
        # 注意 call.snapshot_id 可能为空（比如旧客户端 / 手工构造），为空就跳过这层，不算漂移
        if call.snapshot_id and snapshot.snapshot_id != call.snapshot_id:
            return ToolError(
                ToolErrorCode.SCHEMA_MISMATCH,
                "工具快照已漂移，本轮 LLM 看到的定义与当前不一致",
                {"tool": call.name},
                # 两个 id 都只进日志：对模型无意义，对排查“何时变的”很关键
                internal_details={
                    "expected_snapshot": call.snapshot_id,
                    "current_snapshot": snapshot.snapshot_id,
                },
            )
        entry = snapshot.get(call.name)
        # 第二层：快照里没有这个工具（理论上第 1 步已拦，这里防御空快照被伪造）
        if entry is None:
            return ToolError(
                ToolErrorCode.TOOL_NOT_AVAILABLE,
                f"工具 {call.name} 当前不可用",
                {"tool": call.name, "available_tools": snapshot.names()},
            )
        # 第三层：只有这个工具的参数契约变了（如热更新），或版本被替换但参数未变时
        # signature_hash 已经包含 version 语义（由快照条目提供），因此“同名不同版”也会报漂移
        if entry.version != definition.version or entry.signature_hash != definition.signature():
            return ToolError(
                ToolErrorCode.SCHEMA_MISMATCH,
                f"工具 {call.name} 的参数契约已变更，请按最新定义重新调用",
                {"tool": call.name},
                internal_details={
                    "snapshot_version": entry.version,
                    "current_version": definition.version,
                    "snapshot_id": snapshot.snapshot_id,
                },
            )
        return None  # 三层都过：可以放心执行

    def _budget(self, definition: ToolDefinition, ctx: ToolContext) -> float:
        """计算本次执行的超时预算（秒）。

        参数:
            definition: 工具定义（提供 timeout_s）。
            ctx: 调用上下文（提供本轮剩余预算）。

        返回:
            工具超时与本轮剩余预算中的较小值；<= 0 表示预算已耗尽。
        """
        # timeout_s 为 0/None 时用默认值兜底
        budget = definition.timeout_s or self.default_timeout_s
        remaining = ctx.remaining()  # None 表示本轮没有总预算限制
        if remaining is not None:
            # 取小值：既不超工具自己的限制，也不超本轮总预算
            # 返回值可能是负数（预算已用完），由调用方判 <=0 后直接返回 TIMEOUT
            budget = min(budget, remaining)
        return budget

    def _normalize_result(self, raw: Any) -> Mapping[str, Any]:
        """把 handler 的返回值统一成 JSON 对象形状。

        参数:
            raw: handler.handle() 的原始返回值。

        返回:
            若已是 Mapping 则原样返回；否则包装为 ``{"result": ...}``；
            确保最终回喂给 LLM 的内容总是一个 object。

        为什么要强制成 object:
            tool 消息的 content 最终会序列化成 JSON 字符串，
            统一成 object 后，模型看到的永远是``列名 -> 值``结构，
            不必猜“这个数组到底是 rows 还是 errors”。
        """
        if raw is None:
            # None 也要包一层，避免空 content 让部分厂商报参数错
            return {"result": None}
        if isinstance(raw, Mapping):
            # 常见的 dict 返回（如 db_query 的 columns/rows）直接原样传递
            return raw
        return {"result": raw}  # list / str / int 统一下沉到 result 字段

    def _finish(
        self,
        *,
        call: ToolCall,
        ctx: ToolContext,
        snapshot: ToolSnapshot,
        definition: ToolDefinition | None,
        started: float,
        ok: bool,
        content: Mapping[str, Any] | None,
        error: ToolError | None,
        truncated: bool,
        stage: str,
    ) -> ToolResultMessage:
        """统一收尾：序列化结果、截断超长内容、组装 ToolResultMessage 并落日志。

        参数:
            call: 原始工具调用（提供 tool_call_id / snapshot_id）。
            ctx: 调用上下文（用于日志关联 trace/session/tenant/user/role）。
            snapshot: 本轮快照（提供 profile_name）。
            definition: 工具定义（提供风险等级、规范名与版本）；可能为 None。
            started: perf_counter 起点，用于计算耗时。
            ok: 是否成功。
            content: 成功时的返回内容（object）。
            error: 失败时的结构化错误。
            truncated: 是否已截断（调用方预置值）。
            stage: 完成/失败所处阶段，写入日志便于归因。

        返回:
            构建好的 ToolResultMessage（保留 tool_call_id，保证能对回 assistant.tool_calls）。
        """
        # 耗时：统一用 perf_counter，单位转毫秒并保留两位小数
        duration_ms = round((time.perf_counter() - started) * 1000, 2)
        # 失败早退时可能还没解析出 definition，用默认值占位
        risk = definition.risk_level if definition else RiskLevel.LOW
        name = definition.name if definition else call.name
        # 版本优先取定义；定义没有时退而取快照里绑定的那个；都拿不到就给空串
        version = definition.version if definition else snapshot.get(call.name).version if snapshot.get(call.name) else ""

        if ok and content is not None:
            # 试序列化一次：既验证可 JSON 化，也拿到真实长度用于截断
            probe = try_json_dumps(content)
            if probe is None:
                # handler 返回了不可序列化对象，属于实现错误，降级为失败
                ok = False
                error = ToolError(
                    ToolErrorCode.HANDLER_ERROR,
                    "工具返回值无法序列化为 JSON",
                    {"tool": name},
                )
            elif len(probe) > self.max_result_chars:
                # 超长结果只保留前缀 + 元信息，避免把上下文窗口吃掉
                # 注意：截断后不再保留原结构，而是一个“带 preview 的壳”，模型能看出被截了
                content = {
                    "truncated": True,
                    "original_chars": len(probe),
                    "preview": probe[: self.max_result_chars],
                }
                truncated = True

        # 这是回喂给模型的唯一结构：tool_call_id 必须原样带回，否则下一轮 400
        message = ToolResultMessage(
            tool_call_id=call.tool_call_id,
            name=name,
            ok=ok,
            content=content if ok else None,  # 失败时不留半截内容，避免模型误读
            error=error,  # 失败时的结构化错误（含 code / message / details）
            risk_level=risk,
            duration_ms=duration_ms,
            snapshot_id=call.snapshot_id,  # 回写快照 id，便于对账“看的是哪份视图”
            truncated=truncated,
        )

        # 日志字段是“多租户可归因”的最小集：缺 tenant/role/profile/version 就无法回答
        # “这是谁的请求、看的是哪份视图、跑的是哪个实现”
        log_event(
            self.logger,
            "tool.call",
            level=logging.INFO if ok else logging.WARNING,  # 失败降为 WARNING，便于告警规则抓
            trace_id=ctx.trace_id,
            session_id=ctx.session_id,
            tenant_id=ctx.tenant_id,
            user_id=ctx.user_id,
            role=ctx.role,
            profile=snapshot.profile_name,
            snapshot_id=call.snapshot_id,
            tool=name,
            version=version,
            tool_call_id=call.tool_call_id,
            risk=risk.value,
            stage=stage,  # 成功是 serialize，失败则是卡住的那一步
            ok=ok,
            error_code=error.code.value if error else None,
            # 内部诊断信息只进日志，绝不回喂模型
            error_internal=error.to_audit_dict()["internal_details"] if error else None,
            duration_ms=duration_ms,
            truncated=truncated,
            # 来源归因只进日志：本地 local / MCP 记为 mcp:<server_id>
            source_kind=definition.source.kind.value if definition else None,
            server_id=definition.source.server_id or None if definition else None,
            # 参数只记摘要（脱敏 + 截断），避免把敏感值写进日志
            arguments=summarize_arguments(self._peek_arguments(call)),
        )
        return message

    @staticmethod
    def _peek_arguments(call: ToolCall) -> dict[str, Any] | None:
        """尝试把 arguments_json 解析成 dict，仅用于日志摘要（不影响执行）。

        参数:
            call: 工具调用。

        返回:
            解析成功且顶层为对象时返回 dict；否则返回 None。
        """
        try:
            # 为空时用 "{}" 兼容“无参工具”；非法 JSON 交给下面的 except
            data = json.loads(call.arguments_json or "{}")
        except (json.JSONDecodeError, TypeError):
            # 参数不是合法 JSON 时不影响主流程，日志里记 None 即可
            return None
        return data if isinstance(data, dict) else None
