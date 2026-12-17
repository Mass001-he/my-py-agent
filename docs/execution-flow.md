# 一次请求的完整执行流程（能力面 · 多版本 · 多租户）

面向"想看懂程序在干什么、但不想逐行读代码"的读者。

- 主线用例：`python main.py --offline "北京天气怎么样？顺便看下 users 表有多少行"`（离线 Fake LLM，不需要 API Key）
- 默认身份：`tenant_id=demo-tenant`、`role=ops` → `profile=ops`（来自 `.env` 的 `TENANT_ID` / `TENANT_ROLE`）
- 流程图使用 Mermaid 语法，GitHub 与 VS Code Markdown 预览可直接渲染
- 文中所有终端输出、错误码、字段名均与当前代码一致
- 相关文档：[tool-lifecycle.md](tool-lifecycle.md)（把注册、发现、执行三个阶段单独拆开讲）；[mcp-integration.md](mcp-integration.md)（MCP 接入：Host / Client / Server、配置、TTL 与能力面合并）

---

## 目录

1. [结论先行](#1-结论先行)
2. [名词速查](#2-名词速查)
3. [图 1：启动与装配](#3-图-1启动与装配)
4. [图 2：一次对话往返](#4-图-2一次对话往返)
5. [图 3：单次工具调用的 13 步](#5-图-3单次工具调用的-13-步)
6. [逐步对照表](#6-逐步对照表)
7. [五个容易误解的点](#7-五个容易误解的点)
8. [命令与预期结果速查](#8-命令与预期结果速查)
9. [想改行为时看哪个文件](#9-想改行为时看哪个文件)
10. [运行提示](#10-运行提示)
11. [附录：离线脚本内容](#11-附录离线脚本内容)

---

## 1. 结论先行

同一条命令背后有四个判定点，模型一个都参与不了：

| 事实 | 原因 |
|---|---|
| 模型能看到哪些工具，先由**能力面**决定 | `role → profile` 是一张白名单（工具名 → 钉住版本），不在表里即不可见 |
| 看到的工具还会被**再裁一次** | 快照按 **能力面 ∧ 启停 ∧ 未超过 TTL（MCP）∧ 权限** 三重裁剪，没有权限或已过期的工具根本不会出现 |
| 用哪个版本在**轮首**就定死 | 快照条目带 `version`；执行期只按这个版本取实现，绝不重新挑"最新版" |
| 数据落在哪个库，由**租户**决定 | Handler 只从 `ctx.tenant_id` 解析 `data/tenants/<tenant_id>/demo.db`，不持有任何全局路径 |
| 拒绝不会崩，也不泄露内部信息 | 失败收敛成 `ToolResultMessage` 回喂模型；缺失权限全集、版本表、租户等只进 `internal_details` 与日志 |
| 外部 MCP 工具不是另一套通道 | Host 发现后注册进同一 Registry，标注 `source` 与 `ttl_s`，同样经 Snapshot → Runtime 执行；TTL 到期未刷新时返回 `TOOL_EXPIRED` |
| 一句话 | **注册 ≠ 可见；可见 ≠ 可用；可用 ≠ 想用哪个版本就用哪个版本。** |

---

## 2. 名词速查

| 名词 | 一句话解释 | 代码位置 |
|---|---|---|
| Handler | 工具真正的实现（怎么查），不决定能不能调 | `tools/weather.py`、`database.py`、`ops.py` |
| ArgsModel | 参数模型，同时是"校验器"和"给模型看的说明书"；每个版本各有一套 | 各 Handler 内部 |
| ToolDefinition | 不可变的工具定义：schema + handler + 风险 + 权限 + 超时 + 版本 | `tool_runtime/models.py` |
| CapabilityProfile | 能力面：`工具名 → 钉住版本` 的**白名单** | `tool_runtime/capability.py` |
| TenantPolicy | 租户策略：`角色 → 能力面` | 同上 |
| ToolStateStore | 启停 / 退役状态的 JSON 持久化（重启不丢运维操作） | `tool_runtime/tool_state.py` |
| ToolRegistry | 多版本工具目录，注册键是 `(name, version)` | `tool_runtime/registry.py` |
| ToolEntry / ToolSnapshot | 模型可见视图（快照）及其条目 | `tool_runtime/models.py` |
| snapshot_id | 快照指纹 `snap-xxxxxxxxxxxx`，材料含 tenant / profile / 版本 / 签名 | `ToolRegistry._snapshot_id` |
| ToolContext | 调用上下文：`user_id` / `tenant_id` / `role` / `profile_name` / 权限 / 审批 / 预算 | `tool_runtime/context.py` |
| ToolPolicy | 权限检查 + 风险审批的判定者 | `tool_runtime/policy.py` |
| ToolRuntime | 唯一执行入口，固定 12 步 + 4.5 TTL 兜底，永不向上抛业务异常 | `tool_runtime/runtime.py` |
| ToolResultMessage | 统一结果：成功给 `data`，失败给结构化 `error`，始终带 `tool_call_id` | `tool_runtime/models.py` |
| AgentLoop | 编排器：每轮用「能力面 + ctx」重建快照 → 问模型 → 执行工具 → 回喂 | `agent/loop.py` |
| MCPHost | MCP 宿主：连接 server、`tools/list` 发现、过滤映射、注册进 Registry、TTL 刷新（overlay / 版本治理 / 刷新协调委托 `ToolCatalog`） | `mcp_source/host.py` |
| ToolCatalog | 能力面与来源 overlay 的单一所有者：合并能力面、版本治理、刷新协调与关闭 | `tool_runtime/catalog.py` |
| ToolRefresher | `AgentLoop` 的可选快照前刷新钩子协议（`ensure_fresh()`），由 `ToolCatalog` 或 `MCPHost` 实现 | `tool_runtime/sources.py` |
| LLMClient | 模型客户端协议，真实实现是 DeepSeek，离线实现是 Fake | `llm/base.py`、`deepseek.py`、`fake.py` |

---

## 3. 图 1：启动与装配

`main.py` 在真正对话之前，按固定顺序把全部零件装好。

```mermaid
flowchart TD
    A["① 终端输入<br/>python main.py --offline 问题"] --> B["② 解析命令行<br/>question / --tenant / --role / --profile<br/>--permissions / --disable-tool / --user"]
    B --> C["③ load_settings 读 .env<br/>TENANT_ID、TENANT_ROLE、TOOL_PROFILE<br/>TENANT_DATA_ROOT、TOOL_STATE_FILE"]
    C --> D["④ 确定身份<br/>tenant_id = --tenant 或 TENANT_ID<br/>role = --role 或 TENANT_ROLE"]
    D --> E["⑤ setup_logging + ToolStateStore<br/>读回上次的启停 / 退役状态"]
    E --> F["⑥ build_default_registry<br/>注册 4 个版本：weather@1.0.0、weather@1.1.0<br/>db_query@1.0.0、ops_service_status@1.0.0"]
    F --> G["⑦ validate_assembly + resolve_tenant + _resolve_profile<br/>能力面引用的版本必须存在；角色必须映射到能力面"]
    G --> H["⑧ ensure_database tenant_db_path<br/>建该租户自己的库并灌种子数据（幂等）"]
    H --> I["⑨ 应用停用<br/>TOOL_DISABLE + --disable-tool，不带 @ 即族级"]
    I --> J["⑩ 权限与高风险开关<br/>--permissions 是整体替换，不是追加"]
    J --> K["⑪ ToolPolicy + ToolRuntime<br/>+ LLM 客户端（真机缺 Key 在此抛 RuntimeError）<br/>+ AgentLoop(profile) + ToolContext"]
    K --> L{"⑫ 装配期出现可预期错误？"}
    L -- "是" --> L1["[配置错误] 打印原因<br/>退出码 2，不进入对话"]
    L -- "否" --> M["⑬ 打印横幅<br/>租户 / 角色 / 能力面 / 可见工具 / 权限"]
    M --> N{"⑭ 是否给了问题参数"}
    N -- "给了" --> O["⑮ 单次问答 _ask"]
    N -- "没给或加了 --repl" --> O2["进入 REPL 交互循环"]
    O --> P["⑯ AgentLoop.run<br/>最多 max_turns 轮（默认 6）"]
```

装配阶段的关键顺序（`main.py::build_state`）：

```text
读配置 → 命令行覆盖 → 身份(tenant, role) → 日志 → 状态存储
  → 注册全部版本 → 装配校验 + 能力面解析 → 该租户的数据库
  → 应用停用 → 权限/高风险开关 → 策略 → 运行时 → LLM 客户端
  → 编排器(profile) → 上下文(user / tenant / role / profile)
```

> 以上是当前 `main.py` 的装配顺序（已装配 `ToolCatalog` 管理基础能力面与来源 overlay，但**尚未接入 MCP 配置与 Host**）。M2 会在「注册全部版本」与「装配校验」之间插入：`load_mcp_config` → `MCPHost.start()`（发现并注册 MCP 工具）→ `MCPHost(..., catalog=catalog)` 写入 overlay → `catalog.add_refresher(host)` → `catalog.profiles()` 合并能力面 → `AgentLoop(..., catalog=catalog)`，并让 REPL 与单次问答共享同一事件循环以保持连接存活。详见 [mcp-integration.md](mcp-integration.md)。

三个"必须在启动期失败"的检查：

- 能力面钉了一个**没注册的版本** → `validate_assembly()` 抛 `ValueError`（否则线上表现是"某角色莫名少个工具"）；
- 租户没给该角色配能力面 → `resolve_profile_for_role()` 抛 `ValueError`；
- 该租户的库建不出来 → `build_state` 包成 `RuntimeError`。

---

## 4. 图 2：一次对话往返

谁在和谁说话、为什么每轮都要重建快照、每条消息为什么必须保留 `tool_call_id`。

```mermaid
sequenceDiagram
    participant U as 你
    participant CLI as main.py
    participant AG as AgentLoop 编排器
    participant RG as Registry + Snapshot
    participant LM as LLM（Fake / DeepSeek）
    participant RT as ToolRuntime
    participant PL as ToolPolicy

    U->>CLI: python main.py --offline "北京天气…users 表"
    CLI->>CLI: 身份 = demo-tenant / ops → profile = ops
    CLI->>RG: 注册 4 个版本，并回放持久化的启停状态
    CLI->>AG: run(问题, ctx{tenant, role, profile, permissions})
    Note over AG,RG: 若构造时传了 catalog 或 tool_refresher（如 ToolCatalog / MCPHost）<br/>每轮先 await ensure_fresh()，注入 catalog 时动态解析能力面再 build_snapshot
    AG->>RG: build_snapshot(profile=ops, ctx)
    RG-->>AG: snap-xxxx：db_query@1.0.0、ops_service_status@1.0.0、weather_get_weather@1.1.0
    AG->>LM: system + user + 3 个工具的说明书
    LM-->>AG: tool_calls: weather_get_weather
    AG->>AG: assistant(tool_calls) 原样写回历史
    AG->>RT: execute_many(calls, turn_ctx, snapshot)
    RT-->>AG: ok=true（带 tool_call_id）
    AG->>LM: 回喂 role=tool 结果
    LM-->>AG: tool_calls: db_query
    AG->>RT: execute(db_query, turn_ctx, 新快照)
    RT->>RT: 0–5 步：绑定 → 钉版 → 启停 → 退役 → 快照一致
    RT->>PL: 权限 + 风险
    PL-->>RT: 放行
    RT->>RT: 执行 Handler，按 ctx.tenant_id 打开该租户的库
    RT-->>AG: ok=true
    AG->>LM: 回喂结果
    LM-->>AG: 纯文本总结
    AG-->>CLI: 运行结果 final_answer
    CLI-->>U: 最终回答、轮次、工具调用数、耗时、失败错误码
```

消息序列（`--show-messages` 可以直接看到）：

```text
system   → 规则提示（必须调工具拿事实、工具失败要读 error.code 与 details）
user     → 北京天气怎么样？顺便看下 users 表有多少行
assistant→ tool_calls: weather_get_weather（必须原样写回，否则下一轮 400）
tool     → {"ok": true, "tool": "weather_get_weather", "content": {...}}
assistant→ tool_calls: db_query
tool     → {"ok": true, "tool": "db_query", "content": {...}}
assistant→ 北京当前 6°C……users 表 5 行……
```

---

## 5. 图 3：单次工具调用的 13 步

这是全项目唯一调用 `Handler.handle()` 的地方，顺序硬编码，任何一步失败都"就地返回"，绝不继续往下走。原有 12 步之上增加了 **4.5 步 TTL 兜底**（MCP 外部定义有效期到期时返回 `TOOL_EXPIRED`）。

```mermaid
flowchart TD
    S0{"0 tool_call_id 非空？"} -- "否" --> E0["INTERNAL_ERROR"]
    S0 -- "是" --> S1{"1 快照里有这个工具？<br/>能力面 / 启停 / 权限已裁过"}
    S1 -- "否" --> E1["TOOL_NOT_AVAILABLE"]
    S1 -- "是" --> S2{"2 快照钉住的版本已注册？"}
    S2 -- "否" --> E2["TOOL_VERSION_UNAVAILABLE"]
    S2 -- "是" --> S3{"3 族级 + 版本级都启用？"}
    S3 -- "否" --> E3["TOOL_DISABLED"]
    S3 -- "是" --> S4{"4 发布状态不是 RETIRED？"}
    S4 -- "否" --> E4["TOOL_RETIRED"]
    S4 -- "是" --> S4B{"4.5 TTL 未过期？<br/>MCP 外部定义有效期"}
    S4B -- "否" --> E4B["TOOL_EXPIRED，retryable=true"]
    S4B -- "是" --> S5{"5 快照一致？<br/>snapshot_id / 版本 / 签名"}
    S5 -- "否" --> E5["SCHEMA_MISMATCH"]
    S5 -- "是" --> S6{"6 arguments_json 能通过<br/>该版本的参数契约？<br/>（本地 pydantic / MCP 外部 JSON Schema）"}
    S6 -- "否" --> E6["INVALID_ARGUMENTS"]
    S6 -- "是" --> S7{"7 权限够？<br/>执行期兜底"}
    S7 -- "否" --> E7["PERMISSION_DENIED"]
    S7 -- "是" --> S8{"8 高风险已审批？"}
    S8 -- "否" --> E8["RISK_NOT_APPROVED"]
    S8 -- "是" --> S9["9 带超时执行 Handler<br/>预算 = min 工具超时, 本轮剩余"]
    S9 -- "超时" --> E9["TIMEOUT，retryable=true"]
    S9 -- "业务失败" --> E10["BUSINESS_ERROR"]
    S9 -- "未捕获异常" --> E11["HANDLER_ERROR，堆栈只进日志"]
    S9 -- "成功" --> S10["10 结果归一化，超长截断"]
    S10 --> S11["11 返回 ToolResultMessage<br/>保留 tool_call_id"]
    E0 --> F["统一收尾 _finish<br/>算 duration_ms、写 tool.call 日志"]
    E1 --> F
    E2 --> F
    E3 --> F
    E4 --> F
    E4B --> F
    E5 --> F
    E6 --> F
    E7 --> F
    E8 --> F
    E9 --> F
    E10 --> F
    E11 --> F
    S11 --> F
```

每一步的判定、失败码与日志 `stage`：

| 步 | 检查内容 | 失败错误码 | 日志 `stage` | 回喂模型的 `details` |
|---|---|---|---|---|
| 0 | `tool_call_id` 非空 | `INTERNAL_ERROR` | `init` | `tool` |
| 1 | 工具是否在本轮快照里（能力面 ∧ 启停 ∧ 权限） | `TOOL_NOT_AVAILABLE` | `snapshot_binding` | `tool`、`available_tools` |
| 2 | 快照钉住的版本是否仍注册 | `TOOL_VERSION_UNAVAILABLE` | `version_binding` | `tool` |
| 3 | 族级与版本级都启用 | `TOOL_DISABLED` | `enabled` | `tool`、`disabled_reason` |
| 4 | 发布状态不是 `RETIRED` | `TOOL_RETIRED` | `release_status` | `tool`、`version` |
| 4.5 | 定义未超过 TTL（MCP 外部工具） | `TOOL_EXPIRED`（`retryable=True`） | `ttl` | `tool` |
| 5 | `snapshot_id` / 版本 / `signature_hash` 三项一致 | `SCHEMA_MISMATCH` | `snapshot_check` | `tool` |
| 6 | JSON 可解析、是对象、通过该版本参数契约（本地 `ArgsModel` 或 MCP 外部 JSON Schema） | `INVALID_ARGUMENTS` | `validation` | `reason`、`errors[].path` |
| 7 | `required_permissions ⊆ ctx.permissions`（含 `*` 与 `tool.*`） | `PERMISSION_DENIED` | `permission` | 只有 `tool` |
| 8 | HIGH / CRITICAL 需审批 | `RISK_NOT_APPROVED` | `risk` | `tool`、`risk_level`、`approval_hint` |
| 9 | 执行 Handler（超时 / 业务失败 / 崩溃） | `TIMEOUT` / `BUSINESS_ERROR` / `HANDLER_ERROR` | `handler` | 视情况，含 `retryable` |
| 10 | 结果可序列化；超 `max_result_chars` 则截断 | 不可序列化降级为 `HANDLER_ERROR` | `serialize` | — |
| 11 | 组装 `ToolResultMessage` 并落日志 | — | 沿用上一步 | — |

第 1 步为什么要"三合一"：能力面外、被停用、没权限，对模型一律回同一句 `工具 X 当前不可用`。这样模型无法通过错误差异探测"其实存在一个叫 ops_service_status 的工具"，也就无法围绕它编造请求。

`details` 与 `internal_details` 的分工（`ToolError.to_details_dict()` / `to_audit_dict()`）：

| 错误码 | `details`（回喂模型） | `internal_details`（只进日志） |
|---|---|---|
| `TOOL_NOT_AVAILABLE` | `tool`、`available_tools` | `reason=not_in_snapshot`、`tenant_id`、`role`、`profile` |
| `TOOL_VERSION_UNAVAILABLE` | `tool` | `reason=version_not_registered`、`version`、`snapshot_id` |
| `TOOL_DISABLED` | `tool`、`disabled_reason` | — |
| `TOOL_RETIRED` | `tool`、`version` | — |
| `SCHEMA_MISMATCH` | `tool` | `expected_snapshot` / `current_snapshot` 或版本对与 `snapshot_id` |
| `PERMISSION_DENIED` | `tool` | `missing_permissions`、`granted_permissions`、`user_id`、`tenant_id`、`role` |
| `RISK_NOT_APPROVED` | `tool`、`risk_level`、`approval_hint` | `user_id`、`tenant_id`、`role`、`approvals` |

---

## 6. 逐步对照表

| 步骤 | 谁在做 | 具体动作 | 你看到的输出 |
|---|---|---|---|
| 1 | `main()` | 把控制台编码切成 UTF-8 | 无 |
| 2 | `build_parser()` | 解析 `question`、`--tenant/--role/--profile`、`--permissions`、`--disable-tool` | 无 |
| 3 | `build_state()` | `load_settings()` 读 `.env`；命令行只覆盖显式给出的项 | 无 |
| 4 | `build_state()` | 身份：`tenant_id`、`role` 只来自宿主（命令行 > `.env`） | 无 |
| 5 | `setup_logging()` + `ToolStateStore()` | 建 JSON Lines 日志；读回上次的启停 / 退役状态 | 无 |
| 6 | `build_default_registry()` | 注册 4 个版本（同名天气两个版本共存） | `tool.register` 写入日志 |
| 7 | `validate_assembly()` + `resolve_tenant()` + `_resolve_profile()` | `demo-tenant` + `ops` → `profile=ops` | 配置错 → `[配置错误]`、退出码 2 |
| 8 | `ensure_database()` | 建 `data/tenants/demo-tenant/demo.db` 并灌种子（users 5 行、orders 8 行），幂等 | 无 |
| 9 | `_apply_disable()` | 应用 `TOOL_DISABLE` 与 `--disable-tool`（不带 `@` 即族级） | 引用不存在时 `[warn]` |
| 10 | `build_state()` | 权限集合（`--permissions` 整体替换）、高风险开关、策略、运行时（结果上限 4000 字符） | 无 |
| 11 | `create_llm_client()` | `--offline` 返回 `FakeLLMClient`；真机缺 Key 抛 `RuntimeError` | 缺 Key → `[配置错误]`、退出码 2 |
| 12 | `AgentLoop(profile=...)` + `ToolContext(...)` | 编排器拿到能力面；上下文拿到 `user_id/tenant_id/role/profile_name/permissions` | 无 |
| 13 | `_banner()` | 打印身份、可见工具白名单、权限、日志与状态文件 | `租户=demo-tenant \| 角色=ops \| 能力面=ops \| 用户=cli-user` |
| 14 | `AgentLoop.run()` 第 1 轮 | `build_snapshot(profile=ops, ctx)` → 3 个工具 | `[轮次 1] 可用工具=['db_query', 'ops_service_status', 'weather_get_weather']` |
| 15 | Fake LLM | 第 1 轮要查北京天气 | `[轮次 1] LLM 请求调用 1 个工具：` + `-> weather_get_weather (id=call_offline_weather) args=...` |
| 16 | `ToolRuntime.execute()` | 0–5 步通过（含 4.5 TTL 检查）；钉住的是 `weather@1.1.0`（ops 能力面） | 无 |
| 17 | `ToolPolicy` + Handler | `tool.weather.read` 齐备、LOW 免审批 → 执行 | `[OK] weather_get_weather (…ms, risk=LOW, id=call_offline_weather)` |
| 18 | `AgentLoop.run()` | 追加 `role=tool` 结果，进入第 2 轮（重建快照） | 无 |
| 19 | Fake LLM | 第 2 轮要查 `users` 行数 | `-> db_query (id=call_offline_db) args=...` |
| 20 | `ToolRuntime.execute()` | 同一条流水线；Handler 用 `ctx.tenant_id` 打开该租户的库 | `[OK] db_query (…)` |
| 21 | Fake LLM | 第 3 轮不再调工具 → `final_answer` | `[最终回答] …` |
| 22 | `_ask()` | 打印统计并汇总失败错误码 | `[统计] 轮次=3 工具调用=2 耗时=…ms` |

日志侧（`logs/agent.log`，JSON Lines，一行一个事件；以下为节选）：

```json
{"ts":"...","level":"INFO","event":"tool.register","name":"weather_get_weather","version":"1.1.0","risk":"LOW","permissions":["tool.weather.read"],"timeout_s":3.0,"release_status":"active"}
```

```json
{"ts":"...","level":"INFO","event":"snapshot.build","snapshot_id":"snap-xxxx","tenant_id":"demo-tenant","role":"ops","profile":"ops","tools":["db_query","ops_service_status","weather_get_weather"],"skipped":{},"empty":false}
```

```json
{"ts":"...","level":"INFO","event":"tool.call","trace_id":"trace-...","session_id":"cli-session","tenant_id":"demo-tenant","user_id":"cli-user","role":"ops","profile":"ops","snapshot_id":"snap-xxxx","tool":"db_query","version":"1.0.0","tool_call_id":"call_offline_db","risk":"MEDIUM","stage":"serialize","ok":true,"error_code":null,"error_internal":null,"duration_ms":1.23,"truncated":false,"arguments":{"keys":["limit","sql"],"lengths":{"limit":1,"sql":39}}}
```

> 参数只记键名与长度，敏感键（password/token/api_key 等）连长度都不记，直接打码 `***`。

---

## 7. 五个容易误解的点

1. **权限不足时，工具不是"看得到、调不动"，而是根本看不到**
   快照构建期就按 `ctx.permissions` 做了裁剪（第 3 重），模型连工具声明都收不到，既不浪费 token，也不会反复试探一个必然失败的调用。执行期第 7 步仍保留权限检查——那是防"快照生成之后被撤权"的 TOCTOU 兜底。

2. **拒绝是结构化错误，不是崩溃；但错误详情要分两档**
   `PERMISSION_DENIED` 回喂给模型的只有 `{"tool": "db_query"}`，缺失权限全集、已授予权限、`user_id/tenant_id/role` 全部进 `internal_details`，只写日志。原因是模型无法自我授权，把这些告诉它只会扩大信息面（还容易诱导它去猜别的工具）。

3. **停用（enabled）和退役（release_status）是两件事**
   停用是"现在先别用"，随时可 `enable`；退役是"不再对外提供这个版本"，`RETIRED` 的版本不进入新快照，且不可逆。两者都不删除定义——旧快照里的在途调用仍会拿到 `TOOL_DISABLED` / `TOOL_RETIRED`，而不是"工具不存在"这种无法归因的结果。

4. **`--permissions` 是替换，不是追加**
   它直接顶掉 `.env` 的 `TOOL_PERMISSIONS`。想保留多个权限就显式写全，或干脆不传这个参数。

5. **MCP 工具没有特殊通道，但多了一步“过期即不可见”**
   `MCPHost` 只负责把远端工具注册进同一份 Registry（标注 `source` 和 `ttl_s`），调用仍由 `ToolRuntime.execute()` 驱动 `MCPToolHandler` → `client.call_tool`。TTL 到期后：新快照跳过该版本（`skipped["expired"]`），旧快照发起的调用得到 `TOOL_EXPIRED`（可重试）；`AgentLoop` 每轮快照前会先 `await ensure_fresh()`（若传入 `catalog` 或 `tool_refresher`，由 `ToolCatalog` 协调各来源刷新）尝试续期或更新，刷新失败则不续期、下轮再试。当前 `main.py` 尚未加载 MCP 配置，详见 [mcp-integration.md](mcp-integration.md)。

---

## 8. 命令与预期结果速查

| 命令 | 预期结果 |
|---|---|
| `python main.py --offline "北京天气和用户数"` | 默认身份 `demo-tenant / ops`：天气跑 `1.1.0`，`db_query` 读 `data/tenants/demo-tenant/demo.db` |
| `python main.py --offline --role customer_service "看下 payment-api 服务状态"` | 能力面 `customer_service` 里没有 `ops_service_status`，模型连这个工具都看不到 |
| `python main.py --offline --tenant acme "查下 users 表有多少行"` | 换成 `data/tenants/acme/demo.db`，数据与 `demo-tenant` 物理隔离 |
| `python main.py --offline --profile ops "北京天气"` | 显式指定能力面，优先于 `tenant + role` 解析 |
| `python main.py --offline --permissions tool.weather.read "查用户数"` | 快照期裁掉 `db_query`；模型即使硬调也只会得到 `TOOL_NOT_AVAILABLE` |
| `python main.py --offline --disable-tool db_query "查用户数"` | 族级停用：所有版本一起下线，快照里没有 `db_query` |
| `python main.py --offline --disable-tool weather_get_weather@1.0.0 ...` | 版本级停用：只摘掉 `1.0.0`，钉 `1.1.0` 的角色不受影响 |
| `python main.py --offline --trace "北京天气"` | 额外打印 `snapshot_id`，便于对照日志 |
| `python main.py --offline --show-messages "北京天气"` | 结束后打印完整消息序列，可核对 `tool_call_id` 配对 |
| `python main.py --tenant ghost "查用户数"` | `[配置错误] 租户未配置：'ghost'；已配置：acme, demo-tenant`，退出码 2 |
| `python main.py --allow-high-risk ...` | 放行 HIGH/CRITICAL 工具（示例工具最高只到 MEDIUM，需自行注册验证） |
| `python main.py`（不带问题） | 进入 REPL；看起来"卡住"其实是在等你输入 |

REPL 里更直观：

```text
/tools                 # 全部版本 + 启停 + 发布状态，* 标出当前能力面钉住的版本
/visible               # 当前快照 snapshot_id / tenant / profile 与可见工具
/disable db_query      # 族级停用；/disable weather_get_weather@1.0.0 只停一个版本
/retire weather_get_weather@1.0.0
/profile customer_service
```

> 注意区分两个“可见”：启动横幅里的 `可见工具` 只展示**能力面白名单**（宿主配置），
> 真正发给模型的清单还要再经启停与权限裁剪。想知道这一轮下发的是什么，看 `/visible`
> 或 `--trace` 打印的 `snapshot_id` 与工具列表。
>
> MCP 工具接入后，本节的 CLI 命令本身不变（`/tools` / `/visible` 会展示 MCP 工具及其来源、TTL 与过期状态）；配置、发现注册与刷新流程见 [mcp-integration.md](mcp-integration.md)。

---

## 9. 想改行为时看哪个文件

| 想改什么 | 改哪里 |
|---|---|
| 问题的系统提示词、轮次上限 | `agent/loop.py` 的 `DEFAULT_SYSTEM_PROMPT`；`MAX_TURNS` 环境变量 |
| 有哪些工具版本、风险 / 权限 / 超时 | `tools/__init__.py` 的 `build_default_registry` |
| 谁能看到哪些工具、钉哪个版本 | `tools/__init__.py` 的 `DEFAULT_PROFILES` |
| 哪个角色对应哪个能力面 | `tools/__init__.py` 的 `DEFAULT_TENANTS` |
| 工具的具体实现 | `tools/weather.py`、`database.py`、`ops.py` |
| 参数约束（长度、枚举、必填） | 各 Handler 的 `ArgsModel`（pydantic 模型即 schema） |
| SQL 守卫与租户库路径 | `tools/database.py` 的 `validate_readonly_sql`、`tenant_db_path` |
| 12 步流水线的顺序与错误映射 | `tool_runtime/runtime.py` 的 `execute()` |
| 权限 / 审批判定逻辑 | `tool_runtime/policy.py` |
| 快照内容与 `snapshot_id` 计算 | `tool_runtime/registry.py` 的 `build_snapshot`、`_snapshot_id` |
| 启停 / 退役状态的持久化格式 | `tool_runtime/tool_state.py` |
| 结果截断阈值 | `Settings.max_result_chars`（`MAX_RESULT_CHARS`）或 `ToolRuntime(max_result_chars=...)` |
| 日志格式与打码规则 | `tool_runtime/logging_utils.py` |
| 换模型供应商 | `llm/deepseek.py` + `app/config.py`（`DEEPSEEK_*`） |
| MCP server 配置 / 发现注册 / TTL 刷新 | `mcp_source/config.py`、`host.py`、`naming.py`、`schema.py` |
| 能力面 overlay / 能力面合并 / 版本治理 / 刷新协调 | `tool_runtime/catalog.py` 的 `ToolCatalog` |
| MCP 工具 Handler（转发、错误映射、结果归一化） | `mcp_source/handler.py` |
| 离线 MCP 客户端（演示与测试） | `mcp_source/fake.py` |
| 快照前刷新钩子与动态能力面解析 | `tool_runtime/sources.py` 的 `ToolRefresher`、`agent/loop.py` 的 `AgentLoop(tool_refresher=/catalog=...)` |
| 离线演示脚本内容 | `llm/fake.py` 的 `build_offline_demo_script` |

---

## 10. 运行提示

- **首次真机运行需要 API Key**：`.env` 里的 `DEEPSEEK_API_KEY` 缺失时，程序打印 `[配置错误]` 并以退出码 2 结束，不会进入对话；`--offline` 不受影响。
- **`python main.py --offline` 不带问题参数会进入 REPL**，终端没有输出是在等你输入；按 `Ctrl+C` 或输入 `/exit` 退出。
- **控制台只打印 ERROR 级日志**，完整调用链在 `logs/agent.log`；`--trace` 只是把 `snapshot_id` 等细节打到屏幕上。
- **PowerShell 管道中文乱码**是控制台编码问题，不是程序缺陷：先执行 `$OutputEncoding = [System.Text.UTF8Encoding]::new($false)` 即可。
- **数据落在租户目录**：`data/tenants/<tenant_id>/demo.db`，删除后下次启动会自动重建并灌种子数据。
- **运维状态落在** `data/tool_state.json`（`TOOL_STATE_FILE`）：删掉它就等于把所有停用 / 退役操作"恢复出厂"。
- **MCP 尚未接入 CLI**：`mcp_source` 的 Host / 发现 / TTL 刷新与内核 `ToolCatalog` 已实现并有完整测试（`main.py` 已装配 `ToolCatalog`），但 `main.py` 目前不读取 `mcp_config.json`（M2 才接入）；示例配置见 `mcp_config.example.json`。

---

## 11. 附录：离线脚本内容

`--offline` 用的是脚本化 Fake 模型（`llm/fake.py`），三轮固定响应，可在无网络、无 Key 的情况下完整跑通闭环：

| 轮次 | 模型行为 | 结果 |
|---|---|---|
| 1 | 调用 `weather_get_weather`（`{"city": "北京", "unit": "c"}`） | 成功；`ops` 能力面钉的是 `1.1.0`，结果里带 `tool_version=1.1.0` |
| 2 | 调用 `db_query`（`SELECT COUNT(*) AS user_count FROM users`） | 成功，读当前租户的库（`demo-tenant` 为 5 行） |
| 3 | 不再调用工具，直接给总结 | `final_answer`，循环结束 |

想改看"能力面隔离"的离线版，把命令换成：

```powershell
python main.py --offline --role customer_service "看下 payment-api 的服务状态"
```

此时发给模型的 `tools` 里没有 `ops_service_status`，模型只能如实说明手上没有这个能力；`[统计]` 里也不会出现任何失败调用——因为根本没有发生"被拒绝"的调用。
