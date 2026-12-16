# CLI 工具参考

<cite>
**本文档引用的文件**
- [main.py](file://main.py)
- [README.md](file://README.md)
- [config.py](file://app/config.py)
- [policy.py](file://tool_runtime/policy.py)
- [tools_init.py](file://tools/__init__.py)
</cite>

## 目录

1. [简介](#简介)
2. [项目结构](#项目结构)
3. [核心组件](#核心组件)
4. [架构总览](#架构总览)
5. [命令行参数详解](#命令行参数详解)
6. [REPL 内置命令](#repl-内置命令)
7. [依赖关系分析](#依赖关系分析)
8. [性能与行为特征](#性能与行为特征)
9. [故障排查与调试技巧](#故障排查与调试技巧)
10. [结论](#结论)

## 简介

本参考文档面向使用 `python main.py` 的终端用户，目标是帮助读者快速掌握该 Agent Tool Runtime 演示程序的命令行用法。内容覆盖：

- 所有命令行参数的作用、取值范围、默认值与典型场景。
- 单次问答模式与 REPL 交互模式的差异。
- 权限、风险等级、工具启用状态对执行结果的影响。
- REPL 中的内置命令及其运行时效果。
- 常见错误码、日志输出和调试方法。

该程序支持两种运行方式：

- **单次问答模式**：传入一个位置参数问题，执行一次对话闭环后退出。
- **REPL 交互模式**：进入交互式循环，可反复提问，也可通过 `/` 开头的内置命令调整当前会话的工具、权限、跟踪等状态。

**章节来源**
- [main.py:1-9](file://main.py#L1-L9)
- [README.md:53-80](file://README.md#L53-L80)

## 项目结构

CLI 入口位于 `main.py`，它负责解析命令行参数、加载配置、装配 LLM 客户端、注册工具、构建策略与运行时，并调度单次问答或 REPL 循环。相关辅助模块包括：

| 路径 | 职责 |
|---|---|
| `main.py` | 命令行解析、状态装配、事件打印、REPL 循环、主流程控制 |
| `app/config.py` | 从 `.env` 与环境变量加载 `Settings`，提供 API Key 校验提示 |
| `tool_runtime/policy.py` | 权限检查与风险审批策略 |
| `tools/__init__.py` | 示例工具注册、权限常量与默认注册表构造 |
| `README.md` | 快速开始、REPL 命令清单、错误演示与限制说明 |

```mermaid
graph TB
CLI["命令行入口<br/>main.py"] --> Config["应用配置<br/>app/config.py"]
CLI --> Registry["工具注册表<br/>tools/__init__.py"]
CLI --> Policy["权限与风险策略<br/>tool_runtime/policy.py"]
CLI --> Loop["Agent 循环<br/>agent/loop.py"]
CLI --> Runtime["工具运行时<br/>tool_runtime/runtime.py"]
CLI --> LLM["LLM 客户端<br/>llm/*"]
CLI --> Stdout["标准输出与日志"]
```

**图表来源**
- [main.py:33-47](file://main.py#L33-L47)
- [main.py:113-166](file://main.py#L113-L166)
- [config.py:42-105](file://app/config.py#L42-L105)
- [tools_init.py:23-53](file://tools/__init__.py#L23-L53)
- [policy.py:24-81](file://tool_runtime/policy.py#L24-L81)

**章节来源**
- [main.py:1-31](file://main.py#L1-L31)
- [README.md:11-22](file://README.md#L11-L22)

## 核心组件

CLI 的核心由以下部分组成：

1. **参数解析器**：定义位置参数与可选参数。
2. **状态装配函数**：读取配置、创建日志、初始化数据库、注册工具、构建策略、创建 LLM 客户端、组装 Agent 循环与上下文。
3. **事件打印器**：根据 `--trace` 决定是否打印 `snapshot_id`、`trace_id` 等细节。
4. **REPL 循环**：处理 `/help`、`/tools`、`/schema`、`/disable`、`/enable`、`/permissions`、`/allow-high-risk`、`/trace`、`/messages`、`/exit` 等命令。
5. **主函数**：统一入口，决定进入 REPL 还是单次问答。

```mermaid
flowchart TD
Start(["启动 main"]) --> Parse["解析命令行参数"]
Parse --> BuildState["装配 AppState"]
BuildState --> Banner["打印运行横幅"]
Banner --> Mode{"是否 --repl<br/>或未提供问题"}
Mode --> |是| Repl["进入 REPL 循环"]
Mode --> |否| Ask["执行单次问答"]
Ask --> ShowMessages{"是否 --show-messages"}
ShowMessages --> |是| PrintMessages["打印完整消息序列"]
ShowMessages --> |否| Exit(["退出"])
Repl --> Exit
```

**图表来源**
- [main.py:288-308](file://main.py#L288-L308)
- [main.py:197-286](file://main.py#L197-L286)
- [main.py:113-166](file://main.py#L113-L166)

**章节来源**
- [main.py:33-47](file://main.py#L33-L47)
- [main.py:113-166](file://main.py#L113-L166)
- [main.py:197-286](file://main.py#L197-L286)
- [main.py:288-308](file://main.py#L288-L308)

## 架构总览

CLI 调用链如下：

```mermaid
sequenceDiagram
participant User as "用户"
participant Main as "main.py"
participant Config as "app/config.py"
participant Registry as "tools/__init__.py"
participant Policy as "tool_runtime/policy.py"
participant Loop as "agent/loop.py"
participant Runtime as "tool_runtime/runtime.py"
User->>Main : 输入命令行
Main->>Config : load_settings()
Main->>Registry : build_default_registry()
Main->>Policy : 构建 ToolPolicy
Main->>Loop : 创建 AgentLoop
Main->>Runtime : 创建 ToolRuntime
alt 单次问答
Main->>Loop : run(question, ctx)
Loop->>Runtime : execute(tool_call)
Runtime-->>Loop : ToolResultMessage
Loop-->>Main : AgentRunResult
else REPL
Main->>Loop : run(line, ctx)
Loop->>Runtime : execute(tool_call)
Runtime-->>Loop : ToolResultMessage
Loop-->>Main : AgentRunResult
end
```

**图表来源**
- [main.py:113-166](file://main.py#L113-L166)
- [main.py:184-194](file://main.py#L184-L194)
- [main.py:197-286](file://main.py#L197-L286)
- [policy.py:24-81](file://tool_runtime/policy.py#L24-L81)
- [tools_init.py:23-53](file://tools/__init__.py#L23-L53)

## 命令行参数详解

### 位置参数：`question`

| 项目 | 说明 |
|---|---|
| 名称 | `question` |
| 类型 | 字符串 |
| 是否必填 | 非必填；未提供且未加 `--repl` 时进入 REPL |
| 作用 | 作为单次问答的问题文本 |
| 典型场景 | 直接提交自然语言问题，例如查询天气或数据库 |

如果既没有 `--repl`，也没有提供 `question`，程序会进入 REPL 模式。

**章节来源**
- [main.py:36](file://main.py#L36)
- [main.py:300-304](file://main.py#L300-L304)

### `--offline`

| 项目 | 说明 |
|---|---|
| 类型 | 布尔开关 |
| 默认值 | 关闭 |
| 作用 | 使用离线 Fake LLM，不访问网络，无需 API Key |
| 典型场景 | 本地验证闭环、无网络环境、快速演示 |

当开启 `--offline` 时，横幅会显示 `offline(Fake LLM)`。若未开启但缺少 API Key，配置层会在真实调用前抛出可预期错误。

**章节来源**
- [main.py:38](file://main.py#L38)
- [main.py:148](file://main.py#L148)
- [main.py:173](file://main.py#L173)
- [config.py:73-78](file://app/config.py#L73-L78)

### `--repl`

| 项目 | 说明 |
|---|---|
| 类型 | 布尔开关 |
| 默认值 | 关闭 |
| 作用 | 进入交互模式，可反复输入问题或使用 `/` 命令 |
| 典型场景 | 多轮调试、动态调整工具、权限、跟踪、查看消息 |

当 `--repl` 为真，或未提供 `question` 时，程序进入 REPL 循环。

**章节来源**
- [main.py:37](file://main.py#L37)
- [main.py:197-286](file://main.py#L197-L286)
- [main.py:300-302](file://main.py#L300-L302)

### `--model`

| 项目 | 说明 |
|---|---|
| 类型 | 字符串 |
| 默认值 | 来自 `DEEPSEEK_MODEL` |
| 作用 | 覆盖 DeepSeek 模型名 |
| 典型场景 | 切换不同模型进行对比测试 |

该参数会被写入配置覆盖项，最终影响 LLM 客户端使用的模型。

**章节来源**
- [main.py:39](file://main.py#L39)
- [main.py:115-123](file://main.py#L115-L123)
- [config.py:93-95](file://app/config.py#L93-L95)

### `--max-turns`

| 项目 | 说明 |
|---|---|
| 类型 | 整数 |
| 默认值 | 来自 `MAX_TURNS` |
| 作用 | 限制单次问答的最大 LLM 轮次 |
| 典型场景 | 防止模型陷入过多工具调用轮次 |

该参数会被写入配置覆盖项，最终传给 Agent 循环。

**章节来源**
- [main.py:40](file://main.py#L40)
- [main.py:118-119](file://main.py#L118-L119)
- [main.py:154](file://main.py#L154)
- [config.py:97-98](file://app/config.py#L97-L98)

### `--permissions`

| 项目 | 说明 |
|---|---|
| 类型 | 字符串 |
| 默认值 | 来自 `.env` 中的 `TOOL_PERMISSIONS` |
| 取值 | 逗号分隔的权限列表 |
| 作用 | 设置当前会话授予工具的权限 |
| 典型场景 | 演示权限拒绝、缩小授权范围、按身份下发权限 |

参数会被拆分为集合，并注入到 `ToolContext.permissions`。若未提供，则使用配置中的默认权限。

**章节来源**
- [main.py:41](file://main.py#L41)
- [main.py:135-137](file://main.py#L135-L137)
- [main.py:158-164](file://main.py#L158-L164)
- [config.py:102](file://app/config.py#L102)
- [tools_init.py:18-20](file://tools/__init__.py#L18-L20)

### `--disable-tool`

| 项目 | 说明 |
|---|---|
| 类型 | 可重复出现的字符串 |
| 默认值 | 空列表 |
| 作用 | 在启动时停用指定工具 |
| 典型场景 | 临时禁用某个工具、演示 `TOOL_DISABLED` 错误 |

多个 `--disable-tool` 会累积。若工具不存在，会打印警告。

**章节来源**
- [main.py:42](file://main.py#L42)
- [main.py:129-133](file://main.py#L129-L133)

### `--allow-high-risk`

| 项目 | 说明 |
|---|---|
| 类型 | 布尔开关 |
| 默认值 | 来自 `.env` 中的 `TOOL_ALLOW_HIGH_RISK` |
| 作用 | 允许执行 HIGH 或 CRITICAL 风险等级的工具 |
| 典型场景 | 演示高风险工具放行、调试风险审批逻辑 |

该开关会同时影响 `ToolPolicy` 与 `ToolContext.allow_high_risk`。

**章节来源**
- [main.py:43](file://main.py#L43)
- [main.py:139-140](file://main.py#L139-L140)
- [main.py:162](file://main.py#L162)
- [policy.py:17-21](file://tool_runtime/policy.py#L17-L21)
- [policy.py:70-78](file://tool_runtime/policy.py#L70-L78)
- [config.py:103](file://app/config.py#L103)

### `--log-file`

| 项目 | 说明 |
|---|---|
| 类型 | 字符串 |
| 默认值 | 来自 `.env` 中的 `LOG_FILE` |
| 作用 | 指定结构化日志输出路径 |
| 典型场景 | 将日志输出到自定义目录或文件 |

**章节来源**
- [main.py:44](file://main.py#L44)
- [main.py:120-121](file://main.py#L120-L121)
- [config.py:101](file://app/config.py#L101)

### `--trace`

| 项目 | 说明 |
|---|---|
| 类型 | 布尔开关 |
| 默认值 | 关闭 |
| 作用 | 打印 `snapshot_id`、`trace_id` 等更多细节 |
| 典型场景 | 调试快照一致性、追踪工具调用链路 |

开启后，事件打印器会在 `llm.turn` 事件中追加 `snapshot_id`。

**章节来源**
- [main.py:45](file://main.py#L45)
- [main.py:82-97](file://main.py#L82-L97)
- [main.py:155](file://main.py#L155)

### `--show-messages`

| 项目 | 说明 |
|---|---|
| 类型 | 布尔开关 |
| 默认值 | 关闭 |
| 作用 | 单次问答结束后打印完整对话消息序列 |
| 典型场景 | 调试 LLM 往返消息、检查 `role=tool` 消息顺序 |

该选项仅在非 REPL 模式下生效。

**章节来源**
- [main.py:46](file://main.py#L46)
- [main.py:305-307](file://main.py#L305-L307)

### 其他内部参数

| 参数 | 说明 |
|---|---|
| `--model` | 覆盖 `DEEPSEEK_MODEL` |
| `--max-turns` | 覆盖 `MAX_TURNS` |
| `--log-file` | 覆盖 `LOG_FILE` |

这些参数通过 `replace(settings, **overrides)` 合并进 `Settings`，再用于日志、数据库、注册表、策略、运行时与 Agent 循环。

**章节来源**
- [main.py:113-123](file://main.py#L113-L123)
- [config.py:42-68](file://app/config.py#L42-L68)

## REPL 内置命令

REPL 模式接受以 `/` 开头的命令。每条命令都会修改当前会话状态或输出诊断信息。

| 命令 | 作用 | 注意事项 |
|---|---|---|
| `/help` | 列出所有可用命令 | 首次进入 REPL 后可随时查看 |
| `/tools` | 列出工具名称、风险等级、权限、启用状态 | 启用状态变化会影响下一轮快照 |
| `/schema <name>` | 查看某工具下发给模型的 JSON Schema | 工具不存在时提示未找到 |
| `/disable <name>` | 运行期停用工具 | 下一轮 LLM 不再看到该工具 |
| `/enable <name>` | 重新启用工具 | 工具不存在时提示未找到 |
| `/permissions` | 查看当前权限 | 不带参数时显示当前权限与全部权限 |
| `/permissions a,b` | 重设当前会话权限 | 逗号分隔，空格会被忽略 |
| `/allow-high-risk` | 放行 HIGH 与 CRITICAL 工具 | 仅影响当前会话上下文 |
| `/trace` | 切换 trace 细节 | 会重建事件打印器 |
| `/messages` | 打印上一轮完整消息序列 | 尚无对话记录时提示为空 |
| `/exit` 或 `/quit` | 退出 REPL | 正常结束进程 |

```mermaid
flowchart TD
Input["REPL 输入行"] --> CheckSlash{"是否以 / 开头"}
CheckSlash --> |否| RunQuestion["执行普通问题"]
CheckSlash --> |是| Split["拆分命令与参数"]
Split --> Command{"命令类型"}
Command --> |"/help"| Help["打印命令清单"]
Command --> |"/tools"| Tools["列出工具描述"]
Command --> |"/schema"| Schema["输出工具 Schema"]
Command --> |"/disable"| Disable["registry.disable"]
Command --> |"/enable"| Enable["registry.enable"]
Command --> |"/permissions"| Perm["更新或查看权限"]
Command --> |"/allow-high-risk"| HighRisk["ctx.allow_high_risk = True"]
Command --> |"/trace"| Trace["切换 trace 并重建事件打印器"]
Command --> |"/messages"| Messages["打印 last_result.messages"]
Command --> |"/exit" 或 "/quit"| Exit["退出 REPL"]
Command --> |未知| Unknown["提示未知命令"]
```

**图表来源**
- [main.py:197-286](file://main.py#L197-L286)

**章节来源**
- [main.py:197-286](file://main.py#L197-L286)
- [README.md:71](file://README.md#L71)

## 依赖关系分析

CLI 的参数最终会映射到三个关键运行时对象：

- `ToolContext.permissions`：决定工具是否被允许调用。
- `ToolContext.allow_high_risk`：决定高风险工具是否需要显式审批。
- `ToolPolicy`：固定执行“权限 → 风险”的检查顺序。

```mermaid
classDiagram
class Settings {
+permissions
+allow_high_risk
+disabled_tools
+max_turns
+log_file
}
class ToolContext {
+permissions
+allow_high_risk
+principal
+session_id
}
class ToolPolicy {
+check_permission()
+check_risk()
+check()
}
class ToolRegistry {
+describe()
+get(name)
+disable(name)
+enable(name)
}
class ToolRuntime {
+execute(call, ctx, snapshot)
}
class AgentLoop {
+run(question, ctx)
}
Settings --> ToolContext : "注入权限与高风险标记"
ToolPolicy --> ToolContext : "检查权限与风险"
ToolRegistry --> ToolRuntime : "提供工具定义"
AgentLoop --> ToolRuntime : "执行工具调用"
```

**图表来源**
- [config.py:42-68](file://app/config.py#L42-L68)
- [policy.py:16-81](file://tool_runtime/policy.py#L16-L81)
- [main.py:113-166](file://main.py#L113-L166)

**章节来源**
- [policy.py:24-81](file://tool_runtime/policy.py#L24-L81)
- [main.py:113-166](file://main.py#L113-L166)
- [tools_init.py:23-53](file://tools/__init__.py#L23-L53)

## 性能与行为特征

CLI 的行为受以下因素影响：

- **轮次上限**：`--max-turns` 或 `MAX_TURNS` 限制单次问答的最大 LLM 轮次。
- **结果截断**：`max_result_chars` 控制工具结果最大字符数，超长时会标记 `truncated`。
- **超时**：工具执行有超时保护，超时返回结构化错误。
- **快照重建**：每轮 LLM 调用前重建工具快照，工具停用或 schema 变更会影响后续轮次。
- **串行执行**：并发工具调用按顺序串行执行，保证 `role=tool` 消息顺序稳定。

**章节来源**
- [main.py:118-119](file://main.py#L118-L119)
- [main.py:145](file://main.py#L145)
- [main.py:154](file://main.py#L154)
- [README.md:101-106](file://README.md#L101-L106)
- [README.md:131-133](file://README.md#L131-L133)

## 故障排查与调试技巧

### 常见问题与处理方式

| 现象 | 可能原因 | 建议操作 |
|---|---|---|
| 提示缺少 API Key | 未配置 `DEEPSEEK_API_KEY` 且未使用 `--offline` | 使用 `--offline` 或在 `.env` 中配置密钥 |
| 工具被禁用 | 启动参数或环境变量中启用了 `--disable-tool` 或 `TOOL_DISABLE` | 移除对应禁用项，或用 `/enable` 恢复 |
| 权限不足 | `--permissions` 未包含工具所需权限 | 增加对应权限，如 `tool.weather.read` 或 `tool.db.read` |
| 高风险工具被拒绝 | 未开启 `--allow-high-risk` 且未授予审批 | 使用 `--allow-high-risk` 或 `/allow-high-risk` |
| 参数校验失败 | 工具参数不符合 pydantic schema | 检查参数类型、枚举值与必填字段 |
| 工具调用超时 | 工具执行时间超过超时阈值 | 缩短查询、优化工具实现或增大超时 |
| 结果过长 | 超出 `max_result_chars` | 关注 `truncated` 标记，必要时调整配置 |

### 调试技巧

1. **使用 `--trace`**：打印 `snapshot_id` 与更多事件细节，便于定位快照漂移与工具调用链路。
2. **使用 `--show-messages`**：在非 REPL 模式下打印完整消息序列，检查 LLM 往返消息。
3. **使用 `/messages`**：在 REPL 中查看上一轮完整消息。
4. **使用 `/tools`**：确认工具名称、风险等级、权限与启用状态。
5. **使用 `/schema <name>`**：确认下发给模型的 JSON Schema。
6. **使用 `/permissions`**：查看当前权限与全部权限。
7. **使用 `/disable` 与 `/enable`**：动态调整工具可用性。
8. **观察统计输出**：轮次、工具调用次数、耗时与失败错误码。

**章节来源**
- [main.py:82-97](file://main.py#L82-L97)
- [main.py:184-194](file://main.py#L184-L194)
- [main.py:197-286](file://main.py#L197-L286)
- [main.py:305-307](file://main.py#L305-L307)
- [README.md:73-82](file://README.md#L73-L82)

## 结论

`main.py` 提供了清晰、可控的 CLI 接口，适合用于学习 Agent Tool Runtime 的执行流水线、权限与风险策略、快照机制以及结构化错误处理。推荐的学习路径是：

1. 先用 `--offline` 跑通离线闭环。
2. 再用 `--repl` 探索 `/tools`、`/schema`、`/permissions`、`/allow-high-risk`、`/trace`、`/messages`。
3. 用 `--disable-tool` 与 `--permissions` 模拟权限拒绝与工具禁用。
4. 用 `--trace` 与 `--show-messages` 深入调试 LLM 往返与工具调用链路。

**章节来源**
- [main.py:1-9](file://main.py#L1-L9)
- [main.py:33-47](file://main.py#L33-L47)
- [main.py:197-286](file://main.py#L197-L286)
- [README.md:53-82](file://README.md#L53-L82)