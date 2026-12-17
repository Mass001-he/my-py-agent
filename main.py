"""CLI 入口：单次问答 + REPL 交互。

用法：
    python main.py "北京天气怎么样？顺便看下 users 表有多少行"
    python main.py --offline                 # 无需 API Key，用 Fake LLM 跑通闭环
    python main.py --repl                    # 交互模式
    python main.py --offline --role customer_service   # 客服视角：看不到运维工具
    python main.py --offline --tenant acme   # 切到另一个租户的数据（库文件物理隔离）
    python main.py --offline --profile customer_service  # 直接指定能力面
    python main.py --repl --disable-tool db_query        # 族级停用（所有版本）
    python main.py "查一下 users" --permissions tool.weather.read   # 演示 PERMISSION_DENIED

整体调用链（读代码按这个顺序看）：
    main()                                     # 进程入口：解析参数 -> 装配 -> 运行 -> 返回退出码
      ├─ _configure_stdio()                    # 终端编码兜底（Windows 中文/emoji 不乱码）
      ├─ build_parser()                        # 解析命令行参数（只描述“本次运行的覆盖项”）
      ├─ build_state()                         # ★ 核心装配函数（内部按下面 1)~5) 步展开）
      │    ├─ load_settings()                  # 读 .env / 环境变量 -> 不可变 Settings
      │    ├─ replace(settings, **overrides)   # 命令行覆盖项合并进 Settings（不改原对象）
      │    ├─ ToolStateStore()                 # 启停/发布状态持久化（重启后运维决定不丢）
      │    ├─ build_default_registry()         # 注册 4 个工具版本（风险/权限/超时/schema）
      │    ├─ validate_assembly()              # 启动期校验“能力面 / 租户 / 注册表”三方引用
      │    ├─ resolve_tenant()                 # 租户 -> 角色 -> 能力面（profile）
      │    ├─ ensure_database()                # 建当前租户的 sqlite 文件（物理隔离）
      │    ├─ _apply_disable()                 # .env 与命令行合并的停用清单
      │    ├─ ToolPolicy + ToolRuntime         # 执行期兜底：权限、审批、超时、结构化错误
      │    ├─ create_llm_client()              # offline -> Fake LLM；否则 DeepSeek
      │    ├─ AgentLoop()                      # ★ 闭环编排：LLM <-> ToolRuntime
      │    └─ ToolContext()                    # 可信身份上下文（权限/租户/角色/能力面）
      ├─ _banner()                             # 打印本次运行环境，确认“我是谁、能看到什么”
      ├─ run_repl() 或 _ask()                  # 两种运行方式：交互式 / 单次问答
      └─ return 0 或 2                         # 退出码：0 正常，2 可预期的配置错误

本文件的分工（为什么拆成这些函数）：
    本文件只做“装配 + 呈现”，不含工具业务逻辑：
    - 装配：把配置、注册表、策略、LLM、循环拼成可运行的对象图（build_state）；
    - 呈现：把内部事件 llm.turn / tool.request / tool.result / llm.final 渲染成终端文本
      （make_event_printer 生成回调，由 AgentLoop 在关键节点调用）；
    - 管理：REPL 的 /xxx 命令直接操作 registry 与 ctx，现场演示停用、退役、切换能力面。
    工具真正怎么执行在 tool_runtime/runtime.py；LLM 与工具怎么来回在 agent/loop.py。
"""

# 让类型注解延后求值，从而可以放心使用 X | None 这类新语法
from __future__ import annotations

import argparse  # 命令行参数解析
import asyncio  # 用来驱动 async 的 AgentLoop.run()
import json  # 打印 schema / 消息序列 / 压缩结果时的序列化
import sys  # 拿到 stdout / stderr，做编码兜底
from dataclasses import dataclass, replace  # AppState 用 dataclass；Settings 用 replace 派生
from typing import Any, Mapping, Sequence  # 类型注解

# ---- Agent 编排层：只负责“问 LLM -> 执行工具 -> 回喂结果”的闭环，不认识具体工具实现 ----
from agent.loop import AgentLoop, AgentRunResult
# ---- 应用配置层：.env / 环境变量 -> 不可变 Settings ----
from app.config import Settings, load_settings
# ---- LLM 工厂：按 --offline 决定返回 Fake 还是 DeepSeek 客户端 ----
from llm import create_llm_client
# ---- 示例工具装配层：唯一同时知道“有哪些工具实现”和“哪个角色能看到哪个版本”的地方 ----
from tools import (
    ALL_PERMISSIONS,  # 全部权限点，/permissions 展示用
    DEFAULT_PROFILES,  # 能力面目录（白名单 + 钉版）
    DEFAULT_TENANTS,  # 租户策略目录（角色 -> 能力面）
    build_default_registry,  # 注册全部工具版本
    validate_assembly,  # 启动期三方引用校验
)
from tools.database import tenant_db_path  # 租户数据库文件路径（物理隔离）
from tools.seed import ensure_database  # 幂等建表 + 种子数据
# ---- 运行时内核：能力面、上下文、错误、日志、模型、策略、注册表、执行器、状态存储 ----
from tool_runtime.capability import (
    CapabilityProfile,  # 一个角色可见的工具集合及钉住的版本
    TenantPolicy,  # 租户策略：角色 -> 能力面
    resolve_profile,  # 按名解析能力面（不存在就抛错）
    resolve_profile_for_role,  # 按“租户 + 角色”解析能力面
    resolve_tenant,  # 按 id 解析租户
)
from tool_runtime.catalog import ToolCatalog  # 目录治理：基础能力面 + 来源 overlay 的单一所有者
from tool_runtime.context import ToolContext  # 可信调用上下文（身份 / 权限 / 预算）
from tool_runtime.errors import ToolExecutionError  # 结构化业务错误
from tool_runtime.logging_utils import setup_logging  # 结构化 JSON Lines 日志
from tool_runtime.models import ToolResultMessage  # 单次工具调用的结构化结果
from tool_runtime.policy import PolicyConfig, ToolPolicy  # 权限与风险审批
from tool_runtime.registry import ToolRegistry  # 多版本工具目录
from tool_runtime.runtime import ToolRuntime  # 工具执行的唯一入口
from tool_runtime.tool_state import ToolStateStore  # 启停 / 发布状态持久化


# --------------------------------------------------------------------------- 参数
def build_parser() -> argparse.ArgumentParser:
    """构造命令行参数解析器。

    返回:
        已注册全部参数的 ArgumentParser。

    说明:
        命令行参数只覆盖“本次运行”的配置，不修改 .env；
        优先级固定为：命令行 > 环境变量/.env > 代码默认值。

    在整体 Agent 中的位置:
        它是“宿主”的入口之一：身份（tenant / role / profile）、权限、风险放行、
        停用清单这些“安全参数”都只能从这里或 .env 进来，模型永远碰不到。
    """
    # 参数解析器本身无副作用，只把 argv 变成 Namespace；真正的合并动作在 build_state
    parser = argparse.ArgumentParser(description="最小但完整的 Agent Tool Runtime 演示")
    # 位置参数：问题文本；nargs="?" 表示可省略（省略且未 --repl 时会落到 REPL）
    parser.add_argument("question", nargs="?", help="要问的问题；不提供且未加 --repl 时进入 REPL")
    parser.add_argument("--repl", action="store_true", help="交互模式")  # 进入 REPL 而不只跑一次
    # 离线开关：决定 create_llm_client 返回 Fake 还是 DeepSeek，不需要 API Key
    parser.add_argument("--offline", action="store_true", help="使用 Fake LLM，不访问网络（无需 API Key）")
    parser.add_argument("--model", help="覆盖 DEEPSEEK_MODEL")  # 覆盖模型名（不影响 api_key/base_url）
    parser.add_argument("--max-turns", type=int, help="单次问答最大 LLM 轮次")  # 防模型无限调用工具
    # 注意：默认值不是 None 而是“缺省”，用于区分“没传”与“传了空串”
    parser.add_argument("--permissions", help="授权权限，逗号分隔；默认取 .env TOOL_PERMISSIONS")
    # action="append"：可以写多次 --disable-tool，最终收集成 list
    parser.add_argument("--disable-tool", action="append", default=[], help="停用工具，支持 name 或 name@version，可多次指定")
    parser.add_argument("--tenant", help="租户标识（默认取 .env TENANT_ID）")  # 决定数据隔离域
    parser.add_argument("--role", help="角色（默认取 .env TENANT_ROLE），用于解析能力面")  # 决定能力面
    # --profile 优先于 tenant + role 推导，用于直接指定视角（如 customer_service）
    parser.add_argument("--profile", help="直接指定能力面名称，优先于 tenant + role 解析")
    parser.add_argument("--user", help="调用者标识，仅用于审计日志")  # 不参与鉴权，只进日志
    # 风险放行开关：HIGH / CRITICAL 工具默认被 ToolPolicy 拦下，这个开关是宿主的唯一放行口
    parser.add_argument("--allow-high-risk", action="store_true", help="允许执行 HIGH/CRITICAL 风险工具")
    parser.add_argument("--log-file", help="结构化日志路径，默认 logs/agent.log")  # 覆盖 Settings.log_file
    parser.add_argument("--trace", action="store_true", help="打印 snapshot_id / trace_id 等细节")  # 影响事件打印
    parser.add_argument("--show-messages", action="store_true", help="结束时打印完整对话消息序列")  # 排查用
    return parser  # 未解析；由 main() 调 parse_args()


# --------------------------------------------------------------------------- 输出
def _configure_stdio() -> None:
    """把 stdout/stderr 切到 UTF-8。

    说明:
        Windows 控制台默认编码不是 UTF-8，中文与 emoji 会报 UnicodeEncodeError；
        这里容错处理（部分被重定向的流不支持 reconfigure）。
    """
    # 逐个处理两个标准流；不能假设它们都支持 reconfigure（可能被 IDE / pytest 包装过）
    for stream in (sys.stdout, sys.stderr):
        # getattr 而不是直接调用：某些流对象根本没有这个方法
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                # errors="replace"：真的编不出来也别崩，降级成替换字符
                reconfigure(encoding="utf-8", errors="replace")
            except (ValueError, OSError):
                # 重定向/包装过的流可能不支持重配置，忽略即可
                pass


def _short(value: Any, limit: int = 220) -> str:
    """把任意值压成一行可读文本，超长则截断（仅用于终端输出）。

    参数:
        value: 待展示的值；非字符串会先 json 序列化。
        limit: 最大字符数。

    返回:
        单行字符串；被截断时末尾带 ``...(+N)`` 提示。
    """
    # 字符串直接用；其它类型（dict / list / ToolResultMessage 的 content）先转 JSON
    text = json.dumps(value, ensure_ascii=False) if not isinstance(value, str) else value
    # 短就原样返回；超长则截断并在末尾标注“还差多少字符”，避免刷屏
    return text if len(text) <= limit else text[:limit] + f"...(+{len(text) - limit})"


def _print_result(result: ToolResultMessage) -> None:
    """打印单次工具调用结果（成功看内容，失败看错误码与 details）。

    参数:
        result: Runtime 返回的结构化结果。
    """
    # 一行头信息：成功/失败 + 工具名 + 耗时 + 风险等级 + 调用 id（id 用于对上 LLM 的 tool_calls）
    head = f"  [{'OK' if result.ok else 'FAIL'}] {result.name} ({result.duration_ms}ms, risk={result.risk_level.value}, id={result.tool_call_id})"
    print(head)
    if result.ok:
        # 成功：只展示内容（已由 Runtime 序列化并截断过）
        print(f"        -> {_short(result.content)}")
        if result.truncated:
            print("        (结果已截断)")  # 超长结果被 Runtime 截断过，提示一下
    else:
        # 失败时只展示结构化字段，不打印堆栈（堆栈在日志文件里）
        error = result.error
        # 兜底：理论上 ok=False 必然带 error，这里防御性处理避免二次异常
        code = error.code.value if error else "INTERNAL_ERROR"
        message = error.message if error else "未知错误"
        # details 是回喂给模型/展示给用户的字段，不含内部堆栈
        details = _short(dict(error.details) if error else {}, 400)
        print(f"        error={code}: {message}")
        print(f"        details={details}")


def make_event_printer(trace: bool):
    """构造 Agent 事件回调，把内部事件渲染成 CLI 输出。

    参数:
        trace: 是否额外打印 snapshot_id 等调试细节。

    返回:
        签名为 ``(event, payload) -> None`` 的回调函数。
    """

    def on_event(event: str, payload: dict[str, Any]) -> None:
        """根据事件名输出对应文案（AgentLoop 每到一个关键节点就调一次）。

        参数:
            event: llm.turn / tool.request / tool.result / llm.final。
            payload: 事件数据，字段随事件类型不同。
        """
        # 开局：告诉用户“这一轮模型能看到哪些工具”，是排查“AI 为何不用某工具”的第一现场
        if event == "llm.turn":
            # trace 开关打开时额外带上快照指纹，用于对日志
            suffix = f" snapshot={payload['snapshot_id']}" if trace else ""
            print(f"\n[轮次 {payload['turn']}] 可用工具={payload['tools']}{suffix}")
        elif event == "tool.request":
            # 模型要调工具：逐个打印名字、tool_call_id、以及截断后的参数
            print(f"[轮次 {payload['turn']}] LLM 请求调用 {len(payload['calls'])} 个工具：")
            for item in payload["calls"]:
                print(f"  -> {item['name']} (id={item['tool_call_id']}) args={_short(item['arguments'], 180)}")
        elif event == "tool.result":
            # Runtime 已执行完，payload 里是 ToolResultMessage 列表：交给 _print_result 统一渲染
            for result in payload["results"]:
                _print_result(result)
        elif event == "llm.final":
            # 模型不再调工具，输出最终答案，闭环结束
            print(f"\n[最终回答] {payload['content']}")

    return on_event  # 交给 AgentLoop 作为 on_event 回调


# --------------------------------------------------------------------------- 装配
@dataclass
class AppState:
    """一次 CLI 会话的全部运行时对象（REPL 内可实时修改）。

    属性:
        settings: 已合并命令行覆盖项的配置。
        registry: 工具注册表（REPL 中可停用/启用/退役）。
        runtime: 工具执行器。
        loop: Agent 编排器。
        profile: 当前能力面（决定模型可见的工具与钉住的版本），REPL 可切换。
        tenant: 当前租户策略（角色 -> 能力面），REPL 切换能力面时用不到它，但便于展示。
        ctx: 默认调用上下文（权限/审批可被 REPL 命令修改）。
        catalog: 工具目录：基础能力面 + 来源 overlay 的单一所有者（REPL 列表/切换都读它）。
        trace: 是否打印 trace 细节。
        last_result: 上一轮运行的完整结果（供 /messages 查看）。

    在整个 Agent 中的作用:
        它就是把“启动时装配好的一整套对象”装在一个盒子里往下传，
        避免用全局变量。三个关键引用关系：
            registry 被 runtime 与 loop 共享（同一份目录，停用立即对两者生效）；
            runtime 被 loop 持有（loop 不直接碰 Handler）；
            ctx 被 loop.run() 使用（身份与权限从这里注入每次调用）。
    """

    settings: Settings  # 本次运行的全部静态配置（只读）
    registry: ToolRegistry  # 多版本工具目录：唯一知道“有哪些工具”的地方
    runtime: ToolRuntime  # 执行器：唯一调用 Handler.handle() 的地方
    loop: AgentLoop  # 编排器：唯一与 LLM 对话并驱动工具调用的地方
    profile: CapabilityProfile  # 当前能力面：白名单 + 每工具钉住的版本
    tenant: TenantPolicy  # 当前租户策略（只用于展示归属，不参与裁剪）
    ctx: ToolContext  # 可信身份上下文：user / tenant / role / profile / permissions
    catalog: ToolCatalog  # 目录治理：基础能力面 + 来源 overlay 的单一所有者
    trace: bool = False  # 是否在事件里多打印 snapshot_id 等调试字段
    last_result: AgentRunResult | None = None  # 上一轮结果，/messages 命令用


def _split_tool_ref(raw: str) -> tuple[str, str | None]:
    """把 ``name`` 或 ``name@version`` 拆成（工具名, 版本或 None）。

    参数:
        raw: 命令行/REPL 输入的工具引用。

    返回:
        (name, version)；不带 @ 时版本为 None，表示作用于整个工具族（所有版本）。
    """
    name, sep, version = raw.partition("@")  # partition 不会抛错，没有 @ 时 sep 为空串
    # 没有 @ 时版本返回 None，语义是“作用于整个工具族（所有版本）”
    return name.strip(), (version.strip() or None) if sep else None


def _apply_disable(registry: ToolRegistry, refs: Sequence[str], reason: str) -> None:
    """按 ``name`` / ``name@version`` 停用工具（不存在的引用只告警，不中断启动）。

    参数:
        registry: 工具注册表。
        refs: 工具引用列表。
        reason: 停用原因，会写入状态文件并可被 CLI 展示。
    """
    for raw in refs:
        # 先把 name@version 拆开，再分别判断存在性
        name, version = _split_tool_ref(raw)
        # 带了版本就查具体版本；没带版本就查“这个工具族是否存在”（name in registry）
        exists = registry.has_version(name, version) if version else name in registry
        if not exists:
            # 停用一个不存在的工具不影响启动，只告警（容忍 .env 写错或工具已下线）
            print(f"[warn] 未找到要停用的工具：{raw}")
            continue
        # 真正停用：状态会持久化到 settings.tool_state_file，重启后仍然生效
        registry.disable(name, version, reason=reason)


def _resolve_profile(
    args: argparse.Namespace,
    settings: Settings,
    tenant: TenantPolicy,
    role: str,
    profiles: Mapping[str, CapabilityProfile] | None = None,
) -> CapabilityProfile:
    """解析本次运行的能力面：显式指定优先，否则按“租户 + 角色”映射。

    参数:
        args: 命令行参数。
        settings: 已加载的配置。
        tenant: 已解析的租户策略。
        role: 当前角色。
        profiles: 可选能力面目录（如 catalog.profiles()）；None 时回退到 DEFAULT_PROFILES。

    返回:
        对应的能力面。

    异常:
        ValueError: 能力面不存在，或该租户未给该角色配置能力面。
    """
    # 目录来源：传入合并后的能力面目录则用它，否则用代码内置默认目录
    available = DEFAULT_PROFILES if profiles is None else profiles
    # 优先级：--profile > .env TOOL_PROFILE；空字串表示“不显式指定”
    explicit = (args.profile or settings.tool_profile or "").strip()
    if explicit:
        # 显式指定：直接按名取，取不到就报错（不允许静默降级到默认能力面）
        return resolve_profile(explicit, available)
    # 未指定：走“租户策略里的角色 -> 能力面”映射（真实环境更常见的方式）
    return resolve_profile_for_role(tenant, role, available)


def build_state(args: argparse.Namespace) -> AppState:
    """按启动参数完整装配一次运行（配置 → 日志 → 身份/能力面 → 租户库 → 工具 → LLM → 上下文）。

    参数:
        args: parse_args() 的结果。

    返回:
        可直接使用的 AppState。

    异常:
        RuntimeError: 缺少 API Key、租户/角色/能力面/工具版本引用不一致等可预期配置错误
            （由 main 翻译成退出码 2）。
    """
    # 第 0 步：读 .env / 环境变量，得到一份带兜底值的不可变 Settings（不读命令行）
    settings = load_settings()
    overrides: dict[str, Any] = {}
    # 只有显式传入的命令行参数才覆盖配置，否则保持 .env 的值
    if args.model:
        overrides["deepseek_model"] = args.model  # 只换模型名，不动 base_url / api_key
    if args.max_turns:
        overrides["max_turns"] = args.max_turns  # 控制“最多问 LLM 几次”
    if args.log_file:
        overrides["log_file"] = args.log_file  # 改日志落盘位置
    if overrides:
        # Settings 是 frozen dataclass，用 replace 生成新实例而不是就地修改
        settings = replace(settings, **overrides)

    # 1) 身份：租户与角色只能由宿主决定（命令行 > .env），模型永远影响不到这里
    #    tenant_id 决定“看谁的数据”，role 决定“映射到哪个能力面”
    tenant_id = (args.tenant or settings.tenant_id).strip()
    role = (args.role or settings.role).strip()

    # 日志先建：后面 registry / runtime / handler 全部复用同一个 logger，保证 trace_id 能串起来
    logger = setup_logging(settings.log_file, settings.log_level)

    # 2) 启停/退役状态持久化：运维的决定必须活过重启
    state_store = ToolStateStore(settings.tool_state_file)
    # data_root 传给数据库 Handler：它按 ctx.tenant_id 在下面解析具体库文件
    registry = build_default_registry(
        data_root=settings.tenant_data_root,
        logger=logger,
        state_store=state_store,
    )
    # 目录治理：持有基础能力面与（后续）各外部来源 overlay，并协调来源刷新
    catalog = ToolCatalog(registry=registry, base_profiles=DEFAULT_PROFILES, logger=logger)

    # 3) 装配校验：能力面引用的版本、租户引用的能力面必须存在，配置错误要炸在启动期
    #    这是“宁可启动失败，也不要线上默默少一个工具”的具体实现
    try:
        validate_assembly(registry)  # 校验 能力面 -> 注册表 的引用
        tenant = resolve_tenant(tenant_id, DEFAULT_TENANTS)  # 校验 租户是否存在
        profile = _resolve_profile(args, settings, tenant, role, catalog.profiles())  # 租户 + 角色 -> 能力面
    except ValueError as exc:
        # 统一翻译成 RuntimeError，由 main() 变成退出码 2（不打印堆栈）
        raise RuntimeError(str(exc)) from exc

    # 4) 当前租户的数据库：每租户一个文件，物理隔离（漏写租户条件也查不到别的租户）
    try:
        ensure_database(tenant_db_path(settings.tenant_data_root, tenant_id))  # 幂等建表 + 种子数据
    except ToolExecutionError as exc:
        raise RuntimeError(f"租户数据初始化失败：{exc.message}") from exc

    # 5) 停用：.env 的 TOOL_DISABLE 与 --disable-tool 合并生效（不带 @ 即族级）
    #    这一步必须在校验之后、建循环之前：快照是每轮重建的，所以停用立刻对模型生效
    _apply_disable(
        registry,
        list(settings.disabled_tool_names) + list(args.disable_tool or []),
        reason="cli_or_env",
    )

    permissions = settings.permissions  # 默认权限来自 .env TOOL_PERMISSIONS
    # --permissions 显式传入时以命令行为准（可用于演示 PERMISSION_DENIED）
    if args.permissions is not None:
        permissions = frozenset(item.strip() for item in args.permissions.split(",") if item.strip())

    # 高风险放行只需两处任一处为真
    allow_high_risk = settings.allow_high_risk or args.allow_high_risk
    # ToolPolicy：执行期的“能不能调”（权限 + 风险审批），在参数校验通过后生效
    policy = ToolPolicy(PolicyConfig(allow_high_risk=allow_high_risk))
    # ToolRuntime：整个项目唯一调用 Handler.handle() 的地方，负责校验/权限/超时/截断/日志
    runtime = ToolRuntime(
        registry=registry,
        policy=policy,
        logger=logger,
        max_result_chars=settings.max_result_chars,  # 单次工具结果超出就截断，保护上下文窗口
    )

    # LLM 客户端：offline=True 时是脚本化 Fake（零网络），否则是真实 DeepSeek 客户端
    llm = create_llm_client(settings, offline=args.offline)

    # Agent 只拿到 llm / registry / runtime / 能力面，拿不到任何 Handler
    # 这是分层的关键：模型能“看不见”实现，也就无法绕过运行时直接执行代码
    loop = AgentLoop(
        llm=llm,
        registry=registry,  # 每轮用它重建快照（工具热停用从下一轮生效）
        runtime=runtime,  # 唯一的工具执行入口
        profile=profile,  # 决定模型能看到哪些工具、每个工具用哪个版本
        max_turns=settings.max_turns,  # 防模型无限调用工具的硬上限
        on_event=make_event_printer(args.trace),  # 把内部事件渲染成 CLI 输出
        catalog=catalog,  # 每轮动态解析能力面并协调来源刷新（repin 即时生效）
    )

    # 身份四项（user/tenant/role/profile）全部来自宿主，模型参数无法影响
    # ctx 会随每次 loop.run() 进入 Runtime，并在每轮被 fork 出新 trace_id
    ctx = ToolContext(
        session_id="cli-session",  # 单次 CLI 进程一个会话
        user_id=(args.user or "cli-user").strip(),  # 仅用于审计与日志归因
        tenant_id=tenant_id,  # 数据隔离域
        role=role,  # 岗位
        profile_name=profile.name,  # 能力面名（审计时用于回答“他当时看到的是什么”）
        permissions=permissions,  # 已授予权限点，执行期由 ToolPolicy 校验
        allow_high_risk=allow_high_risk,  # 是否放行 HIGH / CRITICAL 工具
    )

    # 打包成会话状态：后续 run_repl / _ask 都只通过这个对象工作
    return AppState(
        settings=settings,
        registry=registry,
        runtime=runtime,
        loop=loop,
        profile=profile,
        tenant=tenant,
        ctx=ctx,
        catalog=catalog,
        trace=args.trace,
    )


def _banner(state: AppState, args: argparse.Namespace) -> None:
    """打印启动横幅（身份/能力面/权限/日志），方便确认当前运行环境。

    参数:
        state: 已装配的会话状态。
        args: 启动参数（用于判定 offline）。
    """
    s = state.settings  # 简写，避免每行都写 state.settings
    print("=" * 68)
    # 应用维度：名称 / 版本 / 环境（来自 .env，不是业务逻辑）
    print(f" Agent Tool Runtime | {s.app_name} {s.app_version} | env={s.environment}")
    # 模型维度：离线用的是脚本化 Fake，在线才是真的 DeepSeek
    mode = "offline(Fake LLM)" if args.offline else f"deepseek:{s.deepseek_model}"
    print(f" 模型={mode}")
    # 身份维度：这四项决定了“看到什么工具、拿到什么数据”，且全部来自宿主
    print(
        f" 租户={state.ctx.tenant_id} | 角色={state.ctx.role} |"
        f" 能力面={state.profile.name} | 用户={state.ctx.user_id}"
    )
    # 能力面工具名单 = 模型真正的上限（不等于注册表里的全部工具）
    print(f" 可见工具={state.profile.tool_names()}（白名单：不在表里即不可见）")
    print(f" 权限={sorted(state.ctx.permissions)}")  # 排序后输出，便于对比
    if state.ctx.allow_high_risk:
        print(" 高风险工具已放行（--allow-high-risk）")
    # 防误配置：本程序固定用 DEEPSEEK_*，LLM_PROVIDER 只是展示字段
    if not args.offline and s.llm_provider != "deepseek":
        print(f" 提示：.env 中 LLM_PROVIDER={s.llm_provider}，本程序固定使用 DEEPSEEK_* 配置")
    # 产物路径：出问题先看这两个文件（日志 + 启停状态）
    print(f" 日志={s.log_file} | 状态文件={s.tool_state_file}")
    print("=" * 68)


# --------------------------------------------------------------------------- 运行
async def _ask(state: AppState, question: str) -> AgentRunResult:
    """执行单次提问并将结果记录到会话状态。

    参数:
        state: 当前会话状态（跑完后会更新 last_result）。
        question: 用户问题。

    返回:
        AgentRunResult。
    """
    # 全部闭环都在 AgentLoop.run() 里：建快照 -> 请求 LLM -> 执行工具 -> 回喂结果，直到出最终答案
    result = await state.loop.run(question, state.ctx)
    state.last_result = result  # 存起来供 --show-messages / /messages 查看
    # 非正常结束（max_turns / llm_error）时把原因和“答案”一起打出来
    if result.terminated_reason != "final_answer":
        print(f"\n[{result.terminated_reason}] {result.answer}")
    # 统计行：轮次、工具调用次数、总耗时
    print(f"\n[统计] 轮次={result.turns} 工具调用={len(result.tool_results)} 耗时={result.elapsed_ms}ms")
    # 汇总失败调用的错误码，便于快速定位是哪类防护生效
    errors = [r for r in result.tool_results if not r.ok]
    if errors:
        # 去重后排序：一眼看出卡在 TOOL_DISABLED 还是 PERMISSION_DENIED
        codes = sorted({r.error.code.value for r in errors if r.error})
        print(f"[统计] 失败调用 {len(errors)} 个，错误码={codes}")
    return result


def run_repl(state: AppState) -> None:
    """进入交互式 REPL（支持 / 开头的管理命令）。

    参数:
        state: 当前会话状态；命令会就地修改 registry / ctx / trace。

    说明:
        普通输入会走完整 Agent 闭环；空行直接忽略；Ctrl+C / Ctrl+D 退出。
    """
    # 进入前先告知操作方式：/ 开头是管理命令，其余都是普通提问
    print("\n进入 REPL：输入问题回车；/help 查看命令，/exit 退出。\n")
    while True:  # 死循环：每次迭代处理一行输入
        try:
            # input() 是阻塞调用；strip() 去掉首尾空白（容错截屏粘贴的空格）
            line = input("你> ").strip()
        except (EOFError, KeyboardInterrupt):
            # Ctrl+D / Ctrl+C：正常退出，不当成异常往上抛
            print("\n再见。")
            return
        if not line:
            continue  # 空行直接忽略
        # 以 / 开头视为管理命令，与普通提问分流
        if line.startswith("/"):
            # 按第一个空格切开：command 是命令名，rest 是参数（可能为空）
            command, _, rest = line.partition(" ")
            rest = rest.strip()
            if command in ("/exit", "/quit"):
                print("再见。")
                return
            # /help：只列用法，不改任何状态
            if command == "/help":
                print(
                    "命令：\n"
                    "  /tools              列出全部已注册版本（含启停/发布状态，* 为当前钉版）\n"
                    "  /visible            列出当前能力面下模型可见的工具（打印 snapshot_id）\n"
                    "  /schema <name>[@v]  查看某版本的 JSON Schema（缺省版本取能力面钉版）\n"
                    "  /disable <name>[@v] 停用整个工具族或单个版本（下一轮快照生效）\n"
                    "  /enable <name>[@v]  重新启用\n"
                    "  /retire <name>@v    退役某版本（不再进入新快照）\n"
                    "  /profiles           列出可用能力面及其钉版\n"
                    "  /profile <name>     切换能力面（演示客服/运维视角差异）\n"
                    "  /permissions        查看当前授权\n"
                    "  /permissions a,b    重设授权\n"
                    "  /allow-high-risk    放行高风险工具\n"
                    "  /trace              切换 trace 细节\n"
                    "  /messages           打印上一轮完整消息序列\n"
                    "  /exit               退出"
                )
                continue
            # /tools：看全部已注册版本 + 启停/发布状态（不做事，只展示）
            if command == "/tools":
                for row in state.registry.describe():
                    # 族级停用压过版本级，两个维度分开展示，避免“已停用”看不出原因
                    if not row["family_enabled"]:
                        flag = f"family_disabled({row['disabled_reason']})"
                    elif not row["enabled"]:
                        flag = f"version_disabled({row['disabled_reason']})"
                    else:
                        flag = "enabled"
                    # * 标记该版本是否被当前能力面钉住（即模型实际会拿到的实现）
                    pin = "*" if state.profile.pinned_version(row["name"]) == row["version"] else " "
                    # 列对齐格式（:8s / :10s）只是为了终端好读
                    print(
                        f"  {pin} {row['name']}@{row['version']:8s} risk={row['risk']:8s}"
                        f" release={row['release_status']:10s} {flag}"
                    )
                print("  （* = 当前能力面钉住的版本）")
                continue
            # /visible：现场重建一次快照，展示“模型这一轮真正能看到什么”
            # 与 /tools 的区别：/tools 是注册表全集，/visible 是三重裁剪（能力面 ∧ 启停 ∧ 权限）后的结果
            if command == "/visible":
                snapshot = state.registry.build_snapshot(profile=state.profile, ctx=state.ctx)
                # snapshot_id 是内容指纹：同 id 等价于“模型看到完全相同的视图”
                print(
                    f"  snapshot={snapshot.snapshot_id} tenant={snapshot.tenant_id}"
                    f" profile={snapshot.profile_name}"
                )
                for name in snapshot.names():
                    entry = snapshot.get(name)
                    print(f"  - {name}@{entry.version}")  # 版本号即“实际会执行哪个实现”
                if not len(snapshot):
                    print("  （空：当前能力面/启停/权限共同导致无任何可见工具）")
                continue
            # /schema：打印某个版本的 JSON Schema（模型看到的工具文档就是这个）
            if command == "/schema":
                name, version = _split_tool_ref(rest)
                # 不写版本时回退到“当前能力面钉住的版本”，这才是模型真正看到的那份
                version = version or state.profile.pinned_version(name)
                if not name or version is None:
                    print("  用法：/schema <name>[@version]")
                    continue
                definition = state.registry.get(name, version)  # 只查定义，不看启停状态
                if definition is None:
                    print(f"  未找到工具版本：{name}@{version}（已注册版本：{state.registry.versions(name) or '无'}）")
                else:
                    # to_llm_tool() 输出的是“能直接下发 LLM 的格式”，不含 handler
                    print(json.dumps(definition.schema.to_llm_tool(), ensure_ascii=False, indent=2))
                continue
            # /disable：停用（可恢复），支持族级（name）与版本级（name@version）两种粒度
            if command == "/disable":
                name, version = _split_tool_ref(rest)
                # 先判存在性：不存在的引用直接提示，不报异常（交互式体验优先）
                exists = state.registry.has_version(name, version) if version else name in state.registry
                if not exists:
                    print(f"  未找到工具：{rest}")
                    continue
                # 只改启用状态：下一轮 build_snapshot 起模型就看不到它
                state.registry.disable(name, version, reason="repl")
                # 提示一个“人话范围”：到底是整个族还是单个版本
                scope = f"版本 {name}@{version}" if version else f"工具族 {name}（所有版本）"
                print(f"  已停用{scope}（下一轮 LLM 不再看到它）")
                continue
            # /enable：/disable 的逆向操作（不重建定义，只把开关打回去）
            if command == "/enable":
                name, version = _split_tool_ref(rest)
                exists = state.registry.has_version(name, version) if version else name in state.registry
                if not exists:
                    print(f"  未找到工具：{rest}")
                    continue
                state.registry.enable(name, version)  # 启用后清空停用原因
                scope = f"版本 {name}@{version}" if version else f"工具族 {name}（所有版本）"
                print(f"  已启用{scope}")
                continue
            # /retire：退役（不可逆，且必须指定版本）——不再进入新快照，但在途调用会得到 TOOL_RETIRED
            if command == "/retire":
                name, version = _split_tool_ref(rest)
                # 两个前置条件：必须带版本号，且该版本必须已注册
                if not version or not state.registry.has_version(name, version):
                    print("  用法：/retire <name>@<version>（必须指定已注册的版本）")
                    continue
                state.registry.retire(name, version, reason="repl")
                print(f"  已退役 {name}@{version}（不再进入新快照；旧快照发起调用会返回 TOOL_RETIRED）")
                continue
            # /profiles：列出所有可用能力面及其钉版，用 * 标出当前那个
            if command == "/profiles":
                profiles = state.catalog.profiles()  # 合并后的目录（含来源 overlay）
                for name in sorted(profiles):  # 排序保证输出稳定
                    profile = profiles[name]
                    marker = "*" if profile.name == state.profile.name else " "
                    # 把 {工具: 版本} 拼成 “工具@版本” 的可读列表
                    pins = ", ".join(f"{tool}@{profile.pinned_version(tool)}" for tool in profile.tool_names())
                    print(f"  {marker} {name}: {pins}")
                print("  （* = 当前能力面）")
                continue
            # /profile：切换能力面（演示“客服看不到运维工具”的那条主线）
            if command == "/profile":
                if not rest:
                    print(f"  当前能力面：{state.profile.name}（/profiles 查看全部）")
                    continue
                try:
                    profile = resolve_profile(rest, state.catalog.profiles())  # 不存在会抛 ValueError
                except ValueError as exc:
                    print(f"  {exc}")  # 只展示可修复的提示，不中断 REPL
                    continue
                # 三处必须同步：AgentLoop 用它重建快照，ctx 用于审计与日志归因
                state.profile = profile  # 界面显示与 /tools 的 * 标记
                state.loop.profile = profile  # 下一轮真正生效的位置
                state.ctx.profile_name = profile.name  # 日志 / 审计归因
                print(f"  已切换到能力面 {profile.name}：可见工具={profile.tool_names()}")
                continue
            # /permissions：看/改当前授权（用于现场演示 PERMISSION_DENIED）
            if command == "/permissions":
                if rest:
                    # 直接替换 ctx.permissions，用于现场演示 PERMISSION_DENIED
                    perms = frozenset(item.strip() for item in rest.split(",") if item.strip())
                    state.ctx.permissions = perms
                    print(f"  权限已更新：{sorted(perms)}")
                else:
                    # 不带参数 = 查看：当前已有 vs 系统支持的全部
                    print(f"  当前权限：{sorted(state.ctx.permissions)}")
                    print(f"  全部权限：{sorted(ALL_PERMISSIONS)}")
                continue
            # /allow-high-risk：本次会话内放行高风险工具（只改 ctx，不改 .env）
            if command == "/allow-high-risk":
                # ToolPolicy 判断“ctx.allow_high_risk or config.allow_high_risk”，因此此处立即生效
                state.ctx.allow_high_risk = True
                print("  已放行 HIGH/CRITICAL 工具")
                continue
            # /trace：切换事件细节开关（开/关 snapshot_id 等调试字段）
            if command == "/trace":
                state.trace = not state.trace
                # 重新生成回调，让新的 trace 开关立即生效
                state.loop.on_event = make_event_printer(state.trace)
                print(f"  trace={'on' if state.trace else 'off'}")
                continue
            # /messages：打印上一轮的完整消息序列（system / user / assistant / tool 全部）
            if command == "/messages":
                if state.last_result is None:
                    print("  还没有对话记录")
                else:
                    # 排查“模型为什么这么做”最直接的材料：它当时到底看到了什么
                    print(json.dumps(state.last_result.messages, ensure_ascii=False, indent=2))
                continue
            # 其余 /xxx：提示未知命令，不退出
            print(f"  未知命令：{command}（/help 查看）")
            continue

        # 普通提问：每次都是一个独立事件循环（REPL 在同步上下文中运行）
        # asyncio.run 内部自建并关闭事件循环，所以每行输入互不干扰
        result = asyncio.run(state.loop.run(line, state.ctx))
        state.last_result = result  # 供 /messages 查看
        # 非正常结束（max_turns / llm_error）时把原因打出来
        if result.terminated_reason != "final_answer":
            print(f"\n[{result.terminated_reason}] {result.answer}")
        # 每轮结束都给一行统计，便于观察轮次与耗时
        print(f"\n[统计] 轮次={result.turns} 工具调用={len(result.tool_results)} 耗时={result.elapsed_ms}ms\n")


def main(argv: Sequence[str] | None = None) -> int:
    """CLI 主入口。

    参数:
        argv: 参数列表；None 时使用 sys.argv[1:]。

    返回:
        进程退出码：0 正常，2 配置错误（如缺少 API Key）。

    在整体 Agent 中的作用:
        它是“一次进程”的总调度，只做四件事：装配（build_state）、
        展示环境（_banner）、选择运行方式（REPL / 单次）、决定退出码。
        它自己不碰 LLM 也不碰工具，便于测试时直接 import main 并传 argv。
    """
    _configure_stdio()  # 先修编码，否则后面中文/emoji 可能直接报错
    args = build_parser().parse_args(argv)  # argv=None 时自动用 sys.argv[1:]

    try:
        # 装配阶段把所有可预期错误（缺 key / 配置引用不一致 / 建库失败）集中暴露在这里
        state = build_state(args)
    except (RuntimeError, ValueError) as exc:  # 缺少 API Key / 租户与能力面配置不一致等可预期错误
        # 配置错误不打印堆栈，直接提示修复方式
        print(f"[配置错误] {exc}")
        return 2  # 退出码 2：配置问题，利于脚本区分“跑挂了”与“配置不对”

    _banner(state, args)  # 先告诉用户“当前是哪个身份在看哪些工具”

    # 未给问题且没加 --repl 时也进入 REPL（体验更友好）
    if args.repl or not (args.question or "").strip():
        run_repl(state)  # 交互模式：内部自己循环，返回即退出
        return 0

    # 单次问答：跑一个 asyncio 事件循环把 async 的 AgentLoop.run() 驱动完
    asyncio.run(_ask(state, args.question.strip()))
    # 可选：把完整对话序列打出来（排查“模型为什么这么答”的最终证据）
    if args.show_messages and state.last_result is not None:
        print("\n[完整消息序列]")
        print(json.dumps(state.last_result.messages, ensure_ascii=False, indent=2))
    return 0


# 作为脚本直接运行时（python main.py ...）才执行；被 import 时不执行，便于测试
if __name__ == "__main__":
    # main() 返回退出码（0 正常 / 2 配置错误），交给 SystemExit 传给操作系统
    raise SystemExit(main())
