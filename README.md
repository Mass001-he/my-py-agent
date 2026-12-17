# Agent Tool Runtime（DeepSeek）

一个最小但完整的 **Agent Tool Runtime**：把「LLM 想调用工具」这件事，变成一条受控、可审计、失败可解释的执行流水线。同时演示两个真实工程问题：**同名工具多版本共存** 与 **多租户 / 多角色能力面隔离**；并已接入 **MCP 接入层**（Host / Client / Server），把外部 MCP server 的工具统一注册进同一注册表、标注来源与 TTL 后经同一 Runtime 执行。

```
身份(tenant, role) ──▶ 能力面 profile ──▶ Snapshot ──▶ LLM ──tool_call──▶ Runtime ──▶ Handler
                                              ▲                                  │
                                              └──── role=tool(结构化结果) ◀────────┘
```

## 1. 分层结构（依赖单向向下）

| 层 | 目录/文件 | 职责 | 关键约束 |
|---|---|---|---|
| L1 契约 | `tool_runtime/models.py`、`errors.py` | `ToolSchema`/`ToolDefinition`/`ToolEntry`/`ToolSnapshot`/`ToolCall`/`ToolResultMessage`/`ToolError`；`ToolSource`/`SchemaMode`（来源与校验模式）；错误码含 `TOOL_EXPIRED` | 零 IO；`ToolSchema` 是模型唯一可见视图 |
| L2 策略 | `validation.py`、`capability.py`、`tool_state.py`、`registry.py`、`policy.py`、`logging_utils.py`、`context.py`、`sources.py`、`catalog.py` | pydantic 与外部 JSON Schema 校验、能力面与租户策略、启停状态持久化、注册与快照（含来源与 TTL 状态、`build_external_definition`）、`ToolCatalog`（能力面合并 / 来源 overlay / 版本治理 / 刷新协调）、`ToolRefresher`/`ToolSourceProvider` 来源契约、权限与风险、结构化日志 | 模型无法影响任何判定；外部（MCP）工具也必须注册进 Registry |
| L3 执行 | `tool_runtime/runtime.py` | **唯一**调用 `Handler.handle()` 的地方；第 4.5 步 TTL 检查、第 6 步按 `schema_mode` 分派校验 | 流水线顺序硬编码，失败一律结构化 |
| L4 适配 | `llm/adapter.py`、`deepseek.py`、`fake.py` | 消息 ↔ 契约转换、DeepSeek 客户端、离线 Fake 客户端 | 不接触 Handler |
| MCP 接入 | `mcp_source/`（`host.py`、`protocol.py`、`handler.py`、`config.py`、`naming.py`、`schema.py`、`fake.py`） | MCP Host / Client 协议 / 工具发现与名称映射 / schema 规范化 / `MCPToolHandler` / TTL 刷新 / `FakeMCPClient`（能力面 overlay、版本治理与刷新协调委托 `tool_runtime.catalog.ToolCatalog`） | 只把远端工具变成 Registry 里的外部定义，调用仍走 Runtime；不采信 server 自报策略 |
| L5 编排 | `agent/loop.py` | 多轮 LLM ↔ Tool 闭环、max_turns、快照前可选 `tool_refresher.ensure_fresh()`（由 `ToolCatalog` 或来源宿主提供）、注入 `catalog` 时动态解析能力面 | 每轮用「能力面 + ctx」重建 Snapshot |
| L0 工具 | `tools/weather.py`、`database.py`、`ops.py`、`seed.py` | 4 个本地工具版本 + sqlite 种子 | 只实现“怎么查”，不决定“能不能调” |
| 数据 | `mock/weather_mock.py` | 离线天气 mock 数据集 | 无网络、可复现 |
| 入口 | `main.py`、`app/config.py` | CLI（单次问答 + REPL）、配置 | 唯一 `asyncio.run` 点；**MCP 的 CLI 装配属 M2，当前 `main.py` 尚未加载 MCP** |

三条硬性禁令的落地方式：

1. **不把工具实现暴露给模型**：`ToolSnapshot.public_tools()` 只能访问 `ToolEntry`（name/version/description/parameters/risk），`handler` 引用只存在于 `ToolDefinition`；`tests/test_contract_leak.py` 递归断言模型侧结构里不存在任何 callable。
2. **不跳过 Registry / Snapshot / Schema / Runtime 直调 Handler**：Handler 实例只被 `ToolRegistry` 持有，`Handler.handle()` 全项目只有 `ToolRuntime.execute()` 一处调用；Agent 层拿不到 Registry 里的 `ToolDefinition`。
3. **不省略校验 / 权限 / 结构化错误 / tool_call_id**：全部写在 `ToolRuntime.execute()` 的固定流水线里，`tool_call_id` 从 LLM 到 `role=tool` 消息全程原样透传。

## 2. 执行流水线

`ToolRuntime.execute(call, ctx, snapshot)` 的固定顺序（任一步失败都返回 `ToolResultMessage(ok=False)`，**永不抛异常**）。`snapshot` 是必填参数：留一个 `None` 后门就等于允许任何调用方绕过能力面裁剪。

| 步骤 | 检查 | 失败错误码 |
|---|---|---|
| 0 | `tool_call_id` 非空 | `INTERNAL_ERROR` |
| 1 | 快照绑定解析（工具是否在本轮视图里） | `TOOL_NOT_AVAILABLE` |
| 2 | 按快照钉住的版本取定义 | `TOOL_VERSION_UNAVAILABLE` |
| 3 | 族级 / 版本级启停 | `TOOL_DISABLED` |
| 4 | 版本发布状态 | `TOOL_RETIRED` |
| 4.5 | TTL 是否过期（MCP 远端工具定义有效期） | `TOOL_EXPIRED`（`retryable=True`，`stage=ttl`） |
| 5 | 快照一致性（防 TOCTOU / 漂移） | `SCHEMA_MISMATCH` |
| 6 | arguments JSON 解析 + 参数校验（本地 pydantic `extra="forbid"`；MCP 外部 JSON Schema） | `INVALID_ARGUMENTS`（`details.errors[].path`） |
| 7 | 权限（`required_permissions` ⊆ `ctx.permissions`，执行期兜底） | `PERMISSION_DENIED` |
| 8 | 风险等级（HIGH/CRITICAL 需审批） | `RISK_NOT_APPROVED` |
| 9 | `asyncio.wait_for` 超时执行 Handler | `TIMEOUT`（`retryable=True`） |
| 10 | Handler 主动抛出的业务失败 / 未捕获异常 | `BUSINESS_ERROR` / `HANDLER_ERROR`（不外泄堆栈） |
| 11 | 结果序列化 + 超长截断 | 标记 `truncated` |

错误统一形如：

```json
{"ok": false, "tool": "db_query", "error": {"code": "INVALID_ARGUMENTS", "message": "参数校验失败（1 处）", "details": {"reason": "schema_validation_failed", "errors": [{"path": "sql", "type": "string_too_short"}]}, "retryable": true}}
```

`details` 只放「模型据此能改进调用」的信息；租户 / 缺失权限全集 / 版本表这类内部信息进 `internal_details`，只落日志、不回喂模型。

> 不想读代码？`docs/` 下有三篇图文文档：
> - [docs/execution-flow.md](docs/execution-flow.md)：一条完整命令（含 `--permissions` 演示）的三张流程图 + 逐步对照表 + 命令速查
> - [docs/tool-lifecycle.md](docs/tool-lifecycle.md)：工具的注册、发现、执行三个阶段拆解，含快照指纹、漂移检测与错误码细节
> - [docs/mcp-integration.md](docs/mcp-integration.md)：MCP 接入专题（Host / Client / Server、配置、发现注册、TTL 刷新、能力面 overlay 由 `ToolCatalog` 统一治理、错误映射与测试索引）

## 3. 快速开始

```powershell
python -m pip install -r requirements.txt

# ① 离线跑通闭环（不需要 API Key）
python main.py --offline "北京天气怎么样？顺便看下 users 表有多少行"

# ② 真机 DeepSeek（读取 .env 中的 DEEPSEEK_API_KEY / BASE_URL / MODEL）
python main.py "北京今天天气怎么样？顺便查下 users 表有多少行"

# ③ REPL 多轮交互
python main.py --repl
python main.py --repl --disable-tool db_query          # 停用整个工具族（所有版本）
python main.py --repl --disable-tool weather_get_weather@1.0.0   # 只停一个版本
```

> Windows 下如果要用管道喂中文输入，先执行 `$OutputEncoding = [System.Text.UTF8Encoding]::new($false)`；直接交互输入没有这个问题。

REPL 命令：`/tools`（全部版本 + 启停/发布状态）、`/visible`（当前能力面可见工具 + snapshot_id）、`/schema <name>[@version]`、`/disable <name>[@version]`、`/enable <name>[@version]`、`/retire <name>@<version>`、`/profiles`、`/profile <name>`、`/permissions [csv]`、`/allow-high-risk`、`/trace`、`/messages`、`/exit`。

### 演示四类场景

```powershell
# 能力面隔离：客服看不到运维工具（模型收到的 tools 里就没有它）
python main.py --offline --role customer_service "看下 payment-api 的服务状态"

# 租户隔离：切租户 = 换库文件（data/tenants/<tenant>/demo.db）
python main.py --offline --tenant acme "查下 users 表有多少行"

# 族级停用：运维一句话关掉整个工具，所有版本一起下线
python main.py --offline --disable-tool db_query "查用户数"

# 权限裁剪：快照期就裁掉无权工具 + 执行期兜底
python main.py --offline --permissions tool.weather.read "查用户数"
```

`INVALID_ARGUMENTS` / `TIMEOUT` / `RISK_NOT_APPROVED` / `HANDLER_ERROR` 由 `tests/test_validation.py`、`tests/test_runtime.py`、`tests/test_policy.py` 覆盖。

> **MCP 当前状态**：`mcp_source` 接入层已完成（M0 / M1），可用 `FakeMCPClient` 离线跑通「发现 → 注册 → 快照 → 执行 → TTL 刷新」闭环；真实 SDK 适配器与 `main.py` 的 CLI 装配属于 M2，尚未落地，因此上面的 `python main.py ...` 命令**不会连接 MCP server**。配置示例见 [mcp_config.example.json](mcp_config.example.json)，完整机制见 [docs/mcp-integration.md](docs/mcp-integration.md)。

## 4. 多租户与多版本

### 4.1 三个正交维度

| 维度 | 载体 | 回答的问题 |
|---|---|---|
| `tenant_id` | `ToolContext` / `TenantPolicy` | 这是**谁的数据**（库文件物理隔离） |
| `role` → `profile` | `TenantPolicy` / `CapabilityProfile` | 这个岗位**能看到哪些工具、钉哪个版本** |
| `permissions` | `ToolContext` | 这个调用**能不能真的执行** |

能力面是**白名单**（不在表里即不可见，默认拒绝），`permissions` 是**执行许可**；两者都在 `ToolRegistry.build_snapshot(profile=..., ctx=...)` 里体现，但作用点不同：前者决定「看不看得到」，后者决定「快照期裁不裁 + 执行期放不放」。

### 4.2 能力面与租户策略

```python
DEFAULT_PROFILES = {
    "customer_service": CapabilityProfile("customer_service", {
        "weather_get_weather": "1.0.0",   # 客服钉旧版
        "db_query": "1.0.0",
    }),
    "ops": CapabilityProfile("ops", {
        "weather_get_weather": "1.1.0",   # 运维钉新版（同族多版本）
        "db_query": "1.0.0",
        "ops_service_status": "1.0.0",    # 只有运维能看到
    }),
}
DEFAULT_TENANTS = {
    "demo-tenant": TenantPolicy("demo-tenant", {"customer_service": "customer_service", "ops": "ops"}),
    "acme":        TenantPolicy("acme",        {"customer_service": "customer_service", "ops": "ops"}),
}
```

启动期 `validate_assembly()` 校验「能力面引用的版本存在」与「租户引用的能力面存在」，配置错误炸在启动而不是运行期变成“AI 莫名变傻”。

### 4.3 版本生命周期

| 动作 | 粒度 | 语义 | 可否恢复 |
|---|---|---|---|
| `disable(name)` | 族级 | 整个工具（所有版本）下线 | 可 `enable` |
| `disable(name, version)` | 版本级 | 只摘掉某个灰度版本 | 可 `enable` |
| `retire(name, version)` | 版本级 | 不再进入新快照，在途调用返回 `TOOL_RETIRED` | 不可逆 |
| `set_release_status(...)` | 版本级 | `ACTIVE` / `DEPRECATED`（告警）/ `RETIRED` | 半可逆 |

注册键是 `(name, version)`，持久化键是 `name@version`。启停与发布状态写入 `data/tool_state.json`（`tempfile` + `os.replace` 原子写），**重启不丢运维操作**。

外部工具（MCP）额外带 `ttl_s`：`RegisteredTool.expires_at = registered_at + ttl_s`，到期后该版本不再进入新快照（`skipped["expired"]`），旧快照调用返回 `TOOL_EXPIRED`（`retryable=True`，`stage=ttl`）；`renew_ttl()` 续期；本地工具 `ttl_s=None` 永不过期。详见第 8 节。

## 5. 四个示例工具（三个工具族，四个版本）

| 工具 | 版本 | 参数（pydantic 派生 schema） | 风险 | 权限 | 超时 |
|---|---|---|---|---|---|
| `weather_get_weather` | 1.0.0 | `city`、`unit: "c"\|"f"` | LOW | `tool.weather.read` | 3s |
| `weather_get_weather` | 1.1.0 | 上一版 + `include_forecast: bool` | LOW | `tool.weather.read` | 3s |
| `db_query` | 1.0.0 | `sql`、`params: list`、`limit: 1..200` | MEDIUM | `tool.db.read` | 5s |
| `ops_service_status` | 1.0.0 | `service`、`window_minutes: 1..240` | MEDIUM | `tool.ops.read` | 3s |

- 天气数据来自 `mock/weather_mock.py`（9 个城市 + 英文别名），**纯离线**；未知城市返回 `BUSINESS_ERROR` 并附 `supported_cities`。
- 数据库按租户隔离：`data/tenants/<tenant_id>/demo.db`（`users` 5 行 / `orders` 8 行），五层防御：Runtime 权限与风险 → SQL 守卫（仅 `SELECT`/`WITH`、禁多语句/注释/写关键字）→ `mode=ro` 只读连接 → 行数上限与结果截断 → 每租户独立库文件（漏写租户条件也查不到别人的表）。
- `ops_service_status` 的返回里带 `tenant_id`，证明租户标识真的通过 `ToolContext` 流到了业务层。
- 工具名必须匹配 `^[a-zA-Z0-9_-]{1,64}$`，版本号匹配 `^[0-9A-Za-z][0-9A-Za-z._-]{0,31}$`，注册期即校验，避免线上 400。

## 6. 权限与风险

- 权限来源只能是 `ToolContext`（宿主注入），模型无法通过参数影响。
- 支持通配：`*` 授予全部，`tool.*` 授予命名空间前缀。
- 快照期先按权限裁剪（不下发必然失败的工具）；执行期再查一次，防“快照后被撤权”的 TOCTOU。
- `RiskLevel`：`LOW`/`MEDIUM` 直接执行；`HIGH`/`CRITICAL` 需要 `ctx.approvals` 含工具名或等级，或开启 `allow_high_risk`（`--allow-high-risk`）。

## 7. 快照与日志

- 每轮 LLM 调用前 `registry.build_snapshot(profile=..., ctx=...)`；三重裁剪：族级启停 → 版本存在/启用/未退役/未过期（MCP TTL）→ 权限。
- `snapshot_id = snap-<sha256(tenant + profile + 每工具 name/version/signature/risk)[:12]>`：换租户、换能力面、换版本都会改变指纹，日志可精确归因。同 id 严格等价于「模型看到完全相同的视图」。
- 工具停用后：新快照立即不含它；旧快照发起的调用返回 `TOOL_DISABLED` / `TOOL_RETIRED` / `TOOL_EXPIRED`（而非崩溃）。
- 参数契约变更（签名 hash 变化）触发 `SCHEMA_MISMATCH`，要求模型按新定义重调。
- 日志：`logs/agent.log`，JSON Lines，每行一个事件（`tool.register`/`tool.ttl_renew`/`snapshot.build`/`snapshot.tool_hidden`/`tool.call`/`tool.disable`/`tool.retire` 以及 MCP 的 `mcp.*` 事件），字段含 `trace_id`、`tenant_id`、`user_id`、`role`、`profile`、`snapshot_id`、`version`、`source_kind`、`server_id`、`error_code`、`error_internal`、`duration_ms`；**参数只记键名与长度，敏感键自动打码**，不记录 API Key。MCP 事件表见 [docs/mcp-integration.md](docs/mcp-integration.md#11-日志事件)。

## 8. MCP 接入（Host / Client / Server）

外部 MCP server 的工具同样注册进同一份 `ToolRegistry`、走同一条 Snapshot / Runtime 通道；只是注册时额外标注 `source`（来源）与 `ttl_s`（有效期），并由 Host 负责周期刷新与生命周期管理。专题文档见 [docs/mcp-integration.md](docs/mcp-integration.md)。

### 8.1 三个概念在代码里的落地

| 概念 | 职责 | 代码 |
|---|---|---|
| Host | 管理全部 server 连接：initialize → `tools/list` 发现、白名单过滤、名称映射、schema 规范化、注册进 Registry、TTL 刷新与关闭；overlay / 版本治理 / 刷新协调委托 `ToolCatalog` | `mcp_source/host.py`：`MCPHost`；`tool_runtime/catalog.py`：`ToolCatalog` |
| Client | 单条 server 连接的协议细节（`initialize` / `list_tools` / `call_tool` / `close`）；可替换为真实 SDK 适配器 | `mcp_source/protocol.py`：`MCPClientProtocol`；离线替身 `fake.py`：`FakeMCPClient` |
| Server | 外部 stdio 进程或 streamable_http 服务；工具名、描述、`inputSchema` 一律视为不可信输入 | 配置 `MCPServerConfig` |

### 8.2 流程总览

```text
mcp_config.json（每 server 一份配置）
  → MCPHost.start()
       → client.initialize() → client.list_tools()
       → 白名单过滤（include_tools 默认空 = 全部拒绝；exclude 优先）
       → map_tool_name：mcp_<server>_<tool>（非法字符清洗，超 64 字符加 8 位哈希）
       → normalize_input_schema：顶层必须 object；≤ 64KB / 深 32 / 属性 200；不强行 additionalProperties=false
       → 冲突检查（跨来源同名报错）→ 两阶段落地（先纯校验后改状态）
       → build_external_definition 标注 source.kind="mcp" / ttl_s / schema_mode=JSON_SCHEMA / 风险 / 权限 / 超时
       → registry.register（版本号由 schema 指纹派生：s<sha256[:8]>）
  → ToolCatalog(registry, base_profiles=DEFAULT_PROFILES) + MCPHost(..., catalog=catalog)：
       overlay 把 MCP 工具钉版写入 catalog，catalog.profiles() / catalog.profile("ops") 合并进能力面
  → AgentLoop(catalog=catalog) 每轮：await catalog.ensure_fresh() → 动态解析能力面 → registry.build_snapshot() → LLM → Runtime → MCPToolHandler → client.call_tool(remote_name)
```

关键约束：

- **不旁路**：`MCPToolHandler.handle` 只被 `ToolRuntime` 第 9 步调用，必须经过参数校验、权限、风险、超时、截断与日志；
- **不采信 server 自报**：`default_risk`、`permissions`（默认 `tool.mcp.<id>.call`）、`timeout_s`、`ttl_s` 全部来自宿主配置；
- **模型不可见元数据**：`source` / `ttl_s` / `schema_mode` 只进 `describe()` 与日志，`public_tools()` 仍只有 `name / description / parameters`；
- **默认拒绝**：`include_tools: []` 等于不暴露任何工具；未暴露给当前能力面的工具在快照中不可见，硬调返回 `TOOL_NOT_AVAILABLE`。

### 8.3 配置与示例

JSON 配置文件（`load_mcp_config(path)`；文件不存在/为 `None` 时返回空配置）：

```json
{
  "servers": [
    {
      "id": "demo",
      "enabled": true,
      "transport": "stdio",
      "command": "python",
      "args": ["-m", "your_mcp_server"],
      "ttl_s": 300,
      "timeout_s": 8,
      "default_risk": "MEDIUM",
      "include_tools": ["echo"],
      "expose_to_profiles": ["ops"],
      "on_schema_change": "freeze"
    }
  ]
}
```

完整字段表（`transport`、`fail_policy`、`env_allowlist`、`headers_env`、`auto_expose_new_tools` 等）与 22 组非法配置规则见 [docs/mcp-integration.md](docs/mcp-integration.md#3-配置mcp_configjson)；可直接参考示例文件 [mcp_config.example.json](mcp_config.example.json)。凭据不写入配置文件：stdio 用 `env_allowlist`，HTTP 用 `headers_env` 指向环境变量名。

### 8.4 TTL 与刷新

| 场景 | 行为 |
|---|---|
| 工具版本 TTL 到期 | `build_snapshot` 跳过（`skipped["expired"]`）；旧快照调用返回 `TOOL_EXPIRED`（可重试，`stage=ttl`） |
| `AgentLoop` 每轮快照前 | 若传入 `catalog`（推荐）或 `tool_refresher=host`，先 `await ensure_fresh()`：`ToolCatalog` 依次协调各来源，仅刷新 server 级 TTL 到期的连接，同一 server 单飞 |
| 刷新后契约未变 | `registry.renew_ttl()` 续期，不新增版本、不改快照内容 |
| 刷新后 schema 变化 | 注册新版本（新指纹版本号）+ 旧版本 `retire(reason="mcp_schema_changed")`；`on_schema_change=repin` 通过 `ToolCatalog.repin()` 切 overlay 钉版（注入 catalog 的 `AgentLoop` 下一轮自动解析到新钉版），`freeze`（默认）保持旧钉版并告警 |
| 运行期新增/消失工具 | 新工具仅 `auto_expose_new_tools=true` 才自动暴露；消失工具退役并经 `ToolCatalog.unpin()` 从 overlay 移除 |
| 刷新失败 | 写 `mcp.refresh_failed` / `mcp.refresh_apply_failed`，**不续期**（工具保持过期不可见，下轮重试），不打断 Agent 循环 |

### 8.5 执行与错误映射

- Runtime 第 6 步：`schema_mode=JSON_SCHEMA` 时改用 `validate_external_arguments()` 按外部 JSON Schema 校验（不强制 `additionalProperties=false`；错误结构同本地 `INVALID_ARGUMENTS`）。
- `MCPInvalidParamsError` → `INVALID_ARGUMENTS`（`retryable=True`，`reason=mcp_invalid_params`）；`MCPConnectionError` / 其它 `MCPClientError` → `HANDLER_ERROR`（`reason=mcp_unavailable` / `mcp_protocol_error`）；远端 `isError=true` → `BUSINESS_ERROR`（`reason=mcp_tool_error`，文本截断 500 字符）；异常原文只进 `internal_details` 与日志。
- 结果归一化为 `{"content": [...], "structured"?: ...}`：`text` 保留文本，`image` / `audio` 丢弃 base64 只留 `type / mimeType / size / omitted`；整体仍受 `MAX_RESULT_CHARS` 截断。

### 8.6 当前进度

- **已完成（M0 / M1）**：契约层（来源 / TTL / 外部 schema）、`mcp_source` 全部模块、`ToolCatalog`（能力面合并 / overlay / 版本治理 / 刷新协调）、`AgentLoop` 的 `tool_refresher` 钩子与 `catalog` 动态能力面解析、172 项测试全通过。
- **未完成（M2 / M3）**：真实 SDK 的 stdio / streamable_http 客户端适配器；`main.py` / CLI 接入 MCP 配置与 Host 生命周期（当前 `main.py` 已装配 `ToolCatalog`，但尚未加载 `mcp_config.json`、启动 Host 与复用事件循环）；`repin` 已可通过注入 `catalog` 在下一轮即时生效，M3 剩余租户策略 / `ctx.profile_name` 同步与灰度刷新。

## 9. 测试

```powershell
python -m pytest          # 172 passed（本地工具 79 + MCP/来源编排 93）
```

| 文件 | 覆盖点 |
|---|---|
| `test_contract_leak.py` | 模型侧结构无 handler / 无 callable；快照 id 确定性；能力面白名单（客服看不到运维工具）；换租户换指纹 |
| `test_validation.py` | 非法 JSON、非对象、缺参、类型错、未知字段、枚举越界；同名两版本 schema 独立 |
| `test_policy.py` | 可见性裁剪、撤权后执行期 `PERMISSION_DENIED`、通配权限、HIGH 风险审批、策略硬禁用 |
| `test_runtime.py` | 快照绑定、`TOOL_NOT_AVAILABLE` / `TOOL_VERSION_UNAVAILABLE` / `TOOL_DISABLED` / `TOOL_RETIRED`、超时、堆栈与异常原文不外泄、截断、`execute_many` 顺序、钉版选实现、漂移检测 |
| `test_tools.py` | 天气两版本（含 v2 预报）、SQL 只读守卫 9 例、参数绑定、limit 截断、只读连接、**租户库隔离**、运维工具拿到 tenant |
| `test_agent_loop.py` | 完整消息序列与 id 配对、错误回喂后续轮、停用工具、能力面隐藏运维工具、max_turns、adapter 往返 |
| `test_capability.py` | 租户/角色/能力面解析与失败、装配校验、族级与版本级状态持久化（模拟重启）、重复注册、钉版缺失不炸整轮 |
| `test_ttl.py` | 外部定义注册（不强制 `additionalProperties=false`）、非法 schema / 非正 TTL 被拒、来源无关校验（内核允许缺 `server_id`/`original_name` 的外部来源，完整性由适配层负责）、外部 schema 校验错误路径、TTL 到期隐藏 + 旧快照 `TOOL_EXPIRED` + `renew_ttl` 恢复、`public_tools` 不泄露 source/ttl 元数据 |
| `test_mcp_config.py` | 缺失/空配置、完整字段解析、22 组非法配置、`include_tools` 默认拒绝与通配 / exclude 优先、默认与自定义权限点 |
| `test_mcp_naming_schema.py` | 名称映射（清洗、超长哈希兜底）、schema 规范化（补默认、保留语义、非法形状与上限拒绝）、指纹与版本号稳定性 |
| `test_mcp_host.py` | Host 启动注册与元数据、默认拒绝/过滤、坏 schema 只拒单工具、各类名称冲突、`fail_fast` / `skip`、`enabled=false`、未暴露工具不可见、`catalog.merge_profiles` 合并与冲突、`ensure_mcp_source` 拒绝不完整 MCP 元数据、异步上下文与幂等 |
| `test_mcp_execution.py` | 经 Runtime 端到端执行、外部 schema 校验、权限与风险、三类客户端异常映射且不泄露原文、`isError`、结果归一化丢 base64、超时与结果截断 |
| `test_mcp_refresh.py` | TTL 到期隐藏 + 刷新续期、`freeze` / `repin`、工具移除退役与 overlay 清理、新工具暴露策略、刷新失败不续期可重试、应用冲突不半更新、并发单飞 |
| `test_mcp_agent.py` | AgentLoop 闭环端到端、每轮刷新恢复过期工具、无 refresher 与自定义 refresher、刷新失败不打断循环、注入 `catalog` 后动态解析能力面（`repin` 无需替换 `loop.profile`） |
| `test_catalog.py` | `ToolCatalog` overlay `pin`/`unpin`/`repin` 与深拷贝；能力面合并与未知 profile / 钉版冲突；刷新协调去重与失败隔离；`aclose` 仅关闭可关闭刷新器且隔离失败；版本复用 / 分配 / 退役；`ToolCatalog` 与 `MCPHost` 协议契约 |

## 10. 新增一个工具（不改 Runtime）

1. 在 `tools/` 下写 Handler：类属性 `name`、`ArgsModel`（必须 `ConfigDict(extra="forbid")`），实现 `async def handle(self, args, ctx)`。
2. 在 `tools/__init__.py` 用 `build_definition(handler=..., description=..., risk_level=..., required_permissions=..., timeout_s=..., version=...)` 注册。
3. 在 `DEFAULT_PROFILES` 里把它（连同版本）加进需要看到它的能力面；否则它对所有角色都不可见。
4. schema 由 pydantic 自动派生，Runtime 自动接管校验/权限/风险/超时/日志/截断。

外部工具（MCP）的接入方式不同：在 MCP 配置里把远端工具列入 `include_tools` 与 `expose_to_profiles`，由 `MCPHost` 完成发现、名称映射、schema 规范化与注册（无需写本地 Handler，也无需改 `DEFAULT_PROFILES`）；详见 [docs/mcp-integration.md](docs/mcp-integration.md)。

## 11. 已知限制

- `allow_high_risk` 是粗粒度的“全部放行”，生产环境应替换为逐次人工审批。
- 会话记忆仅保留在单次 `AgentLoop.run` 的 messages 中；REPL 每轮独立（不携带历史）。
- 并发工具调用按 `tool_calls` 顺序串行执行，保证 `role=tool` 消息顺序稳定。
- 能力面与租户策略目前是代码内常量（`tools/__init__.py`），生产环境应改为配置中心下发；`resolve_*` 与 `validate_assembly` 的接口无需变化。
- MCP 接入层目前只提供 `MCPClientProtocol` 与 `FakeMCPClient`；真实 MCP SDK 的 stdio / streamable_http 客户端适配器，以及 `main.py` / CLI 接入（加载 `mcp_config.json`、启动 Host、把 Host 登记进已装配的 `ToolCatalog`、注入 `catalog`/`tool_refresher`、单一事件循环生命周期）尚未实现（M2），当前 `python main.py` 不会连接任何 MCP server。
- MCP 配置中的 `env_allowlist`、`headers_env`、`connect_timeout_s` 目前只完成解析校验，由 M2 的传输适配器使用。
- `on_schema_change="repin"` 更新 `ToolCatalog` 的 overlay；`AgentLoop` 注入同一 `catalog` 时每轮通过 `catalog.profile(name)` 动态解析能力面，下一轮即看到新钉版；若仅独立使用 `MCPHost` 而未向 `AgentLoop` 注入 `catalog`，仍需由调用方重新调用 `catalog.profiles()` 并替换 `loop.profile`（M3 剩余：租户策略与 `ctx.profile_name` 同步、灰度刷新）。
