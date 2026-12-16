# Agent 编排系统

<cite>
**本文引用的文件**   
- [agent/loop.py](file://agent/loop.py)
- [tool_runtime/runtime.py](file://tool_runtime/runtime.py)
- [llm/base.py](file://llm/base.py)
- [llm/adapter.py](file://llm/adapter.py)
- [tool_runtime/models.py](file://tool_runtime/models.py)
- [tool_runtime/context.py](file://tool_runtime/context.py)
- [main.py](file://main.py)
- [README.md](file://README.md)
- [tests/test_agent_loop.py](file://tests/test_agent_loop.py)
</cite>

## 目录

1. [简介](#简介)
2. [项目结构](#项目结构)
3. [核心组件](#核心组件)
4. [架构总览](#架构总览)
5. [关键组件详解](#关键组件详解)
6. [依赖关系分析](#依赖关系分析)
7. [性能与稳定性特征](#性能与稳定性特征)
8. [故障排查指南](#故障排查指南)
9. [结论](#结论)
10. [附录：AgentLoop.run() 参数与返回值](#附录agentlooprun-参数与返回值)

## 简介

Agent 编排系统的目标是把“大模型想调用工具”这件事，从一次不确定的网络请求，变成一条受控、可审计、失败可解释的闭环流水线。系统在每一轮对话中维护消息序列，让 LLM 在需要事实时发起 `tool_call`，由 `ToolRuntime` 完成注册、快照一致性、参数校验、权限审批、风险控制和超时执行，再把结构化结果以 `role=tool` 消息回喂给 LLM，直到模型返回最终答案或达到最大轮次。

这套设计的关键约束包括：

- 模型只能看到工具契约，不能拿到实现引用。
- 工具执行只通过 `ToolRuntime.execute()` 一处入口进入。
- 所有错误统一为结构化结果，永不向上抛出未捕获异常。
- `tool_call_id` 从 LLM 到 `role=tool` 消息全程原样透传，保证配对合法。
- 每轮对话前重建工具快照，防止工具定义漂移。

## 项目结构

仓库按职责分层组织，依赖方向单向向下：

```mermaid
graph TB
A["命令行入口<br/>main.py"] --> B["Agent 编排层<br/>agent/loop.py"]
B --> C["LLM 适配层<br/>llm/adapter.py"]
B --> D["LLM 协议<br/>llm/base.py"]
B --> E["工具运行时<br/>tool_runtime/runtime.py"]
E --> F["工具契约与模型<br/>tool_runtime/models.py"]
E --> G["上下文与预算<br/>tool_runtime/context.py"]
E --> H["策略与校验<br/>tool_runtime/policy.py<br/>tool_runtime/validation.py"]
E --> I["注册表与日志<br/>tool_runtime/registry.py<br/>tool_runtime/logging_utils.py"]
J["示例工具<br/>tools/*.py"] --> I
K["测试用例<br/>tests/test_agent_loop.py"] --> B
K --> E
K --> C
```

**图表来源**   
- [main.py:20-30](file://main.py#L20-L30)
- [agent/loop.py:23-28](file://agent/loop.py#L23-L28)
- [tool_runtime/runtime.py:26-32](file://tool_runtime/runtime.py#L26-L32)
- [tool_runtime/models.py:1-8](file://tool_runtime/models.py#L1-L8)
- [tests/test_agent_loop.py:7-15](file://tests/test_agent_loop.py#L7-L15)

### 分层职责

| 层级 | 主要文件 | 职责 | 关键约束 |
|---|---|---|---|
| 契约层 | `tool_runtime/models.py` | 工具 schema、定义、快照、调用、结果、错误 | 零 IO；schema 是模型唯一可见视图 |
| 策略层 | `tool_runtime/validation.py`、`policy.py`、`context.py` | 参数校验、权限、风险、上下文 | 模型无法影响判定 |
| 执行层 | `tool_runtime/runtime.py` | 唯一执行入口 | 固定流水线顺序，失败结构化 |
| 适配层 | `llm/adapter.py`、`llm/base.py` | 消息转换、LLM 协议 | 不接触 Handler |
| 编排层 | `agent/loop.py` | 多轮闭环、max_turns、事件钩子 | 每轮重建快照 |
| 工具层 | `tools/*.py` | 具体业务实现 | 只实现查询逻辑 |
| 入口层 | `main.py` | CLI、REPL、装配 | 唯一异步运行点 |

**章节来源**   
- [README.md:11-23](file://README.md#L11-L23)
- [main.py:20-30](file://main.py#L20-L30)

## 核心组件

### AgentLoop：多轮对话编排器

`AgentLoop` 负责维护一轮或多轮对话的消息序列，控制 LLM 与工具之间的往返次数，并在每个阶段发出事件钩子。

它的工作流程可以概括为：

1. 初始化消息列表，包含 system 提示和用户输入。
2. 进入最多 `max_turns` 轮的循环。
3. 每轮先构建当前工具快照，再调用 LLM。
4. 如果 LLM 没有工具调用，则追加 assistant 文本并结束。
5. 如果有工具调用，则把 assistant 消息回填，执行工具，把 `role=tool` 结果追加进消息序列，继续下一轮。
6. 达到最大轮次时返回终止原因 `max_turns`。

**章节来源**   
- [agent/loop.py:55-139](file://agent/loop.py#L55-L139)

### ToolRuntime：工具执行的唯一入口

`ToolRuntime` 是项目中唯一调用 `Handler.handle()` 的地方。它把工具执行拆成固定步骤，任何一步失败都返回结构化 `ToolResultMessage`，而不是抛出异常。

执行顺序包括：

- 校验 `tool_call_id`。
- 从注册表解析工具。
- 检查工具是否启用。
- 校验快照一致性。
- 解析并校验参数。
- 检查权限。
- 检查风险等级。
- 带超时执行 handler。
- 序列化结果并截断超长内容。
- 记录结构化日志。

**章节来源**   
- [tool_runtime/runtime.py:1-16](file://tool_runtime/runtime.py#L1-L16)
- [tool_runtime/runtime.py:51-194](file://tool_runtime/runtime.py#L51-L194)

### LLM 协议与适配器

`llm/base.py` 定义了 LLM 客户端协议和响应数据结构，使具体厂商实现可以被替换。`llm/adapter.py` 负责在 OpenAI 风格消息与内部契约之间做双向转换。

适配器承担三项任务：

- 把 LLM 返回的 `tool_calls` 转换为 `ToolCall`，保留原始 `tool_call_id`。
- 构造 assistant 消息，有工具调用时必须原样回传。
- 把 `ToolResultMessage` 转换为 `role=tool` 消息。

**章节来源**   
- [llm/base.py:9-35](file://llm/base.py#L9-L35)
- [llm/adapter.py:1-8](file://llm/adapter.py#L1-L8)
- [llm/adapter.py:20-51](file://llm/adapter.py#L20-L51)

### 工具契约与消息模型

`tool_runtime/models.py` 定义了系统中最核心的数据模型：

- `ToolSchema`：模型能看到的工具契约。
- `ToolDefinition`：注册表持有的完整定义，含 handler 引用。
- `ToolSnapshot`：某一时刻的工具视图。
- `ToolCall`：由 LLM 发起的一次工具调用。
- `ToolResultMessage`：工具执行的结构化结果。
- `RiskLevel`：风险等级枚举。

其中 `ToolResultMessage.to_llm_message()` 是唯一回喂通道，要求 `tool_call_id` 与 assistant 消息中的 id 严格配对。

**章节来源**   
- [tool_runtime/models.py:1-8](file://tool_runtime/models.py#L1-L8)
- [tool_runtime/models.py:72-93](file://tool_runtime/models.py#L72-L93)
- [tool_runtime/models.py:136-156](file://tool_runtime/models.py#L136-L156)
- [tool_runtime/models.py:158-214](file://tool_runtime/models.py#L158-L214)

### 上下文与预算

`tool_runtime/context.py` 定义了 `ToolContext`，承载 trace_id、session_id、principal、权限、审批、高风险放行标志、结果长度限制和剩余时间预算。

每轮对话会派生新的 context，从而获得独立 trace_id，便于日志串联；同时保留权限和预算信息。

**章节来源**   
- [tool_runtime/context.py:1-5](file://tool_runtime/context.py#L1-L5)
- [tool_runtime/context.py:19-57](file://tool_runtime/context.py#L19-L57)

## 架构总览

下图展示 Agent 编排系统与 LLM、工具运行时之间的整体交互。

```mermaid
sequenceDiagram
participant User as "用户"
participant Main as "命令行入口 main.py"
participant Loop as "AgentLoop"
participant Registry as "ToolRegistry"
participant LLM as "LLMClient"
participant Runtime as "ToolRuntime"
participant Handler as "工具 Handler"
User->>Main : "输入问题"
Main->>Loop : "run(user_message, ctx)"
Loop->>Registry : "build_snapshot()"
Registry-->>Loop : "snapshot"
Loop->>LLM : "chat(messages, tools)"
alt "LLM 返回工具调用"
LLM-->>Loop : "LLMResponse(tool_calls)"
Loop->>Loop : "assistant_message(response)"
Loop->>Runtime : "execute_many(calls, ctx, snapshot)"
Runtime->>Runtime : "校验/权限/风险/超时"
Runtime->>Handler : "handle(args, ctx)"
Handler-->>Runtime : "结果"
Runtime-->>Loop : "ToolResultMessage[]"
Loop->>Loop : "to_llm_message() 追加 role=tool"
Loop->>LLM : "下一轮 chat"
else "LLM 返回最终答案"
LLM-->>Loop : "LLMResponse(content)"
Loop->>Loop : "追加 assistant 文本"
Loop-->>Main : "AgentRunResult"
end
```

**图表来源**   
- [main.py:183-194](file://main.py#L183-L194)
- [agent/loop.py:76-139](file://agent/loop.py#L76-L139)
- [tool_runtime/runtime.py:51-194](file://tool_runtime/runtime.py#L51-L194)
- [llm/adapter.py:35-51](file://llm/adapter.py#L35-L51)

## 关键组件详解

### AgentLoop 的多轮对话流程

`AgentLoop.run()` 的核心是一个最多 `max_turns` 次的 for 循环。每次迭代都会：

1. 构建当前工具快照。
2. 发出 `llm.turn` 事件。
3. 调用 LLM。
4. 若没有工具调用，则追加 assistant 文本、发出 `llm.final` 事件并返回成功结果。
5. 若有工具调用，则回填 assistant 消息、转换调用、发出 `tool.request` 事件、执行工具、追加 `role=tool` 消息、发出 `tool.result` 事件。
6. 若循环耗尽仍未得到最终答案，则返回 `max_turns` 终止原因。

```mermaid
flowchart TD
Start(["开始 run"]) --> Init["初始化 messages<br/>system + user"]
Init --> TurnLoop{"turn <= max_turns ?"}
TurnLoop --> |否| MaxTurns["返回 terminated_reason=max_turns"]
TurnLoop --> |是| Snapshot["构建工具快照"]
Snapshot --> EmitTurn["发出 llm.turn 事件"]
EmitTurn --> Chat["调用 LLM.chat"]
Chat --> HasCalls{"是否有 tool_calls ?"}
HasCalls --> |否| FinalAnswer["追加 assistant 文本<br/>发出 llm.final"]
FinalAnswer --> ReturnOk["返回 terminated_reason=final_answer"]
HasCalls --> |是| AssistantMsg["构造 assistant 消息"]
AssistantMsg --> ConvertCalls["to_tool_calls"]
ConvertCalls --> EmitRequest["发出 tool.request 事件"]
EmitRequest --> Execute["runtime.execute_many"]
Execute --> AppendTool["追加 role=tool 消息"]
AppendTool --> EmitResult["发出 tool.result 事件"]
EmitResult --> TurnLoop
```

**图表来源**   
- [agent/loop.py:76-139](file://agent/loop.py#L76-L139)

#### 轮次与终止语义

| 终止原因 | 含义 | 触发条件 |
|---|---|---|
| `final_answer` | 模型返回了不含工具调用的最终答案 | LLM 响应中没有 `tool_calls` |
| `max_turns` | 已达到最大轮次 | for 循环耗尽 |
| `llm_error` | LLM 调用失败 | 抛出 `LLMError` |

**章节来源**   
- [agent/loop.py:40-53](file://agent/loop.py#L40-L53)
- [agent/loop.py:84-139](file://agent/loop.py#L84-L139)

### LLM 与工具的闭环编排机制

闭环的关键在于三件事：

1. **tool_call 处理**：LLM 返回的 `tool_calls` 被转换为 `ToolCall`，并携带当前快照 id。
2. **role=tool 结果回喂**：`ToolResultMessage.to_llm_message()` 生成 `role=tool` 消息，`tool_call_id` 必须与 assistant 消息中的 id 一致。
3. **错误回喂**：即使工具执行失败，也会以结构化错误形式回喂给 LLM，让模型有机会修正参数或换城市重试。

```mermaid
sequenceDiagram
participant Loop as "AgentLoop"
participant Adapter as "llm.adapter"
participant Runtime as "ToolRuntime"
participant Models as "models.ToolResultMessage"
Loop->>Adapter : "to_tool_calls(response, snapshot_id)"
Adapter-->>Loop : "ToolCall[...]"
Loop->>Runtime : "execute_many(calls, ctx, snapshot)"
Runtime-->>Loop : "ToolResultMessage[...]"
Loop->>Models : "result.to_llm_message()"
Models-->>Loop : "role=tool 消息"
Loop->>Loop : "messages.extend(...)"
```

**图表来源**   
- [llm/adapter.py:20-32](file://llm/adapter.py#L20-L32)
- [tool_runtime/models.py:207-214](file://tool_runtime/models.py#L207-L214)
- [agent/loop.py:118-130](file://agent/loop.py#L118-L130)

### 事件钩子系统

`AgentLoop` 支持通过 `on_event` 注入自定义扩展点。当前内置事件包括：

| 事件名 | 触发时机 | 载荷关键字 |
|---|---|---|
| `llm.turn` | 每轮 LLM 调用前 | `turn`、`snapshot_id`、`tools` |
| `tool.request` | 工具执行前 | `turn`、`calls` |
| `tool.result` | 工具执行后 | `turn`、`results` |
| `llm.final` | 得到最终答案 | `turn`、`content` |

CLI 通过 `make_event_printer()` 把这些事件打印到控制台，便于调试。生产环境可以把 `on_event` 接入日志系统、指标上报或告警服务。

**章节来源**   
- [agent/loop.py:37-75](file://agent/loop.py#L37-L75)
- [main.py:82-97](file://main.py#L82-L97)

### 消息序列化格式与 ID 配对机制

消息序列遵循 OpenAI 风格的 role/content/tool_calls 结构：

- `system`：系统提示。
- `user`：用户输入。
- `assistant`：模型回复；有工具调用时包含 `tool_calls`。
- `tool`：工具结果；必须包含 `tool_call_id`。

ID 配对规则如下：

- LLM 返回的 `tool_calls[].id` 会被原样保留为 `ToolCall.tool_call_id`。
- assistant 消息中的 `tool_calls[].id` 必须与后续 `role=tool` 消息的 `tool_call_id` 完全一致。
- 快照 id 随每轮变化，用于检测工具定义漂移。

```mermaid
erDiagram
MESSAGE {
string role
string content
array tool_calls
string tool_call_id
string name
}
TOOL_CALL {
string id
string type
object function
}
FUNCTION {
string name
string arguments
}
MESSAGE ||--o{ TOOL_CALL : "assistant 消息包含"
TOOL_CALL ||--|| FUNCTION : "function 字段"
```

**图表来源**   
- [llm/adapter.py:35-47](file://llm/adapter.py#L35-L47)
- [tool_runtime/models.py:207-214](file://tool_runtime/models.py#L207-L214)

### ToolRuntime 的错误处理策略

`ToolRuntime.execute()` 采用“永不向上抛异常”的策略。所有失败都被包装为 `ToolError`，并最终转为 `ToolResultMessage(ok=False)`。

常见错误码及含义：

| 错误码 | 含义 | 是否可重试 |
|---|---|---|
| `INTERNAL_ERROR` | 内部错误或缺失必要字段 | 否 |
| `TOOL_NOT_FOUND` | 工具未注册 | 否 |
| `TOOL_DISABLED` | 工具已停用或不在快照中 | 否 |
| `SCHEMA_MISMATCH` | 参数契约已变更 | 否 |
| `INVALID_ARGUMENTS` | 参数校验失败 | 是 |
| `PERMISSION_DENIED` | 权限不足 | 否 |
| `RISK_NOT_APPROVED` | 高风险未审批 | 否 |
| `TIMEOUT` | 执行超时 | 是 |
| `BUSINESS_ERROR` | 业务失败 | 视实现而定 |
| `HANDLER_ERROR` | 未捕获异常或结果不可序列化 | 否 |

**章节来源**   
- [tool_runtime/runtime.py:51-194](file://tool_runtime/runtime.py#L51-L194)
- [tool_runtime/runtime.py:252-315](file://tool_runtime/runtime.py#L252-L315)

### 与 ToolRuntime 和 LLM 适配器的集成方式

`AgentLoop` 不直接操作 `Handler`，也不直接访问注册表中的 `ToolDefinition`。它只通过以下接口协作：

- 通过 `ToolRegistry.build_snapshot()` 获取模型可见的工具视图。
- 通过 `LLMClient.chat()` 发起对话。
- 通过 `ToolRuntime.execute_many()` 执行工具调用。
- 通过 `llm.adapter` 完成消息转换。

这种设计保证了：

- 模型侧结构不包含任何 callable。
- 工具执行路径唯一且可审计。
- 错误统一结构化。
- 快照漂移可检测。

**章节来源**   
- [agent/loop.py:23-28](file://agent/loop.py#L23-L28)
- [agent/loop.py:84-130](file://agent/loop.py#L84-L130)
- [tool_runtime/runtime.py:1-16](file://tool_runtime/runtime.py#L1-L16)

## 依赖关系分析

```mermaid
graph LR
Loop["agent/loop.py"] --> Adapter["llm/adapter.py"]
Loop --> Base["llm/base.py"]
Loop --> Context["tool_runtime/context.py"]
Loop --> Models["tool_runtime/models.py"]
Loop --> Registry["tool_runtime/registry.py"]
Loop --> Runtime["tool_runtime/runtime.py"]
Runtime --> Context
Runtime --> Errors["tool_runtime/errors.py"]
Runtime --> Logging["tool_runtime/logging_utils.py"]
Runtime --> Policy["tool_runtime/policy.py"]
Runtime --> Validation["tool_runtime/validation.py"]
Runtime --> Registry
Runtime --> Models
Adapter --> Base
Adapter --> Models
```

**图表来源**   
- [agent/loop.py:23-28](file://agent/loop.py#L23-L28)
- [tool_runtime/runtime.py:26-32](file://tool_runtime/runtime.py#L26-L32)
- [llm/adapter.py:15-17](file://llm/adapter.py#L15-L17)

### 耦合与内聚

- `AgentLoop` 与 `ToolRuntime`、`LLMClient`、`ToolRegistry` 解耦，仅依赖抽象协议。
- `ToolRuntime` 集中持有执行策略，内聚度高。
- `llm/adapter.py` 只处理消息结构，不接触业务逻辑。
- `tool_runtime/models.py` 作为契约层，避免反向依赖。

### 外部依赖与集成点

- LLM 客户端通过 `LLMClient` 协议接入，可替换为 DeepSeek、Fake 或其他实现。
- 工具通过 `Handler` 协议注册，由 `ToolRegistry` 管理。
- CLI 通过 `main.py` 装配配置、日志、数据库、策略和上下文。

**章节来源**   
- [llm/base.py:31-35](file://llm/base.py#L31-L35)
- [tool_runtime/models.py:42-54](file://tool_runtime/models.py#L42-L54)
- [main.py:113-166](file://main.py#L113-L166)

## 性能与稳定性特征

### 性能特征

- 并发工具调用按 `tool_calls` 顺序串行执行，保证 `role=tool` 消息顺序稳定。
- 每轮对话前重建快照，避免使用过期 schema。
- 结果超长会被截断，默认上限由配置决定。
- 工具执行带超时保护，防止长时间阻塞。
- 上下文提供剩余预算，可在超限时裁剪执行时间。

### 稳定性特征

- 所有工具执行失败都返回结构化结果，不会中断整个对话。
- 未捕获异常被降级为 `HANDLER_ERROR`，堆栈不外泄。
- 快照一致性检查可发现工具定义漂移。
- `tool_call_id` 缺失会立即返回 `INTERNAL_ERROR`。
- 工具停用后仍会返回明确错误，而不是崩溃。

**章节来源**   
- [README.md:129-134](file://README.md#L129-L134)
- [tool_runtime/runtime.py:133-169](file://tool_runtime/runtime.py#L133-L169)
- [tool_runtime/runtime.py:209-236](file://tool_runtime/runtime.py#L209-L236)

## 故障排查指南

### 常见问题定位

| 现象 | 可能原因 | 排查方法 |
|---|---|---|
| 模型一直调用工具但得不到答案 | 工具反复失败或参数不正确 | 查看 `tool.result` 事件中的错误码和 details |
| 出现 `TOOL_DISABLED` | 工具被停用或不在快照中 | 使用 `/tools` 查看启停状态 |
| 出现 `PERMISSION_DENIED` | 当前上下文缺少所需权限 | 使用 `/permissions` 查看授权 |
| 出现 `RISK_NOT_APPROVED` | 高风险工具未审批 | 使用 `/allow-high-risk` 或注入审批 |
| 出现 `TIMEOUT` | 工具执行过慢 | 调整超时或优化 handler |
| 出现 `SCHEMA_MISMATCH` | 工具参数契约变更 | 重新注册工具并重建快照 |
| 出现 `INVALID_ARGUMENTS` | JSON 或类型校验失败 | 检查 `details.errors[].path` |

### 调试建议

1. 使用 `--trace` 打印 `snapshot_id` 和 `trace_id`。
2. 使用 `--show-messages` 打印完整消息序列。
3. 在 REPL 中使用 `/messages` 查看上一轮消息。
4. 使用 `/schema <name>` 查看下发给模型的 JSON Schema。
5. 使用 `/disable` 和 `/enable` 切换工具状态。
6. 观察 `logs/agent.log` 中的结构化日志事件。

**章节来源**   
- [main.py:34-47](file://main.py#L34-L47)
- [main.py:82-97](file://main.py#L82-L97)
- [main.py:197-285](file://main.py#L197-L285)
- [README.md:101-107](file://README.md#L101-L107)

### 测试覆盖的关键场景

测试覆盖了完整闭环消息序列、tool_call_id 配对、错误回喂、工具停用、最大轮次限制以及适配器往返。这些用例可以直接作为理解 AgentLoop 行为的参考。

**章节来源**   
- [tests/test_agent_loop.py:27-56](file://tests/test_agent_loop.py#L27-L56)
- [tests/test_agent_loop.py:70-122](file://tests/test_agent_loop.py#L70-L122)

## 结论

Agent 编排系统通过 `AgentLoop` 把 LLM 与工具运行时连接成一个可控闭环。它在每轮对话中维护消息序列，严格控制 `max_turns`，并通过 `ToolRuntime` 保证工具执行的安全性和可解释性。事件钩子提供了扩展点，快照机制防止定义漂移，结构化错误让模型具备自我修复能力。对于使用者而言，最实用的入口是 `AgentLoop.run()`，它返回包含答案、消息序列、工具结果、轮次、终止原因和耗时的 `AgentRunResult`。

## 附录：AgentLoop.run() 参数与返回值

### 参数说明

| 参数 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `user_message` | `str` | 必填 | 用户本轮输入 |
| `ctx` | `ToolContext` | 必填 | 主体、权限、审批、预算等上下文 |

### 返回值说明

`AgentLoop.run()` 返回 `AgentRunResult`，字段如下：

| 字段 | 类型 | 说明 |
|---|---|---|
| `answer` | `str` | 最终答案或终止提示 |
| `messages` | `list[dict]` | 完整消息序列 |
| `tool_results` | `list[ToolResultMessage]` | 所有工具调用结果 |
| `turns` | `int` | 实际使用的轮次 |
| `terminated_reason` | `str` | `final_answer`、`max_turns`、`llm_error` |
| `llm_error` | `str \| None` | LLM 错误详情 |
| `elapsed_ms` | `float` | 总耗时毫秒 |
| `ok` | `bool` | 是否为最终答案 |

**章节来源**   
- [agent/loop.py:40-53](file://agent/loop.py#L40-L53)
- [agent/loop.py:76-139](file://agent/loop.py#L76-L139)

### 完整对话流程示例

以下示例基于测试脚本，展示两轮对话如何完成天气与数据库查询：

1. 第一轮：LLM 返回两个 `tool_calls`，分别查询天气和用户数。
2. 第二轮：LLM 返回最终答案，不再调用工具。
3. 消息序列顺序为 `system`、`user`、`assistant`、`tool`、`tool`、`assistant`。
4. assistant 消息中的 `tool_calls[].id` 与后续 `role=tool` 消息的 `tool_call_id` 严格对应。

**章节来源**   
- [tests/test_agent_loop.py:27-56](file://tests/test_agent_loop.py#L27-L56)

### 错误回喂示例

当工具返回业务失败时，`role=tool` 消息中的 `content` 包含结构化错误。模型在下一轮可以看到该错误，并尝试修正参数或更换城市。

**章节来源**   
- [tests/test_agent_loop.py:70-89](file://tests/test_agent_loop.py#L70-L89)

### 最大轮次限制示例

当 LLM 持续返回工具调用而不收敛时，`AgentLoop` 会在达到 `max_turns` 后停止，并返回 `terminated_reason="max_turns"`。

**章节来源**   
- [tests/test_agent_loop.py:106-111](file://tests/test_agent_loop.py#L106-L111)