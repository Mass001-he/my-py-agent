# LLM 集成层

<cite>
**本文引用的文件**   
- [llm/base.py](file://llm/base.py)
- [llm/adapter.py](file://llm/adapter.py)
- [llm/deepseek.py](file://llm/deepseek.py)
- [llm/fake.py](file://llm/fake.py)
- [agent/loop.py](file://agent/loop.py)
- [tool_runtime/models.py](file://tool_runtime/models.py)
- [app/config.py](file://app/config.py)
</cite>

## 目录

1. [引言](#引言)
2. [项目结构](#项目结构)
3. [核心组件](#核心组件)
4. [架构总览](#架构总览)
5. [关键组件详解](#关键组件详解)
6. [依赖关系分析](#依赖关系分析)
7. [性能与可靠性考量](#性能与可靠性考量)
8. [故障排查指南](#故障排查指南)
9. [结论](#结论)
10. [附录：新增 LLM 适配器开发指南](#附录新增-llm-适配器开发指南)

## 引言

本文件聚焦 LLM 集成层，说明如何通过抽象协议、适配器和消息转换器，把不同大模型厂商的调用方式统一为 Agent 内部契约。重点包括：

- `LLMClient` 协议如何解耦具体厂商实现。
- `DeepSeekClient` 如何封装 OpenAI 兼容 API、转换工具调用并处理错误。
- `FakeLLMClient` 如何提供离线脚本化响应，用于测试和演示。
- 消息转换器如何处理 `role=user`、`role=assistant`、`role=tool` 的消息流转。
- 与 `AgentLoop` 的闭环协作方式。
- 配置、重试、限流等高级特性在代码中的实际位置。

## 项目结构

LLM 集成相关代码集中在 `llm` 包中，并通过 `agent/loop.py` 与工具运行时协作。

```mermaid
graph TB
A["agent/loop.py<br/>AgentLoop"] --> B["llm/base.py<br/>LLMClient 协议"]
A --> C["llm/adapter.py<br/>消息与工具调用转换"]
A --> D["tool_runtime/models.py<br/>ToolCall / ToolResultMessage"]
B --> E["llm/deepseek.py<br/>DeepSeekClient"]
B --> F["llm/fake.py<br/>FakeLLMClient"]
E --> G["app/config.py<br/>Settings 与 .env 配置"]
```

**图表来源**
- [agent/loop.py:1-140](file://agent/loop.py#L1-L140)
- [llm/base.py:1-36](file://llm/base.py#L1-L36)
- [llm/adapter.py:1-78](file://llm/adapter.py#L1-L78)
- [llm/deepseek.py:1-67](file://llm/deepseek.py#L1-L67)
- [llm/fake.py:1-65](file://llm/fake.py#L1-L65)
- [tool_runtime/models.py:1-219](file://tool_runtime/models.py#L1-L219)
- [app/config.py:1-106](file://app/config.py#L1-L106)

**章节来源**
- [agent/loop.py:1-140](file://agent/loop.py#L1-L140)
- [llm/base.py:1-36](file://llm/base.py#L1-L36)
- [llm/adapter.py:1-78](file://llm/adapter.py#L1-L78)
- [llm/deepseek.py:1-67](file://llm/deepseek.py#L1-L67)
- [llm/fake.py:1-65](file://llm/fake.py#L1-L65)
- [tool_runtime/models.py:1-219](file://tool_runtime/models.py#L1-L219)
- [app/config.py:1-106](file://app/config.py#L1-L106)

## 核心组件

### LLM 客户端协议

`LLMClient` 是一个基于 Python `Protocol` 的抽象接口，只声明：

- `name`：客户端名称。
- `chat(messages, tools)`：异步聊天方法，接收消息列表和可选的工具定义，返回统一的 `LLMResponse`。

该设计让上层 `AgentLoop` 不关心底层是 DeepSeek、OpenAI 还是 Fake 客户端。

**章节来源**
- [llm/base.py:31-36](file://llm/base.py#L31-L36)

### 统一响应与错误类型

- `LLMResponse`：统一表示模型回复内容、工具调用、模型名、结束原因和用量信息。
- `LLMToolCall`：表示一次工具调用请求。
- `LLMError`：统一封装网络、鉴权、限流等失败场景。

**章节来源**
- [llm/base.py:9-29](file://llm/base.py#L9-L29)

### 消息与工具调用适配器

`llm.adapter` 负责：

- 将 `LLMResponse.tool_calls` 转换为 `ToolCall`。
- 构造下一轮需要的 `assistant` 消息。
- 将工具结果转换为 `role=tool` 消息。
- 解析 OpenAI SDK 返回的消息对象。
- 提供调试用的 JSON 序列化辅助函数。

**章节来源**
- [llm/adapter.py:1-78](file://llm/adapter.py#L1-L78)

### DeepSeek 客户端

`DeepSeekClient` 实现 `LLMClient`，使用 OpenAI 兼容 SDK 调用 DeepSeek：

- 从 `Settings` 读取 API Key、Base URL、模型名、超时和最大 Token。
- 构造 `AsyncOpenAI` 客户端。
- 组装 `model`、`messages`、`max_tokens`、`temperature`、`tools`、`tool_choice`。
- 捕获异常并转为 `LLMError`。
- 解析 `choices[0].message`，提取文本内容和工具调用。
- 填充 `usage`、`model`、`finish_reason`。

**章节来源**
- [llm/deepseek.py:1-67](file://llm/deepseek.py#L1-L67)

### Fake LLM 客户端

`FakeLLMClient` 提供离线脚本化响应：

- 按对话轮次依次返回预设 `LLMResponse`。
- 脚本用尽后返回默认内容。
- 记录每次请求的 `messages` 和 `tools`，便于测试断言。
- 提供 `tool_call_response`、`call`、`build_offline_demo_script` 等便捷构造器。

**章节来源**
- [llm/fake.py:1-65](file://llm/fake.py#L1-L65)

### AgentLoop 与工具运行时

`AgentLoop.run` 是 LLM 与工具运行时的闭环编排：

- 初始化 system 和 user 消息。
- 每轮构建工具快照，下发给 LLM。
- 若 LLM 返回工具调用，则回填 assistant 消息、执行工具、追加 tool 结果。
- 若无工具调用，则视为最终答案。
- 捕获 `LLMError`，返回带终止原因的 `AgentRunResult`。

**章节来源**
- [agent/loop.py:1-140](file://agent/loop.py#L1-L140)

### 工具运行时数据模型

`tool_runtime.models` 定义了 LLM 集成层与工具运行时之间的契约：

- `ToolSchema`：模型可见的工具契约。
- `ToolSnapshot.public_tools()`：生成下发给 LLM 的 tools 数组。
- `ToolCall`：由 LLM tool_calls 转换而来。
- `ToolResultMessage.to_llm_message()`：生成 `role=tool` 消息。

**章节来源**
- [tool_runtime/models.py:72-93](file://tool_runtime/models.py#L72-L93)
- [tool_runtime/models.py:136-156](file://tool_runtime/models.py#L136-L156)
- [tool_runtime/models.py:158-167](file://tool_runtime/models.py#L158-L167)
- [tool_runtime/models.py:169-214](file://tool_runtime/models.py#L169-L214)

### 应用配置

`app.config.Settings` 统一管理环境变量：

- `DEEPSEEK_API_KEY`、`DEEPSEEK_BASE_URL`、`DEEPSEEK_MODEL`。
- `REQUEST_TIMEOUT`、`MAX_TOKENS_DEFAULT`、`MAX_TURNS`。
- `require_api_key()` 在缺少密钥时抛出明确错误。
- `load_settings()` 从 `.env` 或进程环境变量加载。

**章节来源**
- [app/config.py:42-79](file://app/config.py#L42-L79)
- [app/config.py:81-106](file://app/config.py#L81-L106)

## 架构总览

下图展示 LLM 集成层在整体系统中的位置：

```mermaid
graph TB
subgraph "Agent 层"
AL["AgentLoop<br/>agent/loop.py"]
end
subgraph "LLM 集成层"
LC["LLMClient 协议<br/>llm/base.py"]
AD["适配器与转换器<br/>llm/adapter.py"]
DS["DeepSeekClient<br/>llm/deepseek.py"]
FK["FakeLLMClient<br/>llm/fake.py"]
end
subgraph "工具运行时"
TRM["ToolCall / ToolResultMessage<br/>tool_runtime/models.py"]
TRR["ToolRuntime / ToolRegistry<br/>tool_runtime/runtime.py / registry.py"]
end
subgraph "配置"
CFG["Settings<br/>app/config.py"]
end
AL --> LC
AL --> AD
AL --> TRM
LC --> DS
LC --> FK
DS --> CFG
AD --> TRM
```

**图表来源**
- [agent/loop.py:1-140](file://agent/loop.py#L1-L140)
- [llm/base.py:1-36](file://llm/base.py#L1-L36)
- [llm/adapter.py:1-78](file://llm/adapter.py#L1-L78)
- [llm/deepseek.py:1-67](file://llm/deepseek.py#L1-L67)
- [llm/fake.py:1-65](file://llm/fake.py#L1-L65)
- [tool_runtime/models.py:1-219](file://tool_runtime/models.py#L1-L219)
- [app/config.py:1-106](file://app/config.py#L1-L106)

## 关键组件详解

### LLMClient 协议与适配器模式

`LLMClient` 通过 Protocol 定义最小契约，使 `AgentLoop` 只依赖抽象而不依赖具体实现。这种适配器模式带来以下好处：

- 可替换真实 LLM 与 Fake LLM。
- 可在单元测试中注入脚本化响应。
- 新增厂商只需实现 `name` 和 `chat`。

```mermaid
classDiagram
class LLMClient {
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
+content
+tool_calls
+model
+finish_reason
+usage
}
class LLMToolCall {
+id
+name
+arguments
}
LLMClient <|.. DeepSeekClient : "实现"
LLMClient <|.. FakeLLMClient : "实现"
LLMResponse --> LLMToolCall : "包含"
```

**图表来源**
- [llm/base.py:9-36](file://llm/base.py#L9-L36)
- [llm/deepseek.py:17-67](file://llm/deepseek.py#L17-L67)
- [llm/fake.py:11-31](file://llm/fake.py#L11-L31)

**章节来源**
- [llm/base.py:1-36](file://llm/base.py#L1-L36)
- [llm/deepseek.py:1-67](file://llm/deepseek.py#L1-L67)
- [llm/fake.py:1-65](file://llm/fake.py#L1-L65)

### DeepSeek 客户端实现

`DeepSeekClient.chat` 的核心流程如下：

```mermaid
sequenceDiagram
participant AL as "AgentLoop"
participant DS as "DeepSeekClient"
participant SDK as "AsyncOpenAI"
participant AD as "llm.adapter.parse_tool_calls"
AL->>DS : chat(messages, tools)
DS->>SDK : chat.completions.create(model, messages, tools, max_tokens, temperature)
SDK-->>DS : completion.choices[0]
DS->>AD : parse_tool_calls(choice.message)
AD-->>DS : content, tool_calls
DS-->>AL : LLMResponse
```

**图表来源**
- [llm/deepseek.py:33-67](file://llm/deepseek.py#L33-L67)
- [llm/adapter.py:54-71](file://llm/adapter.py#L54-L71)

#### API 调用封装

- 延迟导入 `openai.AsyncOpenAI`，避免离线模式无意义构造网络客户端。
- 从 `Settings` 读取 `api_key`、`base_url`、`model`、`timeout`。
- 设置 `max_retries=1`，作为基础重试策略。

#### 消息格式转换

- 输入：`messages` 为 OpenAI 风格消息列表。
- 输出：`LLMResponse.content`、`LLMResponse.tool_calls`、`usage`、`finish_reason`。

#### 错误处理

- 所有异常统一包装为 `LLMError`。
- 空 `choices` 直接报错。
- `AgentLoop` 捕获 `LLMError` 并返回 `terminated_reason="llm_error"`。

**章节来源**
- [llm/deepseek.py:17-67](file://llm/deepseek.py#L17-L67)
- [agent/loop.py:91-102](file://agent/loop.py#L91-L102)

### Fake LLM 客户端的作用

`FakeLLMClient` 适合以下场景：

- 本地演示无需真实 API Key。
- 单元测试验证消息顺序、工具调用参数。
- 快速验证 `AgentLoop` 的 tool call → tool result → next turn 流程。

它通过 `build_offline_demo_script` 提供示例脚本，模拟天气查询、数据库查询和最终总结。

**章节来源**
- [llm/fake.py:1-65](file://llm/fake.py#L1-L65)

### 消息转换器与 role 流转

消息转换器的职责是把 LLM 内部响应与 OpenAI 风格消息互相转换：

```mermaid
flowchart TD
Start(["进入 adapter"]) --> CheckToolCalls{"response.tool_calls 是否为空"}
CheckToolCalls --> |为空| BuildAssistant["构造 assistant 消息<br/>role=assistant"]
CheckToolCalls --> |非空| BuildAssistantWithTools["构造 assistant 消息<br/>携带 tool_calls"]
BuildAssistant --> End(["返回 OpenAI 风格消息"])
BuildAssistantWithTools --> End
ToolResults["ToolResultMessage 序列"] --> ToLLM["to_llm_message()"]
ToLLM --> RoleTool["role=tool 消息"]
RoleTool --> End
```

**图表来源**
- [llm/adapter.py:35-52](file://llm/adapter.py#L35-L52)
- [tool_runtime/models.py:207-214](file://tool_runtime/models.py#L207-L214)

#### role=user

用户消息由 `AgentLoop` 初始化为 `role=user`，并追加系统提示。

#### role=assistant

当 LLM 返回工具调用时，`assistant_message` 会原样回填 `assistant.tool_calls`，保证下一轮配对合法。

#### role=tool

工具执行完成后，`ToolResultMessage.to_llm_message()` 生成 `role=tool` 消息，其中 `tool_call_id` 必须与上一轮 `assistant.tool_calls[].id` 严格对应。

**章节来源**
- [agent/loop.py:76-130](file://agent/loop.py#L76-L130)
- [llm/adapter.py:35-52](file://llm/adapter.py#L35-L52)
- [tool_runtime/models.py:169-214](file://tool_runtime/models.py#L169-L214)

### 与 AgentLoop 的集成方式

`AgentLoop.run` 是 LLM 集成的主控流程：

```mermaid
sequenceDiagram
participant User as "调用方"
participant Loop as "AgentLoop"
participant LLM as "LLMClient"
participant Adapter as "llm.adapter"
participant Runtime as "ToolRuntime"
User->>Loop : run(user_message, ctx)
Loop->>Loop : 初始化 system + user 消息
loop 最多 max_turns 轮
Loop->>LLM : chat(messages, tools)
alt 返回工具调用
Loop->>Adapter : assistant_message(response)
Loop->>Adapter : to_tool_calls(response, snapshot_id)
Loop->>Runtime : execute_many(calls, ctx, snapshot)
Runtime-->>Loop : results
Loop->>Loop : 追加 role=tool 消息
else 无工具调用
Loop-->>User : 返回最终答案
end
end
```

**图表来源**
- [agent/loop.py:76-139](file://agent/loop.py#L76-L139)
- [llm/adapter.py:20-52](file://llm/adapter.py#L20-L52)

**章节来源**
- [agent/loop.py:1-140](file://agent/loop.py#L1-L140)

## 依赖关系分析

```mermaid
graph LR
Base["llm/base.py"] --> Adapter["llm/adapter.py"]
Base --> DeepSeek["llm/deepseek.py"]
Base --> Fake["llm/fake.py"]
Adapter --> Models["tool_runtime/models.py"]
DeepSeek --> Config["app/config.py"]
Loop["agent/loop.py"] --> Base
Loop --> Adapter
Loop --> Models
```

**图表来源**
- [llm/base.py:1-36](file://llm/base.py#L1-L36)
- [llm/adapter.py:1-78](file://llm/adapter.py#L1-L78)
- [llm/deepseek.py:1-67](file://llm/deepseek.py#L1-L67)
- [llm/fake.py:1-65](file://llm/fake.py#L1-L65)
- [agent/loop.py:1-140](file://agent/loop.py#L1-L140)
- [tool_runtime/models.py:1-219](file://tool_runtime/models.py#L1-L219)
- [app/config.py:1-106](file://app/config.py#L1-L106)

**章节来源**
- [llm/base.py:1-36](file://llm/base.py#L1-L36)
- [llm/adapter.py:1-78](file://llm/adapter.py#L1-L78)
- [llm/deepseek.py:1-67](file://llm/deepseek.py#L1-L67)
- [llm/fake.py:1-65](file://llm/fake.py#L1-L65)
- [agent/loop.py:1-140](file://agent/loop.py#L1-L140)
- [tool_runtime/models.py:1-219](file://tool_runtime/models.py#L1-L219)
- [app/config.py:1-106](file://app/config.py#L1-L106)

## 性能与可靠性考量

当前代码中与性能和可靠性相关的点包括：

- **超时控制**：`Settings.request_timeout_s` 传入 `AsyncOpenAI` 的 `timeout`。
- **Token 上限**：`Settings.max_tokens` 控制模型输出长度。
- **轮次上限**：`AgentLoop.max_turns` 防止无限循环。
- **基础重试**：`DeepSeekClient` 使用 `max_retries=1`。
- **统一错误**：`LLMError` 让上层集中处理失败分支。

需要特别注意：

- 当前没有显式的指数退避、熔断或令牌桶限流逻辑。
- 如果需要在生产环境增强限流，应在 `DeepSeekClient.chat` 外层或 `AgentLoop` 外层增加重试与限流中间件。
- 日志和耗时统计可通过 `on_event` 钩子扩展。

**章节来源**
- [app/config.py:52-59](file://app/config.py#L52-L59)
- [llm/deepseek.py:26-31](file://llm/deepseek.py#L26-L31)
- [agent/loop.py:55-70](file://agent/loop.py#L55-L70)
- [agent/loop.py:91-102](file://agent/loop.py#L91-L102)

## 故障排查指南

常见问题和定位建议：

| 现象 | 可能原因 | 定位位置 |
|---|---|---|
| 启动时报缺少 API Key | `.env` 未配置 `DEEPSEEK_API_KEY` | [app/config.py:73-78](file://app/config.py#L73-L78) |
| 调用 DeepSeek 抛 `LLMError` | 网络、鉴权、限流或空 choices | [llm/deepseek.py:44-51](file://llm/deepseek.py#L44-L51) |
| 工具调用无法配对 | assistant 消息缺少 `tool_calls` 或 tool_call_id 不一致 | [llm/adapter.py:35-47](file://llm/adapter.py#L35-L47) |
| 工具结果未回喂 | `ToolResultMessage.to_llm_message()` 未追加到 messages | [tool_runtime/models.py:207-214](file://tool_runtime/models.py#L207-L214) |
| 达到最大轮次仍未得到答案 | 模型持续返回工具调用 | [agent/loop.py:132-139](file://agent/loop.py#L132-L139) |

**章节来源**
- [app/config.py:73-78](file://app/config.py#L73-L78)
- [llm/deepseek.py:44-51](file://llm/deepseek.py#L44-L51)
- [llm/adapter.py:35-47](file://llm/adapter.py#L35-L47)
- [tool_runtime/models.py:207-214](file://tool_runtime/models.py#L207-L214)
- [agent/loop.py:132-139](file://agent/loop.py#L132-L139)

## 结论

LLM 集成层通过 `LLMClient` 协议实现了厂商解耦，`llm.adapter` 承担了消息与工具调用的双向转换，`DeepSeekClient` 封装了 OpenAI 兼容调用，`FakeLLMClient` 提供了离线测试能力。`AgentLoop` 将 LLM 与工具运行时串联成闭环，形成“模型 → 工具调用 → 工具执行 → 工具结果 → 下一轮模型”的稳定流程。当前版本已具备基础超时、Token 限制、轮次限制和统一错误处理；如需生产级限流、重试、熔断，可在现有结构上扩展。

## 附录：新增 LLM 适配器开发指南

### 协议实现要求

新增 LLM 适配器需满足：

1. 类名可自定义，但必须实现 `LLMClient` 协议。
2. 提供 `name` 属性。
3. 实现 `async def chat(self, messages, tools=None) -> LLMResponse`。
4. 返回 `LLMResponse`，包含 `content`、`tool_calls`、`model`、`finish_reason`、`usage`。
5. 网络、鉴权、限流等异常应转为 `LLMError`。
6. 工具调用应遵循 OpenAI function calling 格式，并在适配器内转换为 `LLMToolCall`。

### 推荐实现步骤

1. 新建适配器文件，例如 `llm/my_provider.py`。
2. 导入 `LLMClient`、`LLMResponse`、`LLMToolCall`、`LLMError`。
3. 从 `app.config.Settings` 读取配置。
4. 在 `chat` 中组装 `messages`、`tools`、`model`、`max_tokens`、`temperature`。
5. 调用厂商 SDK 后，解析 `content` 和 `tool_calls`。
6. 构造 `LLMResponse` 返回。
7. 在 `AgentLoop` 或入口处注入新客户端实例。

### 测试方法

推荐使用 `FakeLLMClient` 或自定义 Fake 客户端进行单元测试：

- 使用 `build_offline_demo_script` 或自行构造 `LLMResponse` 列表。
- 断言 `AgentLoop.run` 返回的 `answer`、`turns`、`tool_results`。
- 检查 `FakeLLMClient.calls` 中的 `messages` 和 `tools`。
- 对 `llm.adapter` 单独测试 `assistant_message`、`to_tool_calls`、`tool_messages`。

### 配置与高级特性

- API Key 应从 `Settings.require_api_key()` 获取，不要硬编码。
- 超时通过 `Settings.request_timeout_s` 控制。
- Token 上限通过 `Settings.max_tokens` 控制。
- 如需重试、限流、熔断，建议在 `chat` 外层封装，而不是修改协议。

**章节来源**
- [llm/base.py:31-36](file://llm/base.py#L31-L36)
- [llm/deepseek.py:17-67](file://llm/deepseek.py#L17-L67)
- [llm/fake.py:11-65](file://llm/fake.py#L11-L65)
- [app/config.py:73-79](file://app/config.py#L73-L79)
- [agent/loop.py:55-139](file://agent/loop.py#L55-L139)