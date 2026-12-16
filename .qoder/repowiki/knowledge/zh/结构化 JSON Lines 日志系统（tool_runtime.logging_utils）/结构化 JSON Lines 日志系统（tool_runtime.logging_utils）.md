---
kind: logging_system
name: 结构化 JSON Lines 日志系统（tool_runtime.logging_utils）
category: logging_system
scope:
    - '**'
source_files:
    - tool_runtime/logging_utils.py
    - main.py
    - app/config.py
    - tool_runtime/runtime.py
    - tool_runtime/registry.py
    - llm/deepseek.py
---

## 1. 使用的框架与工具

- 基于 Python 标准库 `logging`，未引入第三方日志框架。
- 自定义 `JsonLineFormatter` 将每条日志序列化为单行 JSON（JSON Lines），便于 `grep / jq / 采集`。
- 日志名称固定为 `LOGGER_NAME = "tool_runtime"`，通过 `getLogger(LOGGER_NAME)` 全局获取。
- 日志级别由 `Settings.log_level`（默认 `INFO`）控制，来自 `.env` 的 `LOG_LEVEL`。

## 2. 关键文件

- `tool_runtime/logging_utils.py`：日志初始化、格式化器、敏感字段脱敏、事件记录辅助函数。
- `main.py`：CLI 入口，调用 `setup_logging(settings.log_file, settings.log_level)` 完成全局装配。
- `app/config.py`：`Settings` dataclass 定义 `log_level`、`log_file` 等配置项，从 `.env` 加载。
- `tool_runtime/runtime.py`：工具执行主流程，使用 `log_event(...)` 输出 `tool.call` 事件。
- `tool_runtime/registry.py`：注册表操作（unregister/disable/enable/snapshot.build）通过 `log_event` 输出事件。
- `llm/deepseek.py`：LLM 客户端接受可选 `logger: logging.Logger | None` 参数，可注入统一 logger。

## 3. 架构与约定

### 3.1 初始化入口
`main.py` 中 `build_state()` 先 `load_settings()`，再调用 `setup_logging(log_file, log_level)`，返回的 `logger` 被注入到 `ToolRegistry`、`ToolRuntime`、`AgentLoop` 等组件。`setup_logging` 会：
- 获取名为 `tool_runtime` 的 logger，设置 level 并 `propagate = False`；
- 清理已有 handlers 避免重复追加；
- 若指定 `log_file`，创建 `FileHandler(path, encoding="utf-8")`，level 强制为 `DEBUG`；
- 始终添加一个 `StreamHandler(stream=sys.stderr)`，level 强制为 `ERROR`，避免结构化日志淹没 CLI 演示输出。

### 3.2 结构化字段
`JsonLineFormatter.format` 输出字段：
- `ts`：UTC ISO 时间（毫秒精度）
- `level`：levelname
- `event`：取自 `record.event`，回退到 `getMessage()`
- 其余字段来自 `record.fields`，经 `jsonable()` 序列化

### 3.3 安全约束
`logging_utils.py` 顶部 docstring 明确声明两条安全约束：
- 绝不记录 API Key、密码等敏感值；
- 参数只记录键名与长度，敏感键打码，不落完整业务数据。

实现上：
- `SENSITIVE_KEYWORDS = ("password", "passwd", "secret", "token", "api_key", "apikey", "authorization", "credential")`；
- `mask_value(key, value)` 对匹配敏感关键词的值替换为 `"***"`；
- `summarize_arguments(arguments)` 返回 `{"keys": [...], "lengths": {...}}`，敏感键值为 `"***"`，非敏感键仅记录 `len(value)` 或 `1`。

### 3.4 事件记录方式
统一通过 `log_event(logger, event, level=INFO, **fields)` 记录，内部调用 `logger.log(level, event, extra={"event": event, "fields": fields})`。

各模块使用约定：
- `runtime.py`：在 `_finish()` 中记录 `tool.call`，携带 `trace_id`、`session_id`、`snapshot_id`、`tool`、`tool_call_id`、`risk`、`stage`、`ok`、`error_code`、`duration_ms`、`truncated`、`arguments=summarize_arguments(...)`；异常路径用 `self.logger.exception("handler 未捕获异常", extra={...})` 与 `self.logger.exception("runtime 内部异常", extra={...})`。
- `registry.py`：记录 `tool.unregister`、`tool.disable`（WARNING）、`tool.enable`、`snapshot.build`。
- `deepseek.py`：构造函数接受可选 `logger`，用于 LLM 侧日志。

### 3.5 配置来源
`Settings.log_level` 默认 `"INFO"`，`Settings.log_file` 默认 `PROJECT_ROOT / "logs" / "agent.log"`，均从环境变量 `LOG_LEVEL`、`LOG_FILE` 覆盖（`app/config.py` 的 `load_settings()`）。CLI 支持 `--log-file` 覆盖。

## 4. 约定与约束

- **命名空间**：所有结构化日志统一使用 logger name `tool_runtime`（`logging_utils.py` 常量）。
- **格式**：全部输出为 JSON Lines 单行 JSON，由 `JsonLineFormatter` 保证。
- **控制台 vs 文件**：控制台 handler 仅输出 `ERROR` 及以上，文件 handler 输出 `DEBUG` 及以上（`setup_logging` 硬编码）。
- **敏感信息**：禁止直接记录敏感字段；参数摘要通过 `summarize_arguments` 仅保留键名与长度，敏感键写 `"***"`（`logging_utils.py` 顶层 docstring + `SENSITIVE_KEYWORDS`）。
- **事件命名**：事件名使用点号分隔的短词（如 `tool.call`、`tool.unregister`、`tool.disable`、`tool.enable`、`snapshot.build`、`tool.exception`、`runtime.exception`）。
- **关联字段**：跨请求追踪使用 `trace_id`、`session_id`、`snapshot_id`、`tool_call_id` 等字段随事件下发。
- **异常堆栈**：通过 `logger.exception(...)` 输出堆栈，业务错误统一走 `ToolError` + `log_event` 而非抛异常。
- **配置驱动**：日志级别与文件路径由 `Settings` 提供，CLI 可通过 `--log-file` 覆盖（`main.py`）。
