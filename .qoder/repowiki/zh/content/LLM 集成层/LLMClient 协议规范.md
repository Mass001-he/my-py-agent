# LLMClient 协议规范

<cite>
**本文引用的文件**   
- [llm/base.py](file://llm/base.py)
- [llm/adapter.py](file://llm/adapter.py)
- [llm/deepseek.py](file://llm/deepseek.py)
- [llm/fake.py](file://llm/fake.py)
- [tool_runtime/models.py](file://tool_runtime/models.py)
- [README.md](file://README.md)
</cite>

## 目录

1. [简介](#简介)
2. [项目结构](#项目结构)
3. [核心组件](#核心组件)
4. [架构总览](#架构总览)
5. [详细组件分析](#详细组件分析)
6. [依赖关系分析](#依赖关系分析)
7. [性能与可用性考虑](#性能与可用性考虑)
8. [故障排查指南](#故障排查指南)
9. [结论](#结论)
10. [附录：自定义客户端实现步骤](#附录自定义客户端实现步骤)

## 简介

本规范定义 `LLMClient` 协议，用于把“模型对话”抽象为与具体厂商解耦的异步接口。该协议的核心目标是：

- 让上层 Agent 只依赖 `chat(messages, tools)` 这一稳定契约，而不关心底层是 DeepSeek、OpenAI 还是离线 Fake 客户端。
- 用统一的数据类表达模型返回内容、工具调用、用量和结束原因。
- 用统一的异常类型收敛网络、鉴权、限流等外部错误。
- 通过适配器层完成 OpenAI 风格消息与内部契约之间的双向转换。

该协议位于 `llm` 包中，由 `base.py` 定义契约和数据类，`deepseek.py` 提供真实厂商实现，`fake.py` 提供离线演示实现，`adapter.py` 负责消息与契约之间的适配。

**本节来源**
- [llm/base.py:1-36](file://llm/base.py#L1-L36)
- [README.md:1-22](file://README.md#L1-L22)

## 项目结构

`llm` 包围绕“协议 + 适配 + 实现”组织：

- `llm/base.py`：定义 `LLMClient` 协议、`LLMResponse`、`LLMToolCall`、`LLMError`。
- `llm/adapter.py`：在 LLM 响应、助手消息、工具消息之间做结构化转换。
- `llm/deepseek.py`：基于 OpenAI 兼容接口的 DeepSeek 客户端实现。
- `llm/fake.py`：零网络的离线脚本化客户端，便于测试和演示。

```mermaid
graph TB
Base["llm/base.py<br/>协议与数据类"] --> Adapter["llm/adapter.py<br/>消息与契约适配"]
Base --> DeepSeek["llm/deepseek.py<br/>DeepSeek 客户端"]
Base --> Fake["llm/fake.py<br/>离线 Fake 客户端"]
Adapter --> ToolModels["tool_runtime/models.py<br/>ToolCall / ToolResultMessage"]
DeepSeek --> Adapter
Fake --> Base
```

**图表来源**
- [llm/base.py:1-36](file://llm/base.py#L1-L36)
- [llm/adapter.py:1-78](file://llm/adapter.py#L1-L78)
- [llm/deepseek.py:1-67](file://llm/deepseek.py#L1-L67)
- [llm/fake.py:1-65](file://llm/fake.py#L1-L65)
- [tool_runtime/models.py:158-214](file://tool_runtime/models.py#L158-L214)

**本节来源**
- [llm/base.py:1-36](file://llm/base.py#L1-L36)
- [llm/adapter.py:1-78](file://llm/adapter.py#L1-L78)
- [llm/deepseek.py:1-67](file://llm/deepseek.py#L1-L67)
- [llm/fake.py:1-65](file://llm/fake.py#L1-L65)
- [tool_runtime/models.py:1-219](file://tool_runtime/models.py#L1-L219)

## 核心组件

### LLMClient 协议

`LLMClient` 是一个使用 `typing.Protocol` 声明的运行时可检查协议，表示“一个支持异步聊天调用的 LLM 客户端”。它要求实现者提供：

- `name`：客户端名称字符串，例如 `"deepseek"` 或 `"fake"`。
- `chat(messages, tools=None)`：异步方法，接收消息列表和可选的工具定义，返回 `LLMResponse`。

这种设计的好处是：上层代码只需要知道 `chat` 的签名和返回值语义，就可以替换任意符合协议的客户端。

**本节来源**
- [llm/base.py:31-36](file://llm/base.py#L31-L36)

### LLMResponse 数据类

`LLMResponse` 表示一次 LLM 调用返回的统一结果。字段含义如下：

| 字段 | 作用 | 数据类型 | 说明 |
|---|---|---|---|
| `content` | 模型文本回复 | `str | None` | 当模型没有发起工具调用时，通常携带自然语言内容。 |
| `tool_calls` | 模型发起的工具调用列表 | `list[LLMToolCall]` | 当模型需要调用外部工具时，会填充该字段。 |
| `model` | 实际使用的模型名 | `str` | 默认空字符串；实现方应尽可能回填真实模型名。 |
| `finish_reason` | 结束原因 | `str | None` | 例如正常结束、达到最大长度、被截断等。 |
| `usage` | 用量统计 | `dict[str, Any] | None` | 常见包含提示词 token、补全 token、总 token 等信息。 |

该数据类是 LLM 层与上层 Agent 之间的稳定边界。上层不应直接依赖某个厂商 SDK 的原始对象。

**本节来源**
- [llm/base.py:18-25](file://llm/base.py#L18-L25)

### LLMToolCall 数据类

`LLMToolCall` 表示模型发起的一次工具调用请求，对应 OpenAI 风格 `tool_calls` 中的单项：

| 字段 | 作用 | 数据类型 | 说明 |
|---|---|---|---|
| `id` | 工具调用标识 | `str` | 必须与后续 `role=tool` 消息中的 `tool_call_id` 配对。 |
| `name` | 工具名 | `str` | 对应注册表中的工具名。 |
| `arguments` | 参数 JSON 字符串 | `str` | 由模型生成，需经 Runtime 校验后交给 Handler。 |

该结构体被设计为不可变数据类，便于在日志、快照和调试输出中安全传递。

**本节来源**
- [llm/base.py:9-16](file://llm/base.py#L9-L16)

### LLMError 异常类

`LLMError` 继承自 `RuntimeError`，用于统一表示 LLM 调用失败。典型场景包括：

- 网络异常
- API Key 无效或鉴权失败
- 限流或配额不足
- 厂商返回空的 `choices`
- 其他无法归入业务层的调用失败

上层捕获 `LLMError` 即可区分“外部 LLM 调用失败”和“工具执行失败”，避免把网络错误误判为业务错误。

**本节来源**
- [llm/base.py:27-29](file://llm/base.py#L27-L29)

## 架构总览

下图展示 LLM 协议在整体系统中的位置：Agent 层通过 `LLMClient.chat` 发起对话，适配器负责消息格式转换，具体客户端负责与厂商 SDK 交互，工具执行则由 `tool_runtime` 层完成。

```mermaid
sequenceDiagram
participant Agent as "Agent 层"
participant Client as "LLMClient 实现"
participant Adapter as "llm.adapter"
participant Vendor as "厂商 SDK"
participant Runtime as "tool_runtime"
Agent->>Client : "chat(messages, tools)"
Client->>Vendor : "发送模型请求"
Vendor-->>Client : "返回原始响应"
Client->>Adapter : "解析 tool_calls"
Adapter-->>Client : "LLMToolCall 列表"
Client-->>Agent : "LLMResponse"
Agent->>Runtime : "执行工具调用"
Runtime-->>Agent : "ToolResultMessage"
Agent->>Client : "下一轮 chat(含 role=tool 消息)"
```

**图表来源**
- [llm/base.py:31-36](file://llm/base.py#L31-L36)
- [llm/adapter.py:20-70](file://llm/adapter.py#L20-L70)
- [llm/deepseek.py:33-66](file://llm/deepseek.py#L33-L66)
- [tool_runtime/models.py:158-214](file://tool_runtime/models.py#L158-L214)

## 详细组件分析

### LLMClient 协议设计

`LLMClient` 使用 `@runtime_checkable` 装饰，使协议可以在运行时进行类型检查。协议只暴露最小必要能力：

- `name`：用于日志、配置、选择客户端。
- `chat(messages, tools=None)`：唯一对外方法。

这种极简协议降低了耦合度，也让 `FakeLLMClient` 能够完全替代真实客户端进行测试。

```mermaid
classDiagram
class LLMClient {
<<protocol>>
+string name
+chat(messages, tools) LLMResponse
}
class DeepSeekClient {
+string name
+__init__(settings, logger)
+chat(messages, tools) LLMResponse
}
class FakeLLMClient {
+string name
+__init__(script, default_content)
+chat(messages, tools) LLMResponse
}
class LLMResponse {
+string content
+list tool_calls
+string model
+string finish_reason
+dict usage
}
class LLMToolCall {
+string id
+string name
+string arguments
}
class LLMError {
<<exception>>
}
LLMClient <|.. DeepSeekClient : "实现"
LLMClient <|.. FakeLLMClient : "实现"
LLMResponse --> LLMToolCall : "包含"
```

**图表来源**
- [llm/base.py:9-36](file://llm/base.py#L9-L36)
- [llm/deepseek.py:17-66](file://llm/deepseek.py#L17-L66)
- [llm/fake.py:11-30](file://llm/fake.py#L11-L30)

**本节来源**
- [llm/base.py:31-36](file://llm/base.py#L31-L36)
- [llm/deepseek.py:17-66](file://llm/deepseek.py#L17-L66)
- [llm/fake.py:11-30](file://llm/fake.py#L11-L30)

### LLMResponse 字段语义

`LLMResponse` 的设计遵循“单一职责 + 可扩展”的原则：

- `content` 与 `tool_calls` 互斥倾向明显：文本回复时通常只有 `content`；工具调用时通常只有 `tool_calls`。
- `model` 允许上游记录实际生效的模型名，便于审计和回滚。
- `finish_reason` 帮助上层判断是否需要重试、截断或终止对话。
- `usage` 以字典形式保留用量信息，不强制固定键名，便于兼容不同厂商。

适配器层会把 `LLMResponse` 转换为下游需要的消息结构，因此 `LLMResponse` 是协议层最重要的中间数据结构。

**本节来源**
- [llm/base.py:18-25](file://llm/base.py#L18-L25)
- [llm/adapter.py:35-47](file://llm/adapter.py#L35-L47)

### LLMToolCall 与工具调用链路

`LLMToolCall` 是模型到工具执行之间的桥梁。其关键约束是：

- `id` 必须稳定透传到 `role=tool` 消息。
- `name` 必须与注册表中的工具名一致。
- `arguments` 是 JSON 字符串，不能直接当作 Python 对象使用。

适配器层负责把 SDK 返回的消息对象转换为 `LLMToolCall`，并在构造助手消息时原样回填 `tool_calls`，保证下一轮对话合法。

```mermaid
flowchart TD
Start(["收到模型响应"]) --> HasContent{"是否包含文本内容?"}
HasContent --> |是| KeepContent["保留 content"]
HasContent --> |否| ClearContent["content 为空"]
KeepContent --> HasCalls{"是否包含 tool_calls?"}
ClearContent --> HasCalls
HasCalls --> |是| BuildCalls["构建 LLMToolCall 列表"]
HasCalls --> |否| ReturnResponse["返回 LLMResponse"]
BuildCalls --> ReturnResponse
ReturnResponse --> End(["协议层完成"])
```

**图表来源**
- [llm/adapter.py:54-70](file://llm/adapter.py#L54-L70)
- [llm/base.py:9-25](file://llm/base.py#L9-L25)

**本节来源**
- [llm/base.py:9-16](file://llm/base.py#L9-L16)
- [llm/adapter.py:20-70](file://llm/adapter.py#L20-L70)
- [tool_runtime/models.py:158-167](file://tool_runtime/models.py#L158-L167)

### LLMError 错误处理策略

`LLMError` 的职责是“向上冒泡外部调用失败”。在 DeepSeek 客户端中，SDK 抛出的异常会被统一包装为 `LLMError`，并附带原始异常类型和消息。此外，如果厂商返回空的 `choices`，也会抛出 `LLMError`。

建议的错误处理原则：

- 在客户端层捕获 SDK 异常，转换为 `LLMError`。
- 在上层按 `LLMError` 分类处理，而不是直接捕获通用异常。
- 不要把工具执行错误混同为 `LLMError`；工具错误应由 `tool_runtime` 的结构化错误表达。

**本节来源**
- [llm/base.py:27-29](file://llm/base.py#L27-L29)
- [llm/deepseek.py:44-51](file://llm/deepseek.py#L44-L51)

### DeepSeek 客户端实现

`DeepSeekClient` 实现了 `LLMClient` 协议，主要逻辑包括：

1. 从配置读取 API Key、Base URL、模型名、超时和重试策略。
2. 构造异步 OpenAI 客户端。
3. 组装 `chat.completions.create` 的参数。
4. 调用 SDK 并捕获异常。
5. 解析 `choices[0].message` 中的内容和工具调用。
6. 构造 `LLMResponse` 并返回。

```mermaid
sequenceDiagram
participant Caller as "调用方"
participant Client as "DeepSeekClient"
participant SDK as "AsyncOpenAI"
participant Parser as "adapter.parse_tool_calls"
Caller->>Client : "chat(messages, tools)"
Client->>Client : "组装 kwargs"
Client->>SDK : "chat.completions.create(**kwargs)"
SDK-->>Client : "completion 对象"
Client->>Parser : "解析 message"
Parser-->>Client : "content 和 tool_calls"
Client->>Client : "构造 LLMResponse"
Client-->>Caller : "LLMResponse"
```

**图表来源**
- [llm/deepseek.py:17-66](file://llm/deepseek.py#L17-L66)
- [llm/adapter.py:54-70](file://llm/adapter.py#L54-L70)

**本节来源**
- [llm/deepseek.py:1-67](file://llm/deepseek.py#L1-L67)
- [llm/adapter.py:54-70](file://llm/adapter.py#L54-L70)

### FakeLLMClient 离线实现

`FakeLLMClient` 用于离线演示和单元测试。其行为特点：

- 按顺序消费预设脚本。
- 每次 `chat` 都会记录收到的 `messages` 和 `tools`。
- 脚本用尽后返回默认内容。
- 提供辅助函数构造带工具调用的响应。

这使得测试可以验证完整链路，包括工具调用、消息回喂、多轮对话和适配器往返。

**本节来源**
- [llm/fake.py:1-65](file://llm/fake.py#L1-L65)

### 适配器层的关键职责

适配器层不接触 Handler，只负责消息结构与契约之间的转换。核心函数包括：

- `to_tool_calls`：把 `LLMResponse.tool_calls` 转换为 `ToolCall`。
- `assistant_message`：构造 `role=assistant` 消息，有工具调用时必须原样回填。
- `tool_messages`：把 `ToolResultMessage` 转为 `role=tool` 消息。
- `parse_tool_calls`：把 SDK 消息对象解析为 `content` 和 `LLMToolCall` 列表。

```mermaid
flowchart LR
Response["LLMResponse"] --> ToToolCalls["to_tool_calls"]
Response --> AssistantMsg["assistant_message"]
Result["ToolResultMessage"] --> ToolMsgs["tool_messages"]
RawMessage["SDK 消息对象"] --> ParseCalls["parse_tool_calls"]
ToToolCalls --> ToolCall["ToolCall"]
AssistantMsg --> AssistantDict["assistant 消息"]
ToolMsgs --> ToolDict["tool 消息"]
ParseCalls --> Calls["LLMToolCall 列表"]
```

**图表来源**
- [llm/adapter.py:20-70](file://llm/adapter.py#L20-L70)
- [tool_runtime/models.py:158-214](file://tool_runtime/models.py#L158-L214)

**本节来源**
- [llm/adapter.py:1-78](file://llm/adapter.py#L1-L78)
- [tool_runtime/models.py:158-214](file://tool_runtime/models.py#L158-L214)

## 依赖关系分析

`llm` 包的依赖方向是单向的：

- `llm/base.py` 不依赖其他模块。
- `llm/adapter.py` 依赖 `tool_runtime.models` 和 `llm.base`。
- `llm/deepseek.py` 依赖 `app.config`、`llm.adapter`、`llm.base`。
- `llm/fake.py` 仅依赖 `llm.base`。

```mermaid
graph LR
Base["llm/base.py"] --> Adapter["llm/adapter.py"]
Base --> DeepSeek["llm/deepseek.py"]
Base --> Fake["llm/fake.py"]
Adapter --> ToolModels["tool_runtime/models.py"]
DeepSeek --> Adapter
```

**图表来源**
- [llm/base.py:1-36](file://llm/base.py#L1-L36)
- [llm/adapter.py:1-78](file://llm/adapter.py#L1-L78)
- [llm/deepseek.py:1-67](file://llm/deepseek.py#L1-L67)
- [llm/fake.py:1-65](file://llm/fake.py#L1-L65)
- [tool_runtime/models.py:1-219](file://tool_runtime/models.py#L1-L219)

**本节来源**
- [llm/base.py:1-36](file://llm/base.py#L1-L36)
- [llm/adapter.py:1-78](file://llm/adapter.py#L1-L78)
- [llm/deepseek.py:1-67](file://llm/deepseek.py#L1-L67)
- [llm/fake.py:1-65](file://llm/fake.py#L1-L65)
- [tool_runtime/models.py:1-219](file://tool_runtime/models.py#L1-L219)

## 性能与可用性考虑

- **延迟导入 SDK**：DeepSeek 客户端在 `__init__` 中延迟导入 `openai.AsyncOpenAI`，以便离线模式不需要构造网络客户端。
- **超时与重试**：客户端传入 `timeout` 和 `max_retries`，避免长时间阻塞。
- **温度控制**：示例中使用较低温度，减少工具调用时的随机性。
- **工具调用顺序**：工具调用按 `tool_calls` 顺序串行执行，保证 `role=tool` 消息顺序稳定。
- **用量统计**：`usage` 以字典形式返回，便于监控但不强绑定键名。
- **离线优先**：Fake 客户端可在无网络环境下验证完整链路。

**本节来源**
- [llm/deepseek.py:20-31](file://llm/deepseek.py#L20-L31)
- [llm/deepseek.py:33-66](file://llm/deepseek.py#L33-L66)
- [llm/fake.py:1-65](file://llm/fake.py#L1-L65)
- [README.md:108-134](file://README.md#L108-L134)

## 故障排查指南

### 常见问题

| 现象 | 可能原因 | 排查方向 |
|---|---|---|
| 抛出 `LLMError` | 网络、鉴权、限流或 SDK 异常 | 检查 API Key、Base URL、配额和网络连通性 |
| 返回空 `choices` | 厂商未返回有效结果 | 检查输入消息、工具定义和模型配置 |
| 工具调用失败 | 参数非法、权限不足、风险未审批、超时 | 查看 `tool_runtime` 的结构化错误码 |
| 下一轮对话报 400 | assistant 消息缺少 `tool_calls` | 确认适配器已回填 `tool_calls` |
| 离线测试行为不符合预期 | 脚本耗尽或未正确构造 `LLMToolCall` | 检查 `FakeLLMClient` 脚本和辅助函数 |

### 错误分类建议

- 外部 LLM 调用失败：捕获 `LLMError`。
- 工具执行失败：读取 `ToolResultMessage.ok` 和错误码。
- 参数校验失败：关注 `INVALID_ARGUMENTS` 及 `details.errors`。
- 权限或风险拒绝：关注 `PERMISSION_DENIED`、`RISK_NOT_APPROVED`。
- 超时：关注 `TIMEOUT`，并可结合 `retryable` 决定是否重试。

**本节来源**
- [llm/base.py:27-29](file://llm/base.py#L27-L29)
- [llm/deepseek.py:44-51](file://llm/deepseek.py#L44-L51)
- [llm/adapter.py:35-47](file://llm/adapter.py#L35-L47)
- [tool_runtime/models.py:169-214](file://tool_runtime/models.py#L169-L214)
- [README.md:30-52](file://README.md#L30-L52)

## 结论

`LLMClient` 协议通过最小接口、统一数据类和统一异常，把 LLM 调用从具体厂商实现中解耦出来。`LLMResponse`、`LLMToolCall`、`LLMError` 共同构成协议层的核心契约；`adapter` 层负责消息往返；`deepseek` 和 `fake` 分别覆盖线上与离线场景。遵循本规范可以实现稳定的 Agent 编排，同时保持对工具执行、权限、风险和错误的清晰边界。

**本节来源**
- [llm/base.py:1-36](file://llm/base.py#L1-L36)
- [llm/adapter.py:1-78](file://llm/adapter.py#L1-L78)
- [llm/deepseek.py:1-67](file://llm/deepseek.py#L1-L67)
- [llm/fake.py:1-65](file://llm/fake.py#L1-L65)
- [tool_runtime/models.py:1-219](file://tool_runtime/models.py#L1-L219)

## 附录：自定义客户端实现步骤

要实现自定义 LLM 客户端，建议按以下步骤操作：

1. 新建一个类并实现 `LLMClient` 协议。
2. 设置 `name` 属性，便于日志和配置识别。
3. 实现 `async def chat(self, messages, tools=None)`。
4. 调用厂商 SDK 时，把异常统一包装为 `LLMError`。
5. 解析响应中的文本内容和工具调用。
6. 构造 `LLMResponse`，尽量回填 `model`、`finish_reason` 和 `usage`。
7. 如需与现有链路集成，确保 `tool_calls.id` 能稳定透传到 `role=tool` 消息。
8. 使用 `FakeLLMClient` 编写单元测试，验证消息往返和工具调用顺序。

参考路径：

- 协议定义：[llm/base.py](file://llm/base.py)
- 适配器转换：[llm/adapter.py](file://llm/adapter.py)
- 真实实现：[llm/deepseek.py](file://llm/deepseek.py)
- 离线实现：[llm/fake.py](file://llm/fake.py)
- 工具契约：[tool_runtime/models.py](file://tool_runtime/models.py)

**本节来源**
- [llm/base.py:31-36](file://llm/base.py#L31-L36)
- [llm/adapter.py:20-70](file://llm/adapter.py#L20-L70)
- [llm/deepseek.py:33-66](file://llm/deepseek.py#L33-L66)
- [llm/fake.py:25-34](file://llm/fake.py#L25-L34)
- [tool_runtime/models.py:158-214](file://tool_runtime/models.py#L158-L214)