---
kind: error_handling
name: ToolRuntime 结构化错误体系与执行流水线收敛
category: error_handling
scope:
    - '**'
source_files:
    - tool_runtime/errors.py
    - tool_runtime/runtime.py
    - tool_runtime/validation.py
    - tool_runtime/policy.py
    - tool_runtime/models.py
    - tool_runtime/logging_utils.py
---

## 1. 采用的系统/方法

本仓库没有使用第三方异常框架，而是自建了一套**基于枚举的错误码 + dataclass 结构化错误对象**的体系，核心位于 `tool_runtime/errors.py`：

- `ToolErrorCode(str, Enum)`：集中声明所有工具调用失败场景（`TOOL_NOT_FOUND`、`TOOL_DISABLED`、`SCHEMA_MISMATCH`、`INVALID_ARGUMENTS`、`PERMISSION_DENIED`、`RISK_NOT_APPROVED`、`TIMEOUT`、`BUSINESS_ERROR`、`HANDLER_ERROR`、`INTERNAL_ERROR`）。
- `ToolError`：不可变 dataclass，包含 `code`、`message`、`details`、`retryable`，并提供 `to_dict()` 用于 JSON 序列化。
- `ToolExecutionError(Exception)`：Handler / 校验层主动抛出的结构化失败；其 `to_tool_error()` 直接映射为 `ToolError`。
- `business_error(...)`：便捷工厂，供业务 Handler 返回“模型可读、可换参数重试”的业务失败。

设计约束在 `errors.py` 文件头注释中明确写出：**ToolRuntime 的任何失败都必须收敛成一个可 JSON 序列化的 ToolError，不允许把 Python 异常/堆栈泄漏给 LLM 或上层调用方。**

## 2. 关键文件

| 文件 | 职责 |
|---|---|
| `tool_runtime/errors.py` | 错误码枚举、`ToolError`、`ToolExecutionError`、`jsonable`/`preview`/`try_json_dumps` 辅助函数 |
| `tool_runtime/runtime.py` | `ToolRuntime.execute` 唯一执行入口，顺序流水线 + 统一兜底 |
| `tool_runtime/validation.py` | pydantic v2 参数校验，失败转 `INVALID_ARGUMENTS` |
| `tool_runtime/policy.py` | 权限检查 → 风险审批，返回 `ToolError | None` |
| `tool_runtime/models.py` | `ToolResultMessage.payload()` / `content_json()` 最终回喂 LLM 的通道 |
| `tool_runtime/logging_utils.py` | JSON Lines 结构化日志，敏感字段打码 |

## 3. 架构与约定

### 3.1 执行流水线（`ToolRuntime.execute`）

`runtime.py` 顶部注释把阶段编号硬编码为契约，任何一步失败都返回结构化的 `ToolResultMessage`，永不向上抛出异常：

0. `tool_call_id` 非空校验 → `INTERNAL_ERROR`
1. registry 解析（未注册 / 已停用）→ `TOOL_NOT_FOUND` / `TOOL_DISABLED`
2. Snapshot 一致性复核（防 TOCTOU / 漂移）→ `TOOL_DISABLED` / `SCHEMA_MISMATCH`
3. arguments 解析 + pydantic 校验 → `INVALID_ARGUMENTS`
4. 权限检查 → `PERMISSION_DENIED`
5. 风险等级审批 → `RISK_NOT_APPROVED`
6. 带超时执行 handler → `TIMEOUT` / `BUSINESS_ERROR` / `HANDLER_ERROR`
7. 结果序列化 / 截断，落结构化日志
8. 返回 `ToolResultMessage`（永不向上抛异常）

每个阶段通过局部 `fail(error, stage)` 闭包统一收尾，并记录当前 `stage` 到日志。

### 3.2 异常收敛规则

- `asyncio.CancelledError` 在 handler 调用处和 `execute` 外层都被显式 `raise`，不降级为 `INTERNAL_ERROR`。
- handler 内 `ToolExecutionError` 被捕获后调用 `exc.to_tool_error()` 转为 `ToolError`。
- handler 内其它 `Exception` 一律走 `except Exception` 分支：记录 `logger.exception`，返回 `HANDLER_ERROR`，且 `retryable=False`；异常类型名与消息经 `preview(..., 200)` 截断后放入 `details`，**原始堆栈不泄露**。
- `execute` 最外层 `except Exception` 兜底，返回 `INTERNAL_ERROR`。
- 结果序列化失败（`try_json_dumps` 返回 `None`）时，`ok` 被置为 `False` 并转为 `HANDLER_ERROR`。

### 3.3 校验与策略的错误语义

- `validation.validate_arguments`：JSON 解析失败、非 dict、pydantic `ValidationError` 全部 `raise ToolExecutionError(ToolErrorCode.INVALID_ARGUMENTS, ..., retryable=True)`，错误详情携带 `path` / `type` / `message` / `input_preview`。
- `policy.check_permission` / `check_risk`：返回 `ToolError | None`，`None` 表示放行；拒绝时分别返回 `PERMISSION_DENIED` / `RISK_NOT_APPROVED`，并在 `details` 中附带缺失权限、授予权限、principal、risk_level、approval_hint 等上下文。

### 3.4 结果回喂与日志

- `ToolResultMessage.payload()` 是唯一的回喂通道：成功时输出 `{ok, tool, data}`，失败时输出 `{ok, tool, error: {code, message, details, retryable}}`。
- `content_json()` 用 `try_json_dumps` 兜底，若仍不可序列化则退化为固定 `HANDLER_ERROR` 文本。
- `_finish` 统一计算 `duration_ms`、写入 `log_event("tool.call", ...)`，成功用 `INFO`、失败用 `WARNING`，并把 `error_code`、`stage`、`truncated`、`arguments` 摘要一并落盘。
- `logging_utils.JsonLineFormatter` 输出 JSON Lines；`summarize_arguments` 只记录键名与长度，命中 `SENSITIVE_KEYWORDS`（password/passwd/secret/token/api_key/authorization/credential 等）的值替换为 `***`。

### 3.5 超时与预算

- `_budget` 取 `definition.timeout_s` 与 `ctx.remaining()` 的较小值；不足时直接返回 `TIMEOUT`（`retryable=True`），不进入 handler。
- handler 通过 `asyncio.wait_for(..., timeout=budget)` 强制超时，`TimeoutError` 转为 `TIMEOUT`。

## 4. 观察到的约定与约束

- **约定**：所有工具调用的失败路径最终都收敛为 `ToolError`，并通过 `ToolResultMessage.error` 暴露给上层；Python 异常不会穿透到 Agent / LLM 层。
- **约定**：`ToolExecutionError` 是 Handler 与校验层对外抛出的唯一异常类型，业务失败应使用 `business_error(...)` 构造。
- **约定**：`retryable` 字段区分“模型可自行修正并重试”（如 `INVALID_ARGUMENTS`、`TIMEOUT`）与“不应重复相同参数重试”（如 `HANDLER_ERROR`、`INTERNAL_ERROR`）。
- **约定**：`ToolContext` 是权限与审批的唯一来源，模型无法通过参数影响判定（见 `policy.py` 文件头注释）。
- **约定**：`ToolSchema` / `ToolSnapshot.public_tools()` 是面向模型的唯一出口，`ToolDefinition` 中的 `handler` 引用永不下发。
- **约束**：`schema_from_model` 要求 `ArgsModel` 必须声明 `model_config = ConfigDict(extra='forbid')`，否则注册期即抛 `ValueError`，保证 schema 与校验行为一致。
- **约束**：工具名必须匹配 `TOOL_NAME_PATTERN`（`^[a-zA-Z0-9_-]{1,64}$`），注册期失败而非等到 API 400。
- **约束**：日志绝不记录 API Key / 密码等敏感值，参数只记录键名与长度（见 `logging_utils.py` 文件头安全约束）。