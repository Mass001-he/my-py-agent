"""AgentLoop：LLM ↔ Tool Runtime 的闭环编排。

一轮的固定动作：
    snapshot = registry.build_snapshot(profile, ctx)   # 模型此刻能看到的工具视图
    response = llm.chat(messages, snapshot.public_tools())
    if response.tool_calls:
        messages += assistant(tool_calls)         # 原样回填，保证配对
        results  = runtime.execute_many(calls, ctx, snapshot)   # 唯一的执行入口
        messages += [result.to_llm_message()]     # tool_call_id 严格对应
        continue
    else:
        return response.content

本层不接触 Handler、不做校验、不做权限判定——那些都在 Runtime 里。

在本项目里的位置（分层边界）：
    main.build_state()  ->  构造 AgentLoop(llm, registry, runtime, profile, max_turns, on_event)
    CLI 的每次提问      ->  AgentLoop.run(question, ctx)  ->  AgentRunResult
    它只做“编排”：决定什么时候问模型、什么时候执行工具、什么时候停；
    它不决定“模型能看到什么”（快照在 Registry 里裁剪），也不决定“能不能执行”（在 Runtime 里判定）。

终止条件只有三种（对应 AgentRunResult.terminated_reason）：
    final_answer —— 模型这一轮没有 tool_calls，给出回答，正常结束；
    llm_error    —— 客户端抛 LLMError，转成结构化结果返回（不向上抛异常）；
    max_turns    —— 轮次用完还在调工具，视为未完成（防死循环）。
"""

# 让类型注解延后求值，可以放心使用 X | None
from __future__ import annotations

import time  # perf_counter 计总耗时（单调时钟，不受系统时间回拨影响）
from dataclasses import dataclass, field  # 结果数据类 + list 字段默认值
from typing import Any, Callable  # 事件回调与消息字典的类型

# ---- LLM 适配层：在“厂商返回格式”与“内部消息格式”之间互转，本层只面对后者 ----
from llm.adapter import assistant_message, to_tool_calls
from llm.base import LLMClient, LLMError  # 协议 + 唯一的可捕获 LLM 异常
# ---- 运行时内核：本层只用到“能力面 / 上下文 / 结果模型 / 注册表 / 执行器 / 目录 / 刷新契约” ----
from tool_runtime.capability import CapabilityProfile  # 决定模型可见工具与钉版
from tool_runtime.catalog import ToolCatalog, ToolCatalogError  # 能力面合并与刷新协调（可选注入）
from tool_runtime.context import ToolContext  # 身份 / 权限 / 预算
from tool_runtime.models import ToolResultMessage  # 回喂给模型的工具结果
from tool_runtime.registry import ToolRegistry  # 每轮重建快照
from tool_runtime.runtime import ToolRuntime  # 唯一的工具执行入口
from tool_runtime.sources import ToolRefresher  # 内核定义的刷新钩子契约

# 系统提示词只约束“行为”，不下发任何工具实现细节；
# 它和“模型能看到哪些工具”是两件事：后者由能力面决定，模型改提示词也越不过去。
DEFAULT_SYSTEM_PROMPT = """你是一个演示「工具调用运行时」的助手。
规则：
1. 涉及实时天气、数据库内容时，必须调用对应工具获取事实，禁止凭记忆编造。
2. 可以在一轮中调用多个工具；若工具返回 ok=false，请阅读 error.code 与 details 后决定是否修正参数重试。
3. 不要假装调用工具，也不要输出工具的 Python 实现细节。
4. 最终用中文简洁作答，说明用了哪个工具、结论是什么。"""

# 事件回调签名：(事件名, 事件数据)。CLI 用它实时打印，测试里可直接收集断言。
# 注意：它是旁路输出，不参与控制流——即使展示层什么都不做，闭环也照常完成。
EventHook = Callable[[str, dict[str, Any]], None]


@dataclass
class AgentRunResult:
    """一次 Agent 运行的完整结果（答案 + 对话历史 + 工具调用记录）。

    属性:
        answer: 最终答案文本（失败时为错误说明）。
        messages: 本次运行产生的完整消息列表，便于排查与重放。
        tool_results: 所有工具执行结果（多个轮次累加）。
        turns: 实际消耗的轮次。
        terminated_reason: final_answer | max_turns | llm_error。
        llm_error: LLM 调用失败时的错误信息。
        elapsed_ms: 总耗时（毫秒）。

    为什么失败也用“返回值”而不是抛异常:
        上层（CLI / HTTP / 定时任务）只需要一套分支：拿 result 看 terminated_reason；
        另外 messages 与 tool_results 在失败时同样是可用的排查材料。
    """

    answer: str  # 面向人的最终文本（失败时是一句可读的说明）
    messages: list[dict[str, Any]]  # 完整对话序列：system / user / assistant / tool
    tool_results: list[ToolResultMessage] = field(default_factory=list)  # 跨轮次累加
    turns: int = 0  # 实际用掉的轮次（等于用了几个“问 LLM”回合）
    terminated_reason: str = "final_answer"  # final_answer | max_turns | llm_error
    llm_error: str | None = None  # 仅 llm_error 时有值
    elapsed_ms: float = 0.0  # 总耗时，含所有 LLM 调用与工具执行

    @property
    def ok(self) -> bool:
        """是否正常拿到最终答案（只有 final_answer 算成功）。"""
        return self.terminated_reason == "final_answer"


class AgentLoop:
    """多轮编排器：反复“问 LLM → 执行工具 → 回喂结果”直到拿到最终答案。"""

    def __init__(
        self,
        llm: LLMClient,
        registry: ToolRegistry,
        runtime: ToolRuntime,
        profile: CapabilityProfile,
        max_turns: int = 6,
        system_prompt: str = DEFAULT_SYSTEM_PROMPT,
        on_event: EventHook | None = None,
        tool_refresher: ToolRefresher | None = None,
        catalog: ToolCatalog | None = None,
    ) -> None:
        """注入依赖（全部构造注入，便于用 Fake 替换）。

        参数:
            llm: LLM 客户端（真实或 Fake）。
            registry: 工具注册表，每轮用它重建 Snapshot。
            runtime: 工具执行器，Agent 层不直接接触 Handler。
            profile: 本次运行的能力面（白名单 + 钉版）；它决定模型能看到哪些工具，
                属于宿主的身份决定项，因此必须在构造时给定，不能由模型输入改变。
            max_turns: 最大轮次，防止模型无限循环调用工具。
            system_prompt: 系统提示词。
            on_event: 可选事件回调（event 名, 数据字典），用于 CLI 实时展示。
            tool_refresher: 可选工具刷新钩子（如 MCPHost）：每轮构建快照前调用
                ensure_fresh()，让 TTL 到期的远端定义先刷新；None 时回退用 catalog 刷新。
            catalog: 可选工具目录（能力面合并 + 刷新协调）；注入后每轮按 profile 名动态解析
                最新能力面，来源 repin/pin 下一轮即时生效。
        """
        # 全部字段都是“注入进来”的，本类自己不 new 任何依赖——
        # 这样测试可以传 FakeLLM + 临时 registry，而生产传真实对象，逻辑完全一致
        self.llm = llm  # 协议对象：只要求有 async chat(messages, tools)
        self.registry = registry  # 每轮 build_snapshot 用，保证热停用下一轮生效
        self.runtime = runtime  # 工具调用的唯一出口（本类不持有任何 Handler）
        self.profile = profile  # 可被 REPL 改写（/profile），下一轮快照随之变化
        self.max_turns = max_turns  # 硬上限：模型反复调工具也逃不出这个圈数
        self.system_prompt = system_prompt  # 固定的第一条 system 消息
        self.on_event = on_event  # 可为 None：无展示层时静默
        self.catalog = catalog  # 可为 None：未接入目录治理时退回静态 profile
        # 显式传入的刷新钩子优先；否则由 catalog 承担（ToolCatalog 满足 ToolRefresher 契约）
        self.tool_refresher = tool_refresher if tool_refresher is not None else catalog

    def _emit(self, event: str, payload: dict[str, Any]) -> None:
        """发送一个事件（未注册回调时静默忽略）。

        参数:
            event: 事件名，如 llm.turn / tool.request / tool.result / llm.final。
            payload: 事件携带的数据。
        """
        # 空值判断而不是“默认空函数”：少一层调用，且便于测试断言 on_event is None
        if self.on_event is not None:
            self.on_event(event, payload)

    def _resolve_profile(self) -> CapabilityProfile:
        """解析本轮使用的能力面：接入 catalog 时动态取合并后的最新钉版。

        返回:
            本轮构建快照使用的 CapabilityProfile。

        说明:
            未接入 catalog 时直接返回构造时传入的 profile（可被 REPL 改写）；
            接入 catalog 时按 profile 名解析合并后的能力面，来源 repin/pin 下一轮即时生效；
            若 catalog 中未配置该能力面（例如独立测试只传了静态 profile），回退到静态 profile。
        """
        if self.catalog is not None:
            try:
                return self.catalog.profile(self.profile.name)
            except ToolCatalogError:
                # catalog 未配置该能力面：退回构造时传入的静态 profile，保持兼容
                return self.profile
        return self.profile

    async def run(self, user_message: str, ctx: ToolContext) -> AgentRunResult:
        """跑完一次完整闭环。

        参数:
            user_message: 用户本轮输入。
            ctx: 调用上下文（权限/审批/总超时）；每轮会 fork 一份带新 trace_id 的子上下文。

        返回:
            AgentRunResult；最大轮次耗尽或 LLM 失败时也返回结构化结果，不抛异常。
        """
        # 起点时间：所有返回分支都用同一个起点算 elapsed_ms，保证统计口径一致
        started = time.perf_counter()
        # 对话历史：每轮都在这个 list 上追加，保证多轮上下文连续
        # 第 1 条永远是 system（固定人设/规则），第 2 条是本轮用户输入
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": self.system_prompt},
            {"role": "user", "content": user_message},
        ]
        # 跨轮次汇总的工具结果（用于 CLI 统计与事后排查，不参与回喂）
        collected: list[ToolResultMessage] = []

        # 轮次从 1 开始，最多 max_turns 轮；每轮 = 一次 LLM 调用（可能带 n 个工具调用）
        for turn in range(1, self.max_turns + 1):
            # 快照前先刷新过期工具（MCP TTL）：刷新完成后续期/新版本才能被本轮快照选中；
            # ensure_fresh 内部已兜底单个 server 的失败，不会因刷新失败中断循环
            if self.tool_refresher is not None:
                await self.tool_refresher.ensure_fresh()
            # 每轮重建快照：工具热停用/定义变更能从下一轮起生效；
            # 能力面与迁移身份都来自宿主，不随对话内容变化；
            # 接入 catalog 时按名动态解析能力面，来源 repin 的新钉版本轮即可见
            profile = self._resolve_profile()
            snapshot = self.registry.build_snapshot(profile=profile, ctx=ctx)
            # 事件 1：告诉展示层“本轮模型看得见哪些工具”——排查“AI 为何不用某工具”的第一现场
            self._emit(
                "llm.turn",
                {"turn": turn, "snapshot_id": snapshot.snapshot_id, "tools": snapshot.names()},
            )

            try:
                # 只把快照的公开视图交给模型：不包含 handler、不含内部元信息
                # tools 为空列表也照常请求：此时模型只能凭已有上下文回答或承认做不了
                response = await self.llm.chat(messages, tools=snapshot.public_tools())
            except LLMError as exc:
                # LLM 失败不抛异常，转成结构化结果返回，让上层统一处理
                # 注意：turns=turn 而不是 turn-1，因为这一轮确实发起了请求（只是失败了）
                return AgentRunResult(
                    answer=f"LLM 调用失败：{exc}",
                    messages=messages,
                    tool_results=collected,
                    turns=turn,
                    terminated_reason="llm_error",
                    llm_error=str(exc),
                    elapsed_ms=round((time.perf_counter() - started) * 1000, 2),
                )

            # 没有工具调用 -> 本轮即终点（正常结束的唯一出口）
            if not response.tool_calls:
                # content 可能为 None（某些厂商只回空内容），统一转成空串
                answer = response.content or ""
                # 把最终回答也记入 messages，方便 /messages 或重放时完整
                messages.append({"role": "assistant", "content": answer})
                self._emit("llm.final", {"turn": turn, "content": answer})
                return AgentRunResult(
                    answer=answer,
                    messages=messages,
                    tool_results=collected,
                    turns=turn,
                    terminated_reason="final_answer",
                    elapsed_ms=round((time.perf_counter() - started) * 1000, 2),
                )

            # 有工具调用 -> assistant(tool_calls) + runtime 执行 + tool 结果回喂
            # 必须先追加 assistant 消息，否则下一轮请求会因 tool 消息缺少配对而 400
            messages.append(assistant_message(response))
            # to_tool_calls 把厂商格式转成内部 ToolCall，并把 snapshot_id 贴在调用上：
            # 这样 Runtime 才能发现“模型看的是旧版、现在定义已变”的漂移
            calls = to_tool_calls(response, snapshot.snapshot_id)
            # 事件 2：告诉展示层“模型现在想调谁、参数是什么”（仅展示，不拦截）
            self._emit(
                "tool.request",
                {"turn": turn, "calls": [{"tool_call_id": c.tool_call_id, "name": c.name, "arguments": c.arguments_json} for c in calls]},
            )

            # 每轮 fork 一份 ctx：trace_id 不同（日志可按轮次串联），权限/审批/预算共享不变
            turn_ctx = ctx.fork()  # 每轮独立 trace_id，便于日志串联
            # 唯一的工具执行入口：顺序执行，保证 tool 消息顺序与 tool_calls 一致
            # Runtime 保证“永不上抛业务异常”，所以这里失败也一定有 results 可以回喂
            results = await self.runtime.execute_many(calls, turn_ctx, snapshot)
            # 把执行结果（含 tool_call_id）逐条回喂给模型，形成闭环
            # to_llm_message() 是唯一的回喂通道：保证 role=tool 且 tool_call_id 严格对应
            messages.extend(result.to_llm_message() for result in results)
            collected.extend(results)  # 另存一份给上层统计用
            # 事件 3：展示层打印每个调用的结果（成功内容 / 错误码）
            self._emit("tool.result", {"turn": turn, "results": results})

        # 循环走完还没拿到最终答案：模型一直在调工具，是典型的“预算耗尽”
        return AgentRunResult(
            answer=f"已达到最大轮次（{self.max_turns}），未能得到最终答案。",
            messages=messages,
            tool_results=collected,
            turns=self.max_turns,
            terminated_reason="max_turns",
            elapsed_ms=round((time.perf_counter() - started) * 1000, 2),
        )
