# DeepSeek 适配器实现

<cite>
**本文引用的文件**
- [llm/deepseek.py](file://llm/deepseek.py)
- [llm/base.py](file://llm/base.py)
- [llm/adapter.py](file://llm/adapter.py)
- [app/config.py](file://app/config.py)
- [llm/__init__.py](file://llm/__init__.py)
- [agent/loop.py](file://agent/loop.py)
- [tool_runtime/models.py](file://tool_runtime/models.py)
- [main.py](file://main.py)
</cite>

## 目录

1. [简介](#简介)
2. [项目结构](#项目结构)
3. [核心组件](#核心组件)
4. [架构总览](#架构总览)
5. [详细组件分析](#详细组件分析)
6. [依赖关系分析](#依赖关系分析)
7. [性能考虑](#性能考虑)
8. [故障排查指南](#故障排查指南)
9. [结论](#结论)
10. [附录：配置与使用示例](#附录配置与使用示例)

## 简介

本文面向希望基于 OpenAI SDK 封装 DeepSeek API 的开发者，说明本仓库中 `DeepSeekClient` 适配器的设计、消息格式转换、工具调用处理、错误处理机制以及配置与使用方法。该适配器位于 `llm/deepseek.py`，通过统一的 `LLMClient` 协议对外暴露 `chat` 接口，把内部消息模型与 OpenAI / DeepSeek 兼容的消息结构进行双向转换，并配合 `agent/loop.py` 完成“模型 → 工具 → 结果回喂”的闭环编排。

整体目标包括：

- 说明 API 密钥、Base URL、模型名称等配置的读取方式。
- 解释客户端初始化过程，包括超时、重试和延迟导入策略。
- 说明请求参数如何构建，尤其是 `tools` 与 `tool_choice` 的处理。
- 详细说明消息格式转换，包括 `assistant.tool_calls` 回填和 `role=tool` 结果回喂。
- 说明工具调用的解析与执行流程。
- 说明网络异常、认证失败、限流等错误的统一收敛方式。
- 提供可运行的配置示例和使用方法。
- 给出性能优化建议和最佳实践。

## 项目结构

本项目采用按职责分层的组织方式：

- `app/config.py`：集中加载 `.env` 与环境变量，生成运行时 `Settings`。
- `llm/`：LLM 客户端抽象与具体实现。
- `agent/loop.py`：Agent 循环编排，负责消息累积、工具调用与最终答案判定。
- `tool_runtime/models.py`：工具契约、快照、调用与结果消息的数据模型。
- `main.py`：CLI 入口，装配配置、注册表、运行时与 Agent 循环。

```mermaid
graph TB
Main["命令行入口<br/>main.py"] --> Config["应用配置<br/>app/config.py"]
Main --> LLMFactory["LLM 工厂<br/>llm/__init__.py"]
LLMFactory --> DeepSeekClient["DeepSeek 客户端<br/>llm/deepseek.py"]
LLMFactory --> FakeClient["离线 Fake 客户端<br/>llm/fake.py"]
DeepSeekClient --> BaseProtocol["LLM 协议与响应<br/>llm/base.py"]
DeepSeekClient --> Adapter["消息与工具调用适配层<br/>llm/adapter.py"]
Adapter --> ToolModels["工具数据模型<br/>tool_runtime/models.py"]
Main --> AgentLoop["Agent 循环编排<br/>agent/loop.py"]
AgentLoop --> DeepSeekClient
AgentLoop --> ToolModels
```

**图表来源**
- [main.py:1-313](file://main.py#L1-L313)
- [app/config.py:1-106](file://app/config.py#L1-L106)
- [llm/__init__.py:1-19](file://llm/__init__.py#L1-L19)
- [llm/deepseek.py:1-67](file://llm/deepseek.py#L1-L67)
- [llm/base.py:1-36](file://llm/base.py#L1-L36)
- [llm/adapter.py:1-78](file://llm/adapter.py#L1-L78)
- [agent/loop.py:1-140](file://agent/loop.py#L1-L140)
- [tool_runtime/models.py:1-310](file://tool_runtime/models.py#L1-L310)

**章节来源**
- [main.py:1-313](file://main.py#L1-L313)
- [app/config.py:1-106](file://app/config.py#L1-L106)
- [llm/__init__.py:1-19](file://llm/__init__.py#L1-L19)

## 核心组件

### LLM 协议与响应数据结构

`llm/base.py` 定义了与厂商解耦的 LLM 客户端协议和响应数据结构：

- `LLMToolCall`：表示一次工具调用，包含 `id`、`name`、`arguments`。
- `LLMResponse`：包含文本内容、工具调用列表、模型名、结束原因与用量信息。
- `LLMError`：统一表示 LLM 调用失败。
- `LLMClient`：定义 `name` 属性与异步 `chat` 方法签名。

这种设计使 `DeepSeekClient` 只需实现 `chat` 方法，即可被上层 `AgentLoop` 无差别调用。

**章节来源**
- [llm/base.py:1-36](file://llm/base.py#L1-L36)

### DeepSeek 客户端

`llm/deepseek.py` 中的 `DeepSeekClient` 是 OpenAI 兼容协议的实现：

- 从 `Settings` 读取 API Key、Base URL、模型名、超时与最大 Token。
- 使用 `AsyncOpenAI` 构造异步客户端，并设置 `max_retries=1`。
- `chat` 方法构建请求参数，必要时附加 `tools` 与 `tool_choice="auto"`。
- 捕获所有异常并包装为 `LLMError`，便于上层统一处理。
- 解析返回的 `choices[0].message`，提取文本内容与工具调用。
- 将 OpenAI 的 `usage` 转换为内部 `usage` 字典。

**章节来源**
- [llm/deepseek.py:1-67](file://llm/deepseek.py#L1-L67)

### 消息与工具调用适配层

`llm/adapter.py` 负责“模型消息 ↔ Runtime 契约”的双向转换：

- `parse_tool_calls`：把 OpenAI SDK 的 message 对象转为 `content` 与 `LLMToolCall` 列表。
- `assistant_message`：构造 assistant 消息；若存在工具调用，则原样回填 `tool_calls`。
- `tool_messages`：把工具结果序列化为 role=tool 消息。
- `to_tool_calls`：把 `LLMResponse.tool_calls` 转为 `ToolCall`，保留 `tool_call_id` 与快照 ID。

这一层不接触 Handler，只处理 schema 与消息结构，保证 LLM 实现与工具运行时解耦。

**章节来源**
- [llm/adapter.py:1-78](file://llm/adapter.py#L1-L78)

### 工具数据模型

`tool_runtime/models.py` 定义了工具契约、快照、调用与结果消息的核心模型：

- `ToolSchema`：模型可见的工具声明，包含 name、description、parameters。
- `ToolSnapshot.public_tools()`：生成下发给 LLM 的 tools 数组。
- `ToolCall`：由 LLM tool_calls 转换而来，保留 tool_call_id。
- `ToolResultMessage.to_llm_message()`：生成 role=tool 消息，要求 tool_call_id 严格对应上一轮 assistant.tool_calls[].id。

这些模型保证了“模型只能看到契约，不能拿到实现”，同时确保工具调用与结果配对合法。

**章节来源**
- [tool_runtime/models.py:1-310](file://tool_runtime/models.py#L1-L310)

### Agent 循环编排

`agent/loop.py` 中的 `AgentLoop` 负责 LLM 与工具运行时的闭环编排：

- 每轮构建工具快照，并把 `snapshot.public_tools()` 传给 `llm.chat`。
- 若返回没有工具调用，则视为最终答案。
- 若有工具调用，则构造 assistant(tool_calls) 消息，执行工具，再把结果以 role=tool 消息回喂。
- 捕获 `LLMError`，返回终止原因 `llm_error`。
- 支持最大轮次限制与事件回调。

**章节来源**
- [agent/loop.py:1-140](file://agent/loop.py#L1-L140)

## 架构总览

下图展示 DeepSeek 适配器在整体系统中的位置与交互关系。

```mermaid
sequenceDiagram
participant CLI as "命令行入口<br/>main.py"
participant Loop as "Agent 循环<br/>agent/loop.py"
participant Client as "DeepSeek 客户端<br/>llm/deepseek.py"
participant SDK as "OpenAI SDK"
participant Adapter as "适配层<br/>llm/adapter.py"
participant Models as "工具模型<br/>tool_runtime/models.py"
CLI->>Loop : run(用户问题, 上下文)
Loop->>Adapter : assistant_message(response)
Loop->>Models : to_tool_calls(response, snapshot_id)
Loop->>Client : chat(messages, tools)
Client->>SDK : chat.completions.create(model, messages, tools)
SDK-->>Client : completion.choices[0].message
Client->>Adapter : parse_tool_calls(message)
Adapter-->>Client : content, tool_calls
Client-->>Loop : LLMResponse
Loop->>Models : result.to_llm_message()
Loop-->>CLI : AgentRunResult
```

**图表来源**
- [main.py:1-313](file://main.py#L1-L313)
- [agent/loop.py:1-140](file://agent/loop.py#L1-L140)
- [llm/deepseek.py:1-67](file://llm/deepseek.py#L1-L67)
- [llm/adapter.py:1-78](file://llm/adapter.py#L1-L78)
- [tool_runtime/models.py:1-310](file://tool_runtime/models.py#L1-L310)

## 详细组件分析

### DeepSeek 客户端初始化与请求构建

`DeepSeekClient.__init__` 使用延迟导入 `AsyncOpenAI`，避免离线模式时无需构造网络客户端。初始化时从 `Settings` 读取：

- `api_key`：通过 `settings.require_api_key()` 获取，缺失时抛出明确提示。
- `base_url`：默认 `https://api.deepseek.com`。
- `timeout`：来自 `request_timeout_s`。
- `max_retries`：固定为 1。

`chat` 方法构建请求参数：

- `model`：来自 `settings.deepseek_model`。
- `messages`：传入上层累积的消息列表。
- `max_tokens`：来自 `settings.max_tokens`。
- `temperature`：固定为 0.2。
- `tools`：当存在工具时附加，并设置 `tool_choice="auto"`。

请求完成后，代码检查 `completion.choices` 是否为空，为空则抛出 `LLMError`。随后解析 `choices[0].message`，提取内容与方法调用，并可选地收集用量信息。

```mermaid
flowchart TD
Start(["进入 chat"]) --> Build["构建请求参数<br/>model / messages / max_tokens / temperature"]
Build --> HasTools{"是否提供 tools?"}
HasTools --> |是| AddTools["添加 tools 与 tool_choice='auto'"]
HasTools --> |否| SkipTools["跳过 tools"]
AddTools --> CallAPI["调用 AsyncOpenAI.chat.completions.create"]
SkipTools --> CallAPI
CallAPI --> Success{"调用成功?"}
Success --> |否| RaiseError["包装为 LLMError"]
Success --> |是| CheckChoices{"choices 是否为空?"}
CheckChoices --> |是| RaiseEmpty["抛出 LLMError"]
CheckChoices --> |否| Parse["解析 content 与 tool_calls"]
Parse --> Usage{"是否存在 usage?"}
Usage --> |是| CollectUsage["收集 prompt / completion / total tokens"]
Usage --> |否| SkipUsage["跳过用量"]
CollectUsage --> Return["返回 LLMResponse"]
SkipUsage --> Return
RaiseError --> End(["结束"])
RaiseEmpty --> End
Return --> End
```

**图表来源**
- [llm/deepseek.py:20-67](file://llm/deepseek.py#L20-L67)

**章节来源**
- [llm/deepseek.py:1-67](file://llm/deepseek.py#L1-L67)

### 消息格式转换

消息转换分为两个方向：

1. **模型输出转内部结构**：`parse_tool_calls` 从 OpenAI SDK 的 message 对象中提取 `content` 与 `tool_calls`，并逐项解析 `function.name` 与 `function.arguments`。
2. **内部结构转模型输入**：`assistant_message` 构造 assistant 消息；若存在工具调用，则回填 `tool_calls`，保证下一轮对话能正确配对。

此外，`tool_messages` 把工具结果序列化为 role=tool 消息，`to_tool_calls` 把 `LLMResponse.tool_calls` 转为 `ToolCall`，保留 `tool_call_id` 与快照 ID。

```mermaid
classDiagram
class LLMToolCall {
+string id
+string name
+string arguments
}
class LLMResponse {
+string content
+LLMToolCall[] tool_calls
+string model
+string finish_reason
+dict usage
}
class ToolCall {
+string tool_call_id
+string name
+string arguments_raw
+string snapshot_id
+int index
}
class ToolResultMessage {
+string tool_call_id
+string name
+bool ok
+mapping content
+error error
+float duration_ms
+string snapshot_id
+bool truncated
+to_llm_message() dict
}
LLMResponse --> LLMToolCall : "包含"
ToolCall --> LLMToolCall : "由 LLMToolCall 转换"
ToolResultMessage --> ToolCall : "tool_call_id 严格对应"
```

**图表来源**
- [llm/base.py:1-36](file://llm/base.py#L1-L36)
- [llm/adapter.py:1-78](file://llm/adapter.py#L1-L78)
- [tool_runtime/models.py:1-310](file://tool_runtime/models.py#L1-L310)

**章节来源**
- [llm/adapter.py:1-78](file://llm/adapter.py#L1-L78)
- [tool_runtime/models.py:1-310](file://tool_runtime/models.py#L1-L310)

### 工具调用处理

工具调用处理的关键点如下：

- **tools 参数构建**：`ToolSchema.to_llm_tool()` 生成 OpenAI / DeepSeek 兼容的 function calling 工具声明，仅包含 name、description、parameters，不包含 handler、风险等级或权限等内部信息。
- **tool_choice 设置**：当存在 tools 时，`DeepSeekClient.chat` 设置 `tool_choice="auto"`，允许模型自动决定是否调用工具。
- **tool_calls 解析**：`parse_tool_calls` 从 OpenAI SDK 的 message 对象中提取工具调用，并构造 `LLMToolCall`。
- **assistant 消息回填**：`assistant_message` 在有工具调用时回填 `tool_calls`，保证下一轮对话合法。
- **tool 结果回喂**：`ToolResultMessage.to_llm_message()` 生成 role=tool 消息，要求 tool_call_id 与上一轮 assistant.tool_calls[].id 完全一致。

```mermaid
sequenceDiagram
participant Loop as "Agent 循环"
participant Registry as "工具注册表"
participant Client as "DeepSeek 客户端"
participant Adapter as "适配层"
participant Runtime as "工具运行时"
Loop->>Registry : build_snapshot()
Registry-->>Loop : snapshot.public_tools()
Loop->>Client : chat(messages, tools)
Client->>Adapter : parse_tool_calls(message)
Adapter-->>Client : content, tool_calls
Client-->>Loop : LLMResponse
Loop->>Adapter : assistant_message(response)
Loop->>Adapter : to_tool_calls(response, snapshot_id)
Loop->>Runtime : execute_many(calls, ctx, snapshot)
Runtime-->>Loop : results
Loop->>Adapter : tool_messages(results)
Adapter-->>Loop : role=tool 消息
```

**图表来源**
- [agent/loop.py:1-140](file://agent/loop.py#L1-L140)
- [llm/deepseek.py:1-67](file://llm/deepseek.py#L1-L67)
- [llm/adapter.py:1-78](file://llm/adapter.py#L1-L78)
- [tool_runtime/models.py:1-310](file://tool_runtime/models.py#L1-L310)

**章节来源**
- [agent/loop.py:1-140](file://agent/loop.py#L1-L140)
- [llm/adapter.py:1-78](file://llm/adapter.py#L1-L78)
- [tool_runtime/models.py:1-310](file://tool_runtime/models.py#L1-L310)

### 错误处理机制

错误处理分为两层：

1. **客户端层**：`DeepSeekClient.chat` 捕获所有异常，并包装为 `LLMError`，消息中包含异常类型与原始信息。若 `completion.choices` 为空，也抛出 `LLMError`。
2. **循环层**：`AgentLoop.run` 捕获 `LLMError`，返回 `terminated_reason="llm_error"` 与 `llm_error` 字段，便于上层判断与展示。

常见错误场景包括：

- **网络异常**：连接超时、DNS 解析失败等。
- **认证失败**：API Key 无效或缺失。
- **限流**：API 返回限流错误。
- **参数错误**：tools 或 messages 结构不符合服务端要求。

建议在业务层根据 `terminated_reason` 与 `llm_error` 做差异化处理，例如重试、降级到离线模式或提示用户检查配置。

**章节来源**
- [llm/deepseek.py:44-51](file://llm/deepseek.py#L44-L51)
- [agent/loop.py:91-102](file://agent/loop.py#L91-L102)

## 依赖关系分析

```mermaid
graph LR
Main["main.py"] --> Config["app/config.py"]
Main --> LLMInit["llm/__init__.py"]
LLMInit --> DeepSeek["llm/deepseek.py"]
DeepSeek --> Base["llm/base.py"]
DeepSeek --> Adapter["llm/adapter.py"]
Adapter --> Models["tool_runtime/models.py"]
Main --> Loop["agent/loop.py"]
Loop --> Adapter
Loop --> Models
```

**图表来源**
- [main.py:1-313](file://main.py#L1-L313)
- [app/config.py:1-106](file://app/config.py#L1-L106)
- [llm/__init__.py:1-19](file://llm/__init__.py#L1-L19)
- [llm/deepseek.py:1-67](file://llm/deepseek.py#L1-L67)
- [llm/base.py:1-36](file://llm/base.py#L1-L36)
- [llm/adapter.py:1-78](file://llm/adapter.py#L1-L78)
- [agent/loop.py:1-140](file://agent/loop.py#L1-L140)
- [tool_runtime/models.py:1-310](file://tool_runtime/models.py#L1-L310)

**章节来源**
- [llm/__init__.py:1-19](file://llm/__init__.py#L1-L19)
- [llm/deepseek.py:1-67](file://llm/deepseek.py#L1-L67)
- [agent/loop.py:1-140](file://agent/loop.py#L1-L140)

## 性能考虑

以下是针对 DeepSeek 适配器的性能优化建议：

- **合理设置超时**：`request_timeout_s` 应根据网络环境与模型响应时间调整，避免过早中断或长时间阻塞。
- **控制最大 Token**：`max_tokens` 应结合业务需求设置，避免过长响应导致内存与带宽压力。
- **减少不必要的工具声明**：只在需要时传递 tools，避免每次请求都携带大量工具 schema。
- **复用客户端实例**：`AsyncOpenAI` 实例应在进程内复用，避免重复建立连接。
- **日志与追踪**：启用结构化日志与 trace_id，便于定位慢请求与失败调用。
- **批量工具调用**：尽量让模型在一轮中调用多个工具，减少往返次数。
- **结果截断**：使用 `max_result_chars` 控制工具结果大小，避免超长内容影响模型理解。

[本节为通用性能指导，不直接分析具体文件]

## 故障排查指南

常见问题与排查步骤：

- **缺少 API Key**：启动时会抛出 `RuntimeError`，提示在 `.env` 中配置 `DEEPSEEK_API_KEY`，或使用 `--offline` 模式。
- **网络异常**：检查 `REQUEST_TIMEOUT`、代理设置与网络连通性。
- **认证失败**：确认 `DEEPSEEK_API_KEY` 有效，且 `DEEPSEEK_BASE_URL` 指向正确的服务地址。
- **限流错误**：降低请求频率，或增加重试与退避策略。
- **工具调用无法配对**：检查 `tool_call_id` 是否与上一轮 assistant.tool_calls[].id 完全一致。
- **工具结果无法序列化**：`ToolResultMessage.content_json()` 会降级为 HANDLER_ERROR，检查工具返回值是否可 JSON 序列化。

**章节来源**
- [app/config.py:73-78](file://app/config.py#L73-L78)
- [llm/deepseek.py:44-51](file://llm/deepseek.py#L44-L51)
- [tool_runtime/models.py:271-300](file://tool_runtime/models.py#L271-L300)

## 结论

`DeepSeekClient` 通过 OpenAI SDK 提供了简洁、稳定的 DeepSeek API 封装。它遵循统一的 `LLMClient` 协议，配合 `llm/adapter.py` 完成消息与工具调用的双向转换，并在 `agent/loop.py` 中实现完整的工具调用闭环。错误处理统一收敛为 `LLMError`，便于上层做差异化处理。通过合理的配置与性能优化，可以在生产环境中稳定运行。

[本节为总结性内容，不直接分析具体文件]

## 附录：配置与使用示例

### 环境变量配置

以下环境变量用于配置 DeepSeek 客户端：

| 环境变量 | 说明 | 默认值 |
|---|---|---|
| `DEEPSEEK_API_KEY` | DeepSeek API 密钥 | 无（必需） |
| `DEEPSEEK_BASE_URL` | DeepSeek API 基础地址 | `https://api.deepseek.com` |
| `DEEPSEEK_MODEL` | 使用的模型名称 | `deepseek-chat` |
| `REQUEST_TIMEOUT` | 请求超时秒数 | `60.0` |
| `MAX_TOKENS_DEFAULT` | 默认最大 Token 数 | `4096` |
| `MAX_TURNS` | 最大对话轮次 | `6` |
| `MAX_RESULT_CHARS` | 工具结果最大字符数 | `4000` |
| `LOG_LEVEL` | 日志级别 | `INFO` |
| `DB_PATH` | 数据库路径 | `data/demo.db` |
| `LOG_FILE` | 日志文件路径 | `logs/agent.log` |
| `TOOL_PERMISSIONS` | 工具权限，逗号分隔 | `tool.weather.read,tool.db.read` |
| `TOOL_ALLOW_HIGH_RISK` | 是否允许高风险工具 | `False` |
| `TOOL_DISABLE` | 停用的工具，逗号分隔 | 无 |

**章节来源**
- [app/config.py:42-106](file://app/config.py#L42-L106)

### 使用方法

- **单次问答**：`python main.py "北京天气怎么样？顺便看下 users 表有多少行"`
- **离线模式**：`python main.py --offline`
- **交互模式**：`python main.py --repl`
- **指定模型**：`python main.py --model deepseek-chat`
- **限制轮次**：`python main.py --max-turns 3`
- **授权权限**：`python main.py "查一下 users" --permissions tool.weather.read`

**章节来源**
- [main.py:1-313](file://main.py#L1-L313)

### 完整调用流程

```mermaid
sequenceDiagram
participant User as "用户"
participant CLI as "main.py"
participant Loop as "AgentLoop"
participant Client as "DeepSeekClient"
participant SDK as "OpenAI SDK"
participant Tools as "工具运行时"
User->>CLI : 输入问题
CLI->>Loop : run(question, ctx)
Loop->>Client : chat(messages, tools)
Client->>SDK : chat.completions.create(...)
SDK-->>Client : choices[0].message
Client-->>Loop : LLMResponse
alt 有工具调用
Loop->>Tools : execute_many(calls, ctx, snapshot)
Tools-->>Loop : results
Loop->>Client : chat(messages + tool_results)
else 无工具调用
Loop-->>User : 最终回答
end
```

**图表来源**
- [main.py:1-313](file://main.py#L1-L313)
- [agent/loop.py:1-140](file://agent/loop.py#L1-L140)
- [llm/deepseek.py:1-67](file://llm/deepseek.py#L1-L67)