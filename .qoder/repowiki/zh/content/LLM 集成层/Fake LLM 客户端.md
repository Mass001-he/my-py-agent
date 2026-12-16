# Fake LLM 客户端

<cite>
**本文引用的文件**
- [llm/fake.py](file://llm/fake.py)
- [llm/base.py](file://llm/base.py)
- [llm/adapter.py](file://llm/adapter.py)
- [agent/loop.py](file://agent/loop.py)
- [main.py](file://main.py)
- [tests/conftest.py](file://tests/conftest.py)
- [tests/test_tools.py](file://tests/test_tools.py)
- [README.md](file://README.md)
</cite>

## 目录

1. [简介](#简介)
2. [项目结构](#项目结构)
3. [核心组件](#核心组件)
4. [架构总览](#架构总览)
5. [详细组件分析](#详细组件分析)
6. [依赖关系分析](#依赖关系分析)
7. [性能与稳定性考量](#性能与稳定性考量)
8. [测试场景与用例编写指南](#测试场景与用例编写指南)
9. [调试技巧与故障排查](#调试技巧与故障排查)
10. [结论](#结论)

## 简介

Fake LLM 客户端是一个用于开发与测试的离线模拟实现。它不发起任何网络请求，而是按对话轮次返回预设响应，从而让 Agent 工具运行时在零网络环境下也能跑通完整闭环。

它的核心价值包括：

- 在无 API Key、无网络的机器上验证“LLM → 工具调用 → 工具执行 → 结果回喂 → 下一轮 LLM”的完整链路。
- 精确控制模型行为，例如固定触发工具调用、固定返回文本、固定结束原因。
- 通过记录每次 `chat()` 入参，断言“Agent 到底向模型发了什么”。
- 作为真实 LLM 客户端的可替换实现，使开发环境与生产环境使用同一套 Agent 编排逻辑。

Fake LLM 本身不负责权限、风险、超时或工具执行；这些职责由 `ToolRuntime`、`ToolPolicy`、`ToolRegistry` 等组件承担。Fake LLM 只负责提供稳定的、可预测的模型响应。

## 项目结构

与 Fake LLM 直接相关的代码主要分布在以下位置：

| 路径 | 作用 |
|---|---|
| `llm/fake.py` | Fake LLM 客户端、工具调用构造器、离线演示脚本 |
| `llm/base.py` | LLM 协议、响应数据结构、错误类型 |
| `llm/adapter.py` | 消息与契约转换，辅助 Adapter 层与测试替身 |
| `agent/loop.py` | Agent 多轮编排，注入 `LLMClient`，捕获 `LLMError` |
| `main.py` | CLI 装配，根据 `--offline` 选择 Fake 或真实客户端 |
| `tests/conftest.py` | pytest 公共夹具，统一异步执行方式 |
| `tests/test_tools.py` | 工具执行测试示例，展示如何构造 `ToolCall` |
| `README.md` | 项目说明、离线运行命令、测试覆盖说明 |

```mermaid
graph TB
main["命令行入口<br/>main.py"] --> loop["Agent 循环<br/>agent/loop.py"]
loop --> base["LLM 协议与数据模型<br/>llm/base.py"]
loop --> adapter["消息与契约适配<br/>llm/adapter.py"]
loop --> fake["Fake LLM 客户端<br/>llm/fake.py"]
loop --> runtime["工具运行时<br/>tool_runtime.runtime"]
loop --> registry["工具注册表<br/>tool_runtime.registry"]
fake --> base
adapter --> base
```

**图表来源**
- [main.py:148-156](file://main.py#L148-L156)
- [agent/loop.py:68-96](file://agent/loop.py#L68-L96)
- [llm/fake.py:11-50](file://llm/fake.py#L11-L50)
- [llm/base.py:9-68](file://llm/base.py#L9-L68)
- [llm/adapter.py:20-81](file://llm/adapter.py#L20-L81)

**章节来源**
- [llm/fake.py:1-105](file://llm/fake.py#L1-L105)
- [llm/base.py:1-68](file://llm/base.py#L1-L68)
- [llm/adapter.py:1-127](file://llm/adapter.py#L1-L127)
- [agent/loop.py:1-187](file://agent/loop.py#L1-L187)
- [main.py:1-313](file://main.py#L1-L313)
- [tests/conftest.py:1-56](file://tests/conftest.py#L1-L56)
- [tests/test_tools.py:1-113](file://tests/test_tools.py#L1-L113)
- [README.md:1-134](file://README.md#L1-L134)

## 核心组件

### FakeLLMClient

`FakeLLMClient` 是 `LLMClient` 协议的具体实现。它的关键行为如下：

- 构造函数接收一个按轮次排列的 `script`，以及脚本用尽后的默认回复内容。
- 每次 `chat()` 调用都会深拷贝 `messages` 和 `tools`，并追加到 `calls` 列表，供测试断言。
- 第 n 次调用返回 `script[n]`；超出脚本长度后返回带默认文本的 `LLMResponse`。
- 不解析、不校验、不发送网络请求。

这种设计让测试可以断言：

- 模型是否被要求调用某个工具。
- 工具名是否正确。
- 参数 JSON 字符串是否符合预期。
- 多轮对话中消息顺序是否稳定。

### LLMClient 协议

`LLMClient` 是一个 Protocol，定义统一的 `name` 属性和 `chat()` 方法。Agent 层只依赖这个接口，因此可以在不修改 `AgentLoop` 的情况下，把真实 LLM 客户端替换为 Fake LLM 客户端。

### LLMResponse 与 LLMToolCall

`LLMResponse` 表示一轮归一化的模型响应，包含文本内容、工具调用列表、模型名、结束原因和用量信息。`LLMToolCall` 表示一次工具调用，包含唯一 id、工具名和参数 JSON 字符串。

这两个数据结构是 Fake LLM 与真实 LLM 之间的契约边界。只要 Fake 客户端返回符合该结构的对象，Agent 层就不需要关心底层实现。

**章节来源**
- [llm/fake.py:11-50](file://llm/fake.py#L11-L50)
- [llm/base.py:9-68](file://llm/base.py#L9-L68)

## 架构总览

Fake LLM 并不孤立工作。它嵌入在 Agent 多轮闭环中，与适配器层、工具运行时共同完成一次问答。

```mermaid
sequenceDiagram
participant User as "用户"
participant Main as "命令行入口<br/>main.py"
participant Loop as "Agent 循环<br/>agent/loop.py"
participant Fake as "Fake LLM 客户端<br/>llm/fake.py"
participant Adapter as "消息适配<br/>llm/adapter.py"
participant Runtime as "工具运行时<br/>tool_runtime.runtime"
User->>Main : "传入问题或进入 REPL"
Main->>Loop : "构建状态并调用 run"
Loop->>Loop : "构建系统提示词与初始消息"
Loop->>Fake : "chat(messages, tools)"
Fake-->>Loop : "返回 LLMResponse"
alt "包含 tool_calls"
Loop->>Adapter : "assistant_message(response)"
Loop->>Adapter : "to_tool_calls(response, snapshot_id)"
Loop->>Runtime : "execute_many(calls, ctx, snapshot)"
Runtime-->>Loop : "ToolResultMessage 列表"
Loop->>Loop : "追加 role=tool 消息"
Loop->>Fake : "下一轮 chat"
else "纯文本回答"
Loop-->>User : "最终答案"
end
```

**图表来源**
- [main.py:148-156](file://main.py#L148-L156)
- [agent/loop.py:107-187](file://agent/loop.py#L107-L187)
- [llm/fake.py:35-50](file://llm/fake.py#L35-L50)
- [llm/adapter.py:20-81](file://llm/adapter.py#L20-L81)

## 详细组件分析

### FakeLLMClient 的行为模式

`FakeLLMClient` 的核心是“按轮次消费脚本”。第一轮返回 `script[0]`，第二轮返回 `script[1]`，以此类推。当脚本耗尽时，不再抛出异常，而是返回一个带默认内容的 `LLMResponse`。

这意味着：

- 如果测试只准备了一轮脚本，但 Agent 尝试进行第二轮调用，不会崩溃，而是得到默认文本。
- 如果希望测试“模型无限重试”，可以故意不准备足够脚本，观察上层是否因 `max_turns` 而终止。
- 如果希望测试“工具调用失败后模型修正参数”，可以让前两轮返回工具调用，第三轮返回纯文本总结。

```mermaid
flowchart TD
Start["进入 chat()"] --> Record["深拷贝 messages 与 tools<br/>追加到 calls"]
Record --> Index["计算当前轮次索引"]
Index --> HasScript{"索引小于脚本长度？"}
HasScript --> |是| ReturnScript["返回 script[index]"]
HasScript --> |否| ReturnDefault["返回默认文本响应"]
ReturnScript --> End["结束"]
ReturnDefault --> End
```

**图表来源**
- [llm/fake.py:35-50](file://llm/fake.py#L35-L50)

**章节来源**
- [llm/fake.py:11-50](file://llm/fake.py#L11-L50)

### 工具调用模拟

Fake LLM 提供了两个快速构造函数：

- `tool_call_response(*calls, content=None)`：生成一个带工具调用的 `LLMResponse`，并可附带伴随文本。
- `call(call_id, name, arguments)`：生成一次 `LLMToolCall`，其中 `arguments` 是原始 JSON 字符串。

这两个函数配合使用，可以快速构造“模型想调用天气工具”“模型想调用数据库工具”等典型场景。由于 `arguments` 不做校验，测试也可以故意传入非法 JSON，用于验证下游解析与错误处理。

`build_offline_demo_script()` 则提供一个完整的三轮演示脚本：

1. 第一轮：调用天气工具，附带“我先查一下北京天气”的文本。
2. 第二轮：调用数据库工具，附带“再查一下用户数量”的文本。
3. 第三轮：返回纯文本总结，说明整条链路已完成。

这个脚本适合用于离线演示、REPL 测试、以及端到端回归测试。

**章节来源**
- [llm/fake.py:53-105](file://llm/fake.py#L53-L105)

### 与 Agent 循环的集成

`AgentLoop` 通过构造注入接收 `LLMClient`。它不关心这是 Fake 还是真实客户端。每轮流程如下：

1. 从注册表重建 Snapshot。
2. 调用 `llm.chat(messages, tools)`。
3. 若捕获 `LLMError`，返回结构化失败结果，不向上抛异常。
4. 若响应没有 `tool_calls`，视为最终答案。
5. 若有 `tool_calls`，追加 assistant 消息，转换为 `ToolCall`，交给 `ToolRuntime.execute_many()`。
6. 将执行结果转为 `role=tool` 消息，追加到历史，继续下一轮。
7. 达到 `max_turns` 后返回最大轮次耗尽的结果。

```mermaid
flowchart TD
TurnStart["开始一轮"] --> BuildSnapshot["重建快照"]
BuildSnapshot --> Chat["调用 llm.chat"]
Chat --> ErrorCheck{"抛出 LLMError？"}
ErrorCheck --> |是| ReturnError["返回 llm_error 结果"]
ErrorCheck --> |否| HasTools{"有 tool_calls？"}
HasTools --> |否| FinalAnswer["返回 final_answer"]
HasTools --> |是| AppendAssistant["追加 assistant 消息"]
AppendAssistant --> ConvertCalls["转换为 ToolCall"]
ConvertCalls --> ExecuteMany["执行工具"]
ExecuteMany --> AppendToolMessages["追加 role=tool 消息"]
AppendToolMessages --> NextTurn{"超过 max_turns？"}
NextTurn --> |否| TurnStart
NextTurn --> |是| MaxTurns["返回 max_turns 结果"]
```

**图表来源**
- [agent/loop.py:107-187](file://agent/loop.py#L107-L187)

**章节来源**
- [agent/loop.py:68-187](file://agent/loop.py#L68-L187)

### 与 CLI 的切换点

CLI 通过 `create_llm_client(settings, offline=args.offline)` 创建 LLM 客户端。当传入 `--offline` 时，会启用 Fake LLM；否则使用真实 DeepSeek 客户端。

Banner 输出也会显示当前模式是 `offline(Fake LLM)` 还是具体模型名称。这使得开发者可以一眼看出当前运行的是离线模拟还是真实模型。

**章节来源**
- [main.py:38-46](file://main.py#L38-L46)
- [main.py:148-156](file://main.py#L148-L156)
- [main.py:169-180](file://main.py#L169-L180)

## 依赖关系分析

Fake LLM 的依赖非常有限，这有利于测试隔离：

- 依赖 `llm.base.LLMClient`、`LLMResponse`、`LLMToolCall`。
- 不依赖 `ToolRuntime`、`ToolRegistry`、`ToolContext`。
- 不依赖网络、API Key、环境变量。
- 不依赖具体厂商 SDK。

```mermaid
classDiagram
class LLMClient {
<<Protocol>>
+string name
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
class FakeLLMClient {
+name
-_script
-_default_content
+calls
+__init__(script, default_content)
+chat(messages, tools) LLMResponse
}
LLMClient <|.. FakeLLMClient : "实现"
LLMResponse o-- LLMToolCall : "包含"
FakeLLMClient ..> LLMResponse : "返回"
FakeLLMClient ..> LLMToolCall : "构造"
```

**图表来源**
- [llm/base.py:9-68](file://llm/base.py#L9-L68)
- [llm/fake.py:11-50](file://llm/fake.py#L11-L50)

**章节来源**
- [llm/base.py:1-68](file://llm/base.py#L1-L68)
- [llm/fake.py:1-105](file://llm/fake.py#L1-L105)

## 性能与稳定性考量

Fake LLM 的性能特征很明确：

- 时间复杂度接近 O(1)，主要开销是深拷贝入参和列表索引。
- 空间复杂度取决于 `calls` 记录的累积量，测试中应关注长对话场景下的内存占用。
- 没有 I/O、没有锁竞争、没有随机延迟。

稳定性方面需要注意：

- 脚本耗尽不会抛异常，而是返回默认文本。测试必须显式覆盖“脚本不足”的场景。
- `arguments` 不做校验，可能产生非法 JSON。下游解析失败应由 `ToolRuntime` 或适配器层处理，Fake 层不应掩盖错误。
- `calls` 是可变列表，测试结束后如需复用实例，应重置或新建实例，避免历史调用污染后续断言。

## 测试场景与用例编写指南

### 基础场景

| 场景 | 配置方式 | 期望行为 |
|---|---|---|
| 纯文本回答 | 传入单元素 `LLMResponse` | 第一轮即返回最终答案 |
| 单次工具调用 | 传入含 `tool_calls` 的响应 | 执行工具后进入下一轮 |
| 多轮工具调用 | 传入多个含 `tool_calls` 的响应 | 多次执行工具，直到纯文本收尾 |
| 脚本耗尽 | 不准备足够脚本 | 返回默认文本，不抛异常 |
| 空脚本 | 传入 `None` 或空列表 | 始终返回默认文本 |

### 成功响应

成功响应的关键是让最后一轮返回不含 `tool_calls` 的 `LLMResponse`。Agent 循环会在没有工具调用时返回 `final_answer`。

### 错误响应

Fake LLM 本身不抛业务错误。若需要模拟 LLM 层失败，应在更高层或自定义客户端中抛出 `LLMError`；`AgentLoop` 会捕获它并返回 `terminated_reason="llm_error"`。

若需要模拟工具执行失败，应通过 `ToolRuntime` 和 `ToolPolicy` 返回结构化错误，而不是在 Fake 层伪造。

### 超时模拟

Fake LLM 不实现超时。超时应由 `ToolRuntime` 的 `asyncio.wait_for` 机制处理。测试超时场景时，应针对工具执行而非 LLM 调用。

### 常见测试写法思路

1. 使用 `tool_call_response` 和 `call` 构造工具调用响应。
2. 使用 `build_offline_demo_script` 获得完整离线演示脚本。
3. 断言 `fake.calls` 中的 `messages` 与 `tools`。
4. 断言 `AgentRunResult.answer`、`turns`、`terminated_reason`。
5. 断言工具执行结果的 `ok`、`error.code`、`content`。

`tests/test_tools.py` 展示了如何构造 `ToolCall` 并断言工具执行结果，可作为 Fake LLM 与工具运行时联调的参考。

**章节来源**
- [llm/fake.py:53-105](file://llm/fake.py#L53-L105)
- [agent/loop.py:107-187](file://agent/loop.py#L107-L187)
- [tests/test_tools.py:16-113](file://tests/test_tools.py#L16-L113)

## 调试技巧与故障排查

### 常见问题

| 现象 | 可能原因 | 排查方向 |
|---|---|---|
| 模型一直不调用工具 | 脚本中没有 `tool_calls` | 检查 `tool_call_response` 是否传入 `call` |
| 工具调用无法配对 | `call_id` 未回填或未透传 | 检查 `assistant_message` 与 `role=tool` 消息 |
| 脚本提前耗尽 | 脚本长度小于实际轮次 | 增加脚本或断言 `terminated_reason` |
| 参数解析失败 | `arguments` 不是合法 JSON | 检查 `call` 传入的字符串格式 |
| 权限拒绝 | 上下文缺少权限 | 检查 `ToolContext.permissions` |
| 高风险工具被拒 | 未开启 `allow_high_risk` | 检查策略配置 |
| 超时 | 工具执行耗时过长 | 检查 `ToolRuntime` 超时配置 |

### 调试建议

1. 使用 CLI 的 `--trace` 打印 `snapshot_id` 与可用工具。
2. 使用 CLI 的 `--show-messages` 打印完整消息序列。
3. 在测试中读取 `fake.calls`，确认每轮发给模型的 `messages` 与 `tools`。
4. 使用 `--disable-tool` 或 `/disable` 验证工具停用行为。
5. 使用 `--permissions` 或 `/permissions` 验证权限判定。
6. 使用 `--allow-high-risk` 验证高风险审批分支。
7. 使用 `pytest` 运行全部测试，确保 Fake LLM 与真实运行时行为一致。

**章节来源**
- [main.py:38-46](file://main.py#L38-L46)
- [main.py:82-97](file://main.py#L82-L97)
- [main.py:169-180](file://main.py#L169-L180)
- [README.md:73-82](file://README.md#L73-L82)
- [README.md:108-121](file://README.md#L108-L121)

## 结论

Fake LLM 客户端是一个轻量、确定性强、零网络依赖的模型替身。它通过脚本化响应、工具调用模拟和请求记录，为 Agent 工具运行时提供了可靠的开发与测试基础。

在实际使用中，应把它视为“契约实现”而非“业务实现”：

- 用它验证消息结构、工具调用顺序、错误回喂、最大轮次终止等行为。
- 不要用它模拟网络超时、鉴权失败、限流等真实 LLM 特有行为；这些应由真实客户端或更高层测试覆盖。
- 保持 `LLMClient` 协议一致性，确保未来切换到真实 LLM 时无需修改 Agent 编排逻辑。

配合 CLI 的离线模式、REPL 命令和 pytest 夹具，Fake LLM 可以让开发者在没有外部依赖的情况下，快速验证 Agent 的完整能力。