# Agent Tool Runtime（DeepSeek）

一个最小但完整的 **Agent Tool Runtime**：把「LLM 想调用工具」这件事，变成一条受控、可审计、失败可解释的执行流水线。同时演示两个真实工程问题：**同名工具多版本共存** 与 **多租户 / 多角色能力面隔离**。

```
身份(tenant, role) ──▶ 能力面 profile ──▶ Snapshot ──▶ LLM ──tool_call──▶ Runtime ──▶ Handler
                                              ▲                                  │
                                              └──── role=tool(结构化结果) ◀────────┘
```

## 1. 分层结构（依赖单向向下）

| 层 | 目录/文件 | 职责 | 关键约束 |
|---|---|---|---|
| L1 契约 | `tool_runtime/models.py`、`errors.py` | `ToolSchema`/`ToolDefinition`/`ToolEntry`/`ToolSnapshot`/`ToolCall`/`ToolResultMessage`/`ToolError` | 零 IO；`ToolSchema` 是模型唯一可见视图 |
| L2 策略 | `validation.py`、`capability.py`、`tool_state.py`、`registry.py`、`policy.py`、`logging_utils.py`、`context.py` | pydantic 校验与 schema 派生、能力面与租户策略、启停状态持久化、注册与快照、权限与风险、结构化日志 | 模型无法影响任何判定 |
| L3 执行 | `tool_runtime/runtime.py` | **唯一**调用 `Handler.handle()` 的地方 | 流水线顺序硬编码，失败一律结构化 |
| L4 适配 | `llm/adapter.py`、`deepseek.py`、`fake.py` | 消息 ↔ 契约转换、DeepSeek 客户端、离线 Fake 客户端 | 不接触 Handler |
| L5 编排 | `agent/loop.py` | 多轮 LLM ↔ Tool 闭环、max_turns | 每轮用「能力面 + ctx」重建 Snapshot |
| L0 工具 | `tools/weather.py`、`database.py`、`ops.py`、`seed.py` | 4 个工具版本 + sqlite 种子 | 只实现“怎么查”，不决定“能不能调” |
| 数据 | `mock/weather_mock.py` | 离线天气 mock 数据集 | 无网络、可复现 |
| 入口 | `main.py`、`app/config.py` | CLI（单次问答 + REPL）、配置 | 唯一 `asyncio.run` 点 |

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
| 5 | 快照一致性（防 TOCTOU / 漂移） | `SCHEMA_MISMATCH` |
| 6 | arguments JSON 解析 + pydantic 校验（`extra="forbid"`） | `INVALID_ARGUMENTS`（`details.errors[].path`） |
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

> 不想读代码？`docs/` 下有两篇图文文档：
> - [docs/execution-flow.md](docs/execution-flow.md)：一条完整命令（含 `--permissions` 演示）的三张流程图 + 逐步对照表 + 命令速查
> - [docs/tool-lifecycle.md](docs/tool-lifecycle.md)：工具的注册、发现、执行三个阶段拆解，含快照指纹、漂移检测与错误码细节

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

- 每轮 LLM 调用前 `registry.build_snapshot(profile=..., ctx=...)`；三重裁剪：族级启停 → 版本存在/启用/未退役 → 权限。
- `snapshot_id = snap-<sha256(tenant + profile + 每工具 name/version/signature/risk)[:12]>`：换租户、换能力面、换版本都会改变指纹，日志可精确归因。同 id 严格等价于「模型看到完全相同的视图」。
- 工具停用后：新快照立即不含它；旧快照发起的调用返回 `TOOL_DISABLED` / `TOOL_RETIRED`（而非崩溃）。
- 参数契约变更（签名 hash 变化）触发 `SCHEMA_MISMATCH`，要求模型按新定义重调。
- 日志：`logs/agent.log`，JSON Lines，每行一个事件（`tool.register`/`snapshot.build`/`snapshot.tool_hidden`/`tool.call`/`tool.disable`/`tool.retire`），字段含 `trace_id`、`tenant_id`、`user_id`、`role`、`profile`、`snapshot_id`、`version`、`error_code`、`error_internal`、`duration_ms`；**参数只记键名与长度，敏感键自动打码**，不记录 API Key。

## 8. 测试

```powershell
python -m pytest          # 79 passed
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

## 9. 新增一个工具（不改 Runtime）

1. 在 `tools/` 下写 Handler：类属性 `name`、`ArgsModel`（必须 `ConfigDict(extra="forbid")`），实现 `async def handle(self, args, ctx)`。
2. 在 `tools/__init__.py` 用 `build_definition(handler=..., description=..., risk_level=..., required_permissions=..., timeout_s=..., version=...)` 注册。
3. 在 `DEFAULT_PROFILES` 里把它（连同版本）加进需要看到它的能力面；否则它对所有角色都不可见。
4. schema 由 pydantic 自动派生，Runtime 自动接管校验/权限/风险/超时/日志/截断。

## 10. 已知限制

- `allow_high_risk` 是粗粒度的“全部放行”，生产环境应替换为逐次人工审批。
- 会话记忆仅保留在单次 `AgentLoop.run` 的 messages 中；REPL 每轮独立（不携带历史）。
- 并发工具调用按 `tool_calls` 顺序串行执行，保证 `role=tool` 消息顺序稳定。
- 能力面与租户策略目前是代码内常量（`tools/__init__.py`），生产环境应改为配置中心下发；`resolve_*` 与 `validate_assembly` 的接口无需变化。
