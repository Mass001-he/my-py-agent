# 工具生命周期的三个阶段：注册 → 发现 → 执行

本文按代码实际调用顺序，拆开讲清一个工具版本从"被写出来"到"被执行完"的全过程，并说明**多版本**、**多租户**与**有效期（TTL，MCP 外部工具）**分别落在哪一阶段。

- 配套阅读：[execution-flow.md](execution-flow.md)（一条完整命令的端到端流程图）、[mcp-integration.md](mcp-integration.md)（MCP 接入：Host / Client / Server）
- 涉及目录：`tools/`（工具实现与装配）、`tool_runtime/`（契约、能力面、注册表、策略、运行时、`ToolCatalog` 与来源协议）、`mcp_source/`（MCP 接入层）、`agent/loop.py`（每轮编排）
- 图中 Mermaid 可直接在 GitHub / VS Code Markdown 预览渲染

---

## 目录

1. [三阶段各管什么](#1-三阶段各管什么)
2. [总览图](#2-总览图)
3. [阶段一：注册](#3-阶段一注册)
4. [阶段二：发现](#4-阶段二发现)
5. [阶段三：执行](#5-阶段三执行)
6. [同一份工具定义在三阶段的形态变化](#6-同一份工具定义在三阶段的形态变化)
7. [常见问题](#7-常见问题)
8. [代码与测试索引](#8-代码与测试索引)

---

## 1. 三阶段各管什么

| 阶段 | 一句话定义 | 触发时机 | 输入 | 输出 | 失败后果 |
|---|---|---|---|---|---|
| 注册 | 把 Handler（或外部 MCP 工具定义）包装成不可变契约，按 `(name, version)` 登记进内存名册 | 进程启动时一次（`build_state`）；MCP 工具在 Host 启动/刷新时注册 | Handler 类 + 风险/权限/超时/版本声明；或 MCP `tools/list` 工具定义（经 Host 规范化） | `ToolDefinition` 存进 `ToolRegistry._registered_tools` | `ValueError`，进程起不来（问题在开发者侧）；MCP 启动失败抛 `MCPHostError` |
| 发现 | 把"内部名册"裁剪成"模型可见视图"，并留下可复核的凭据 | 每次调用 LLM 前（每轮一次；有 `catalog` / `tool_refresher` 时先刷新） | `CapabilityProfile` + `ToolContext` + 注册表当前状态 | `ToolSnapshot`（含 `snapshot_id`）+ `tools` 数组 | 不会失败；被裁掉的工具只是不出现 |
| 执行 | 把模型的一次 `tool_call` 变成结构化结果 | 模型返回 `tool_calls` 后 | `ToolCall` + `ToolContext` + `ToolSnapshot` | `ToolResultMessage` | 收敛成结构化错误码，绝不抛异常 |

三者的关系是**单向依赖**：

```text
注册（写一次） → 发现（每轮读） → 执行（每次调用读 + 复核）
```

- 注册发生在对话之前，**只做一次**；
- 发现发生在每轮 LLM 请求之前，**必须重复做**（否则热停用不生效）；
- 执行发生在每轮模型"点名"某个工具之后，**逐次做**。

两个横切关注点必须分开看：

| 关注点 | 载体 | 回答的问题 | 作用阶段 |
|---|---|---|---|
| 多版本 | 注册键 `(name, version)` + 能力面钉版 | 这一轮**用哪个实现** | 注册登记、发现选定、执行复核 |
| 多租户 | `ToolContext.tenant_id` | 这是**谁的数据** | 发现（进指纹）、执行（Handler 解析库文件） |
| 有效期（TTL） | `ToolDefinition.ttl_s` + `RegisteredTool.expires_at` | 这份契约**现在还有效吗** | 发现（过期版本跳过）、执行（第 4.5 步 `TOOL_EXPIRED`） |

---

## 2. 总览图

```mermaid
flowchart LR
    subgraph S1["阶段一 注册：一次性固化契约"]
        A1["本地 Handler 类<br/>name + ArgsModel + handle"] --> A2["build_definition<br/>反射 pydantic 生成 schema"]
        A2 --> A3["ToolRegistry.register<br/>八项校验 + 版本查重"]
        A5["MCPHost.start / ensure_fresh<br/>tools/list → 过滤、名称映射、schema 规范化"] --> A6["build_external_definition<br/>schema_mode=JSON_SCHEMA + source + ttl_s"]
        A6 --> A3
        A3 --> A4["_registered_tools[name@version]<br/>ToolDefinition + enabled + release_status + expires_at"]
        A0["ToolStateStore<br/>data/tool_state.json"] --> A4
    end
    subgraph S2["阶段二 发现：每轮生成公开视图"]
        B6["ToolCatalog.merge_profiles<br/>合并来源 overlay"] --> B0["CapabilityProfile<br/>工具名 → 钉住版本"]
        B0 --> B1["build_snapshot<br/>能力面 ∧ 启停 ∧ TTL ∧ 权限"]
        B2["ToolContext<br/>tenant_id / role / permissions"] --> B1
        B1 --> B3["ToolEntry<br/>name + version + signature_hash"]
        B3 --> B4["snapshot_id<br/>snap 加 12 位哈希"]
        B4 --> B5["public_tools<br/>发给 LLM 的 function 声明"]
    end
    subgraph S3["阶段三 执行：12 步 + 4.5 TTL 流水线"]
        C1["ToolCall<br/>tool_call_id + name + arguments_json"] --> C2["0-5 步<br/>绑定、钉版、启停、退役、TTL、快照一致"]
        C2 --> C3["6-8 步<br/>参数（pydantic / JSON Schema）、权限、风险"]
        C3 --> C4["9 步<br/>带超时执行 Handler"]
        C4 --> C5["10-11 步<br/>归一化、截断、落日志"]
    end
    A4 --> B1
    B2 --> B1
    B5 --> C1
```

---

## 3. 阶段一：注册

### 3.1 流程图

```mermaid
flowchart TD
    P0["main.build_state"] --> P1["ToolRegistry(logger, state_store)<br/>load_families + load_versions"]
    P1 --> P2["本地路径：build_definition<br/>handler + description + risk + permissions + timeout + version"]
    M0["MCP 路径：MCPHost.start / ensure_fresh<br/>tools/list → 过滤、名称映射、schema 规范化"] --> M1["build_external_definition<br/>description + schema + source + ttl_s + JSON_SCHEMA"]
    M1 --> P8
    P2 --> P3{"handler 有 ArgsModel 吗"}
    P3 -- "没有" --> F1["ValueError：缺少 ArgsModel<br/>进程启动失败"]
    P3 -- "有" --> P4["版本号校验 VERSION_PATTERN"]
    P4 --> P5["schema_from_model<br/>名字正则 + extra=forbid 检查"]
    P5 --> P6["model_json_schema 后裁剪<br/>去掉 title、examples、$schema、$defs<br/>强制 type=object、additionalProperties=false"]
    P6 --> P7["组装 frozen ToolDefinition<br/>permissions 转 frozenset，tags 转 tuple"]
    P7 --> P8["registry.register<br/>_validate 八项 + name@version 查重"]
    P8 --> P9{"校验通过且该版本未注册？"}
    P9 -- "否" --> F3["ValueError：注册被拒<br/>定义不进入注册表"]
    P9 -- "是" --> P10["_registered_tools[name, version] = RegisteredTool<br/>并回放持久化的 enabled / status"]
    P10 --> P11["写日志 tool.register<br/>名字、版本、风险、权限、超时、发布状态"]
    P11 --> P12{"还有下一个版本吗"}
    P12 -- "有" --> P2
    P12 -- "没有" --> P13["validate_assembly<br/>能力面引用的版本必须存在且未退役"]
    P13 --> P14["应用停用清单<br/>TOOL_DISABLE + --disable-tool<br/>不带 @ 即族级"]
    P14 --> P15["产物：4 个可被发现的 ToolDefinition<br/>weather@1.0.0 / weather@1.1.0<br/>db_query@1.0.0 / ops_service_status@1.0.0"]
```

### 3.2 每一步在做什么

| 步 | 代码位置 | 动作 | 为什么放在这一步 |
|---|---|---|---|
| 1 | `main.py::build_state` | 建 `ToolRegistry`，并把 `ToolStateStore` 里上次的族级/版本级状态读进内存 | 运维"下线了某个工具"必须活过重启，否则等于没有下线能力 |
| 2 | `registry.py::build_definition` | 取工具名（显式 `name` 优先，否则回退 `handler.name`），再取 `handler.ArgsModel` | `ArgsModel` 是 schema 的唯一来源，缺了就无法生成说明书 |
| 3 | 同上 | 校验版本号匹配 `VERSION_PATTERN` | 版本号会拼进 `name@version` 键与日志，非法值会让状态文件与排查都不可读 |
| 4 | `validation.py::schema_from_model` | 校验名字正则 `^[a-zA-Z0-9_-]{1,64}$`；校验 `model_config` 里 `extra="forbid"` | 名字带点号会在真机 `chat.completions` 直接 400；`extra` 不禁止会出现"文档说不许额外字段、校验却默默接受" |
| 5 | 同上 | `model_json_schema()` 后递归裁掉 `title`/`examples`/`$schema`，去掉 `$defs`/`definitions`，强制 `type=object`、`additionalProperties=false` | 这些字段对模型决策无益，只白耗 token；显式 `properties` 避免部分厂商校验报错 |
| 6 | `build_definition` | 把 `required_permissions` 转 `frozenset`、`tags` 转 `tuple`，组装 `frozen=True` 的 `ToolDefinition` | 防外部持引用后偷改；冻结对象可安全共享给多个协程 |
| 7 | `ToolRegistry.register` | 先 `_validate`，再按 `(name, version)` 查重，最后落条目并写 `tool.register` 日志 | 先校验再判重，避免非法定义占用注册键；同名不同版本**允许**共存 |
| 8 | `register` 内部 | 若状态存储里有该 `name@version` 的记录，回放到 `enabled` / `disabled_reason` / `release_status` | 让"重启后状态复原"发生在注册那一刻，运行期无需再判断 |
| 9 | `main.py::build_state` | `validate_assembly()` 校验"能力面引用的版本存在且未退役""租户引用的能力面存在" | 配置写错要炸在启动期；运行期表现只会是"某角色莫名少个工具" |
| 10 | `main.py::_apply_disable` | 合并 `TOOL_DISABLE` 与 `--disable-tool`，逐个 `disable(...)`；找不到则打印 `[warn]` | 停用是"运行期状态"，与"定义"分离，才能随时启用回来 |

> **MCP 外部工具的注册路径**：MCP 工具不经过 `build_definition`（它没有 `ArgsModel`，schema 来自远端 `tools/list` 的 `inputSchema`），而是由 `MCPHost` 完成「白名单过滤 → 名称映射 → schema 规范化」后调用 `registry.build_external_definition(...)` 构造定义，再走同一个 `ToolRegistry.register()`。与本地工具相比多出三项元数据：`source`（`ToolSource`，`kind` 为自由字符串：本地 `local`、MCP 为 `mcp` 且带 `server_id` / `original_name`，其完整性由适配层 `mcp_source.ensure_mcp_source()` 保证）、`ttl_s`（有效期，到期后不进新快照）、`schema_mode`（`pydantic` / `json_schema`）。细节见 [mcp-integration.md](mcp-integration.md)。

### 3.3 注册期的八项契约校验（`ToolRegistry._validate`）

| # | 校验项 | 不通过时的错误 | 拦住的真实事故 |
|---|---|---|---|
| 1 | 工具名匹配 `TOOL_NAME_PATTERN` | `ValueError: 非法工具名` | DeepSeek/OpenAI 的 `function.name` 不允许点号，线上 400 |
| 2 | 版本号匹配 `VERSION_PATTERN` | `ValueError: 版本号非法` | 版本进不了 `name@version` 键，状态持久化与日志归因全失效 |
| 3 | `handler.name` 与 `schema.name` 完全一致 | `ValueError: handler.name 与 schema.name 不一致` | 名字与实现错配，日志与调用对不上号 |
| 4 | `parameters.type == "object"` | `ValueError: parameters.type 必须是 object` | function calling 约定参数必须是对象 |
| 5 | 本地 pydantic 工具：`parameters.additionalProperties is False`；外部 JSON Schema 工具（`schema_mode=JSON_SCHEMA`）：走 `check_external_schema` 校验 JSON Schema 合法（不强制 `additionalProperties`） | `ValueError: additionalProperties 必须为 false` / `ValueError: 外部 JSON Schema 非法` 等 | 模型塞入未定义参数，执行期才炸；远端恶意/畸形 schema |
| 6 | `timeout_s` 为正数 | `ValueError: timeout_s 必须为正数` | 非正数会让 `asyncio.wait_for` 立刻判超时 |
| 7 | `description` 非空（去掉空白后） | `ValueError: 缺少 description` | 模型无法判断何时调用该工具 |
| 8 | `ttl_s` 为 `None`（永不过期）或正数 | `ValueError: ttl_s 必须为正数或 None` | 非正数会让工具一注册就过期 |

> 第 5 项按 `schema_mode` 分派：本地 pydantic 工具仍强制 `additionalProperties=false`；外部工具保留远端 JSON Schema 语义（不篡改、不补 `additionalProperties`），只校验 schema 本身合法（体积 ≤ 64KB、深度 ≤ 32、属性数 ≤ 200、Draft 2020-12）。内核 `_validate` 只做来源无关的通用校验；来源专属约束（如 MCP 来源必须带 `server_id` / `original_name`）由适配层 `mcp_source.ensure_mcp_source()` 在注册前保证。

### 3.4 三个维度不能互相冒充

多版本能力的前提是三件事各归各位：

| 维度 | 载体 | 语义 | 可逆 |
|---|---|---|---|
| `version` | 注册键 `(name, version)` | 这是**哪一份实现**；同名多版本共存，谁用哪个由能力面钉死 | — |
| `enabled` | `RegisteredTool.enabled` / `FamilyState.enabled` | **现在能不能用**：族级（所有版本）与版本级两级 | 可 `enable` |
| `release_status` | `ToolReleaseStatus` | **还对外提供吗**：`ACTIVE` / `DEPRECATED`（仍可钉版但告警）/ `RETIRED`（不再进新快照） | `RETIRED` 不可逆 |

用 `enabled` 表达"这个版本要下线了"会丢掉不可逆语义；用 `release_status` 表达"先别用"又会失去秒级恢复能力。所以两者都保留，但**互不代替**。

### 3.5 真实产物（`registry.describe()` 节选）

```json
{
  "name": "db_query",
  "version": "1.0.0",
  "description": "对当前租户的 SQLite 演示库执行单条只读 SELECT 查询。可用表：users(id,name,city,role,created_at)、orders(id,user_id,amount,status,created_at)。必须使用 ? 占位符传参，禁止多语句与写操作。",
  "risk": "MEDIUM",
  "permissions": ["tool.db.read"],
  "timeout_s": 5.0,
  "enabled": true,
  "family_enabled": true,
  "disabled_reason": "",
  "release_status": "active",
  "tags": ["demo", "read", "sql"],
  "source": {"kind": "local"},
  "ttl_s": null,
  "expired": false,
  "schema_mode": "pydantic",
  "schema": {
    "additionalProperties": false,
    "properties": {
      "sql": {"description": "单条只读 SQL，必须以 SELECT 或 WITH 开头，不要带分号，不要写注释", "maxLength": 2000, "minLength": 6, "type": "string"},
      "params": {"description": "与 SQL 中 ? 占位符顺序对应的绑定参数（不要把值拼进 SQL 字符串）", "items": {}, "maxLength": 32, "type": "array"},
      "limit": {"default": 50, "description": "最多返回行数（1-200）", "maximum": 200, "minimum": 1, "type": "integer"}
    },
    "required": ["sql"],
    "type": "object"
  }
}
```

> `describe()` 是给 CLI `/tools` 用的展示视图，**不含 handler**，所以可以安全打印。`enabled` 与 `family_enabled` 分两列，是因为"族级停用"必须能压过"版本级启用"。
>
> MCP 工具的 `describe()` 中 `source` 为 `{"kind": "mcp", "server_id": "demo", "original_name": "echo", "transport": "stdio"}`，`schema_mode` 为 `"json_schema"`，`ttl_s` 为正数，`expired` 随 `registry.now()` 动态计算；这些字段仅内部可见，不进入 `public_tools()`。

---

## 4. 阶段二：发现

"发现"包含两个动作：**发布**（能力面 + ctx → 快照 → 发给模型）和**复核**（执行时按快照再确认一次）。

### 4.1 流程图

```mermaid
flowchart TD
    D0["AgentLoop.run 第 N 轮"] --> D0B["若配置了 catalog / tool_refresher：<br/>await ensure_fresh() 刷新来源 TTL"]
    D0B --> D1["registry.build_snapshot(profile, ctx)"]
    D1 --> D2["按 profile.tool_names 排序遍历<br/>注意：不再遍历全量注册表"]
    D2 --> D3{"族级启停允许吗"}
    D3 -- "否" --> X1["跳过：family_disabled"]
    D3 -- "是" --> D4{"该版本已注册吗"}
    D4 -- "否" --> X2["跳过：missing_version<br/>配置错版本不炸整轮"]
    D4 -- "是" --> D5{"版本启用且未退役？"}
    D5 -- "否" --> X3["跳过：version_disabled / retired"]
    D5 -- "是" --> D5B{"未超过 TTL？<br/>MCP 外部定义有效期"}
    D5B -- "否" --> X3B["跳过：expired<br/>等待 Host 刷新续期"]
    D5B -- "是" --> D6{"ctx 权限覆盖 required_permissions 吗"}
    D6 -- "否" --> X4["跳过：missing_permission<br/>写 snapshot.tool_hidden 日志"]
    D6 -- "是" --> D7["生成 ToolEntry<br/>name + version + description<br/>parameters 深拷贝成纯 JSON<br/>risk_level + signature_hash"]
    D7 --> D8["snapshot_id = sha256(tenant, profile, tools[name, version, signature, risk]) 前 12 位"]
    D8 --> D9["写日志 snapshot.build<br/>含 skipped 明细"]
    D9 --> D10["public_tools()<br/>只输出 type、function、name、description、parameters"]
    D10 --> D11["llm.chat(messages, tools=...)"]
    D11 --> D12{"模型返回 tool_calls 吗"}
    D12 -- "否" --> D13["文案即最终答案，本轮结束"]
    D12 -- "是" --> D14["to_tool_calls(response, snapshot_id)<br/>保留 tool_call_id、arguments_json、index"]
    D14 --> D15["进入执行阶段：按快照绑定解析 + 版本复核"]
```

### 4.2 发布：从能力面到模型可见视图

| 步 | 代码位置 | 动作 | 细节 |
|---|---|---|---|
| 1 | `agent/loop.py::AgentLoop.run` | 每轮开头（可选）`await tool_refresher.ensure_fresh()`（注入 `catalog` 时由其协调各来源），再动态解析能力面并重建快照 | 不缓存，保证上一轮的 `/disable`、`/retire`、`/profile` 能立刻生效；注入 `catalog` 时 `repin` 在下一轮立即可见 |
| 2 | `ToolRegistry.build_snapshot` | 以 `profile.tool_names()` 为遍历起点 | 能力面是**白名单**：遍历注册表再过滤会让"漏配"变成"默认可见" |
| 3 | 同上 | 三重裁剪：族级启停 → 版本存在/启用/未退役/未过期 → 权限 | 被裁掉的工具分别进入 `family_disabled` / `missing_version` / `version_disabled` / `retired` / `expired` / `missing_permission` 桶，随日志落盘 |
| 4 | 同上 | 生成 `ToolEntry` | `parameters` 做 `jsonable(dict(...))` 深拷贝，快照与注册表不共享可变对象 |
| 5 | 同上 | 记录 `signature_hash = sha256(canonical(parameters))` | 只覆盖参数契约；描述文案变化不影响签名 |
| 6 | 同上 | 算 `snapshot_id` | 材料是 `(tenant, profile, [(name, version, signature, risk)])`，**与时间无关** → 同内容必同 id |
| 7 | `ToolSnapshot.public_tools` | 输出 tools 数组 | 按名字排序，请求体稳定，便于缓存与 diff |
| 8 | `llm/adapter.py::to_tool_calls` | 模型调用转 `ToolCall` | `tool_call_id` 原样保留；空 arguments 回退为 `{}`；`snapshot_id` 挂到每个调用上 |

真实样本的形状（具体哈希取决于当轮 tenant / profile / 版本）：

```text
snapshot_id  = snap-xxxxxxxxxxxx
tenant_id    = demo-tenant
profile_name = ops
names        = ["db_query", "ops_service_status", "weather_get_weather"]
pinned       = {"db_query": "1.0.0", "ops_service_status": "1.0.0", "weather_get_weather": "1.1.0"}
```

改任何一个工具的 `ArgsModel`、增删工具、换能力面钉的版本、换租户，`snapshot_id` 都会变；只改描述文案，`snapshot_id` 不变（但 `description` 仍会进入下发给模型的声明）。

### 4.3 模型能看到什么、看不到什么

| 字段 | 模型可见 | 说明 |
|---|---|---|
| `name` / `description` / `parameters` | 是 | 本地工具来自 `ArgsModel` 反射；MCP 工具来自 Host 规范化后的远端 `inputSchema` |
| `handler` | **否** | 实现细节永不出 L1 边界 |
| `version` | **否** | 版本是宿主决定项，模型只看到"这个名字的工具"，拿不到"还有哪些版本" |
| `risk_level` | 否（只参与计算 `snapshot_id`） | 模型不需要知道风险分级 |
| `required_permissions` / `timeout_s` / `tags` | **否** | 属于宿主策略，暴露反而诱导模型"绕过" |
| `source` / `ttl_s` / `schema_mode` | **否** | 来源、有效期、校验模式只进 `describe()` 与日志，不影响模型可见声明 |
| 能力面外的工具 | **否** | 连名字都不会出现，因此无法被探测 |

### 4.4 复核：执行期的一致性检测

模型"看到的"和"现在要执行的"必须一致，否则按错误处理（`ToolRuntime._check_snapshot`）：

| 层 | 比对对象 | 触发场景 | 错误码 | 内部记录（只进日志） |
|---|---|---|---|---|
| 第一层 | `call.snapshot_id` vs 当前 `snapshot.snapshot_id` | 两轮之间增删工具、改任一 schema、换租户或能力面 | `SCHEMA_MISMATCH` | `expected_snapshot` / `current_snapshot` |
| 第二层 | 快照中是否存在该工具 | 本轮根本没开放它（防御伪造空快照） | `TOOL_NOT_AVAILABLE` | `available_tools` |
| 第三层 | `entry.version` vs `definition.version`，以及 `entry.signature_hash` vs `definition.signature()` | 只有这个工具被替换了版本或参数契约热更新 | `SCHEMA_MISMATCH` | `snapshot_version` / `current_version` / `snapshot_id` |

`_check_snapshot` 只处理"漂移"。"未注册 / 已停用 / 已退役 / 已过期（`TOOL_EXPIRED`）"在它之前就有专门错误码，混进来会让错误语义失真。

`snapshot` 参数是**必填**的：留一个 `None` 后门等于允许任何调用方绕过能力面裁剪，那条路径上的"多租户/多版本"瞬间失效。

---

## 5. 阶段三：执行

### 5.1 流程图

```mermaid
flowchart TD
    R0["execute_many：按 tool_calls 顺序逐个 execute"] --> R1["记录 started 与 stage=init"]
    R1 --> S0{"0：tool_call_id 非空？"}
    S0 -- "否" --> E0["INTERNAL_ERROR<br/>调用方缺陷，无法回喂配对"]
    S0 -- "是" --> S1{"1：快照里有这个工具？"}
    S1 -- "否" --> E1["TOOL_NOT_AVAILABLE<br/>details 给 available_tools"]
    S1 -- "是" --> S2{"2：快照钉住的版本已注册？"}
    S2 -- "否" --> E2["TOOL_VERSION_UNAVAILABLE<br/>版本号只进 internal_details"]
    S2 -- "是" --> S3{"3：族级 + 版本级都启用？"}
    S3 -- "否" --> E3["TOOL_DISABLED<br/>details 给 disabled_reason"]
    S3 -- "是" --> S4{"4：发布状态不是 RETIRED？"}
    S4 -- "否" --> E4["TOOL_RETIRED"]
    S4 -- "是" --> S4B{"4.5：TTL 未过期？"}
    S4B -- "否" --> E4B["TOOL_EXPIRED，retryable=true"]
    S4B -- "是" --> S5{"5：快照一致性通过？"}
    S5 -- "否" --> E5["SCHEMA_MISMATCH 或 TOOL_NOT_AVAILABLE"]
    S5 -- "是" --> S6{"6：arguments_json 合法且通过<br/>绑定版本的参数契约？<br/>（pydantic 或外部 JSON Schema）"}
    S6 -- "否" --> E6["INVALID_ARGUMENTS<br/>reason 区分 malformed_json<br/>arguments_not_object<br/>schema_validation_failed"]
    S6 -- "是" --> S7{"7：required_permissions 全在<br/>ctx.permissions 里？"}
    S7 -- "否" --> E7["PERMISSION_DENIED<br/>details 只有 tool"]
    S7 -- "是" --> S8{"8：风险已审批？<br/>HIGH/CRITICAL 需 approvals<br/>或 allow_high_risk"}
    S8 -- "否" --> E8["RISK_NOT_APPROVED"]
    S8 -- "是" --> S9["9：预算 = min 工具超时 与 ctx 剩余<br/>asyncio.wait_for 执行 handler.handle"]
    S9 -- "超时" --> E9["TIMEOUT，retryable=true"]
    S9 -- "业务失败 ToolExecutionError" --> E10["BUSINESS_ERROR"]
    S9 -- "未捕获异常" --> E11["HANDLER_ERROR，堆栈与异常原文只进日志"]
    S9 -- "成功" --> S10["10：_normalize_result 统一成 JSON 对象<br/>试序列化，不可序列化降级 HANDLER_ERROR<br/>超长截断并标记 truncated"]
    S10 --> S11["11：_finish 收尾"]
    E0 --> F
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
    F["算 duration_ms，写 tool.call 日志<br/>返回 ToolResultMessage"]
```

### 5.2 每一步的输入、判定与产出

| 步 | 输入 | 判定依据 | 失败码 | 日志 `stage` |
|---|---|---|---|---|
| 0 | `ToolCall.tool_call_id` | 非空字符串 | `INTERNAL_ERROR` | `init` |
| 1 | `ToolCall.name` + 快照 | `snapshot.get(name)` 是否存在（不存在时 details 给 `available_tools`） | `TOOL_NOT_AVAILABLE` | `snapshot_binding` |
| 2 | `entry.version` + 注册表 | `registry.get(name, entry.version)` 是否取到定义 | `TOOL_VERSION_UNAVAILABLE` | `version_binding` |
| 3 | `name` / `version` | `registry.is_enabled()`（族级与版本级同时为真） | `TOOL_DISABLED` | `enabled` |
| 4 | 同上 | `registry.release_status()` 是否为 `RETIRED` | `TOOL_RETIRED` | `release_status` |
| 4.5 | `name` / `entry.version` | `registry.is_expired(name, version)` 是否为真（仅 MCP 外部工具会过期；本地工具 `ttl_s=None` 永不过期） | `TOOL_EXPIRED`（可重试） | `ttl` |
| 5 | `call.snapshot_id`、`snapshot`、`definition` | 快照 id / 版本 / 签名三项 | `SCHEMA_MISMATCH` / `TOOL_NOT_AVAILABLE` | `snapshot_check` |
| 6 | `call.arguments_json` | JSON 可解析、是对象；按 `schema_mode` 分派：`pydantic` 走绑定版本的 `ArgsModel`，`json_schema` 走外部 JSON Schema（`validate_external_arguments`） | `INVALID_ARGUMENTS` | `validation` |
| 7 | `definition.required_permissions` | 含通配（`*` / `tool.*`）后是否被 `ctx.permissions` 覆盖 | `PERMISSION_DENIED` | `permission` |
| 8 | `definition.risk_level` | LOW/MEDIUM 直通；HIGH/CRITICAL 需 `ctx.approvals` 或 `allow_high_risk` | `RISK_NOT_APPROVED` | `risk` |
| 9 | 已校验的 `args` + `ctx` | 预算 `<= 0` 直接判超时；否则 `asyncio.wait_for(handler.handle(args, ctx), budget)` | `TIMEOUT` / `BUSINESS_ERROR` / `HANDLER_ERROR` | `handler` |
| 10 | Handler 返回值 | `_normalize_result`：Mapping 原样、`None` 转 `{"result": null}`、其它包成 `{"result": ...}` | 不可序列化降级 `HANDLER_ERROR` | `serialize` |
| 11 | 以上所有 | `_finish` 组装 `ToolResultMessage` + 写 `tool.call` 日志（`ok` 时 INFO，失败时 WARNING） | — | 沿用上一步 |

### 5.3 案例：能力面外的调用，为什么"无法区分"

`customer_service` 能力面只含 `weather_get_weather` 与 `db_query`。若模型硬要调用 `ops_service_status`，回喂给模型的就是：

```json
{
  "ok": false,
  "tool": "ops_service_status",
  "error": {
    "code": "TOOL_NOT_AVAILABLE",
    "message": "工具 ops_service_status 当前不可用",
    "details": {
      "tool": "ops_service_status",
      "available_tools": ["db_query", "weather_get_weather"]
    },
    "retryable": false
  }
}
```

日志里的 `internal_details` 才会写清真实原因：

```json
{"reason": "not_in_snapshot", "tenant_id": "demo-tenant", "role": "customer_service", "profile": "customer_service"}
```

要点：

- "不存在 / 不属于你的角色 / 没被授予权限"三种情况**回完全同一句话**，模型无法据此推断能力面结构；`available_tools` 只回快照内的工具名（模型本来就能从 `tools` 数组看到），不会扩大信息面。
- 被撤权后的兜底也一样：`PERMISSION_DENIED` 的 `details` 只有 `{"tool": ...}`，`missing_permissions` / `granted_permissions` / `user_id` / `tenant_id` / `role` 全部进 `internal_details`。
- `retryable=false` 告诉模型"重试同样参数没有意义"，因此它通常会改为解释原因；
- `tool_call_id` 与 `assistant.tool_calls[].id` 严格一致，缺了就会被服务端判 400。

### 5.4 超时预算怎么算

```text
实际超时 = min(definition.timeout_s, ctx.deadline 剩余时间)
```

- 工具自己的超时是"单次上限"（天气 3s、数据库 5s、运维 3s）；
- `ToolContext.with_timeout(...)` 创建带整体预算的上下文，防止"每个工具都不超时、但整轮聊到天荒地老"；
- 预算已耗尽（`<= 0`）时不进入 Handler，直接返回 `TIMEOUT`（details 给 `remaining_s`）；真正执行超时则返回 `TIMEOUT`（details 给 `timeout_s`），两者都 `retryable=true`。

### 5.5 为什么这一层永远不抛异常

除 `asyncio.CancelledError` 必须继续上抛（外部主动终止，不属于工具失败）外，所有异常都被收敛成 `ToolResultMessage`：

- 编排器不需要 `try/except` 包住每次调用；
- 模型永远能拿到"发生了什么"，从而决定下一步；
- 失败信息对模型友好（`code` + `message` + `details`），对运维友好（日志里有 `stage`、`version`、`tenant_id`、`error_internal`）。

---

## 6. 同一份工具定义在三阶段的形态变化

| 阶段 | 数据结构 | 含 handler | 含风险/权限/超时 | 含版本 | 可变性 | 谁能拿到 |
|---|---|---|---|---|---|---|
| 注册 | `ToolDefinition` | 是（外部工具为 `MCPToolHandler`，`ArgsModel=None`） | 是 | 是 | `frozen=True`（启停/发布状态/过期时间另存在 `RegisteredTool`） | 仅 `ToolRegistry` 内部 |
| 发现 | `ToolEntry` / `ToolSnapshot` | **否** | 只有 `risk_level`（参与算 id） | 是（钉住的版本） | `frozen=True` | 编排器；模型只拿到 `public_tools()` |
| 执行 | `ToolCall` / `ToolResultMessage` | 否 | `risk_level` 回填到结果 | 结果对象不暴露版本，日志里有 | `frozen=True` | 编排器、CLI |

字段裁剪示例：

```text
ToolDefinition
 ├─ schema: name / description / parameters
 ├─ handler: <WeatherHandlerV2 object>      ← 发现阶段被裁掉
 ├─ risk_level: LOW                         ← 进入快照，但不发给模型
 ├─ required_permissions: {tool.weather.read} ← 只留在注册表与策略判定里
 ├─ timeout_s: 3.0 / version: 1.1.0 / tags
 ├─ source: ToolSource(kind=local / mcp) ← 只进 describe() 与日志，不下发模型
 ├─ ttl_s: None（本地）/ 300.0（MCP）      ← 快照期判定是否过期；RegisteredTool.expires_at 存计算后的到期时刻
 ├─ schema_mode: pydantic | json_schema   ← 决定第 6 步参数校验走哪条路径
 └─ （可变的 enabled / disabled_reason / release_status 在 RegisteredTool 上）

ToolEntry（快照项）
 ├─ name / version / description / parameters（深拷贝）
 ├─ risk_level
 └─ signature_hash: <sha256(args model schema)>

public_tools()（发给模型的唯一出口）
 └─ {"type": "function", "function": {name, description, parameters}}
```

---

## 7. 常见问题

**Q1：为什么权限不足时，工具不出现在模型看到的列表里？**
因为快照构建期就按 `ctx.permissions` 裁剪了。下发一个必然 `PERMISSION_DENIED` 的工具，既浪费 token，也会诱导模型反复试探。执行期第 7 步的权限检查仍保留，它防的是"快照生成之后被撤权"这种 TOCTOU 场景。

**Q2：`TOOL_NOT_AVAILABLE` / `TOOL_DISABLED` / `TOOL_RETIRED` / `PERMISSION_DENIED` 怎么区分？**

| 错误码 | 含义 | 典型触发 |
|---|---|---|
| `TOOL_NOT_AVAILABLE` | 不在本轮视图里（能力面外、或已被裁掉） | 客服角色调运维工具 |
| `TOOL_DISABLED` | 快照之后被运维停用（族级或版本级） | 本轮对话中执行 `/disable` |
| `TOOL_RETIRED` | 该版本已退役，但旧快照仍指着它 | 灰度结束后退役旧版 |
| `PERMISSION_DENIED` | 可见、但执行许可被撤 | 运行期吊销权限 |

前三个都发生在"能不能看到/拿到"的层面，第四个发生在"拿到之后能不能执行"的层面。

**Q3：为什么 `snapshot_id` 不含时间？**
它要能用于"漂移检测"和"跨日志比对"。若含时间，每轮 id 都不同，`SCHEMA_MISMATCH` 就永远成立。现在同内容必同 id，`created_at` 单独记录在快照里。

**Q4：为什么每轮都重建快照，不缓存？**
为了让"热停用 / 退役 / 切能力面"从下一轮立即生效，也让日志里每轮都有独立的 `snapshot.build` 事件可追溯。代价只是一次白名单遍历 + 一次哈希，可忽略。

**Q5：注册过的工具能改定义吗？**
不能原地改。`ToolDefinition` 是冻结对象。想换实现就注册一个新版本（`name@2.0.0`），让能力面逐步切过去；仅启停用 `disable` / `enable`，仅下线用 `retire`。

**Q6：为什么 `version` 不发给模型？**
模型只需要知道"有个叫 weather_get_weather 的工具、参数长这样"。告诉它版本号会诱导它主动要求"用 1.1.0"这类越权表达，而版本只应由宿主的能力面决定。

**Q7：重启之后运维的停用还在吗？**
在。`ToolStateStore` 把族级与版本级状态写到 `data/tool_state.json`，`ToolRegistry` 构造时读回、`register()` 时回放到对应条目。删掉这个文件等于"恢复出厂"，所有工具重新可见。

**Q8：`--disable-tool db_query` 之后模型还能调吗？**
不能。快照里直接没有它，模型只能得到 `TOOL_NOT_AVAILABLE`（而不是 `TOOL_DISABLED`）——因为对模型来说，"被运维关掉"和"从不存在"应该无法区分。`TOOL_DISABLED` 留给"快照之后才被停用"这个真实竞态。

**Q9：TTL 是什么？`TOOL_EXPIRED` 什么时候返回？**
`ttl_s` 是工具定义的"保质期"，当前只有 MCP 外部工具非空（本地工具默认 `None` 永不过期）。注册/续期时 `RegisteredTool.expires_at = now() + ttl_s`（时钟由 `registry.now()` 注入，默认 `time.monotonic`）。到期后 `build_snapshot()` 直接跳过该版本（`skipped["expired"]`）；如果模型拿着更早的快照来调用它，Runtime 第 4.5 步返回 `TOOL_EXPIRED`（`retryable=true`，`stage="ttl"`）。续期由 `ToolCatalog.ensure_fresh()`（依次协调 `MCPHost` 等来源刷新器）在每轮快照前完成，刷新失败不续期；`TOOL_EXPIRED` 告诉模型"稍后重试"而不是"永久不可用"。

**Q10：MCP 工具和本地工具在生命周期上有什么不同？**
通道完全相同：都注册进 `ToolRegistry`、都经 `build_snapshot` 裁剪、都由 `ToolRuntime` 12 步（含 4.5）执行。差异只有三处：① schema 来自远端 `inputSchema`（`schema_mode=json_schema`，**不强制** `additionalProperties=false`），参数按 JSON Schema 校验；② 定义带 `source`（`kind="mcp"` + `server_id` / `original_name`）与 `ttl_s`，到期后不进新快照；③ 注册/续期/退役由 `MCPHost` 驱动（`tools/list` 变化 → schema 指纹版本号变化 → 旧版 `retire`），能力面通过 `ToolCatalog` 的 overlay 合并进 `CapabilityProfile`，`repin` 对注入 `catalog` 的 `AgentLoop` 下一轮即时生效。详见 [mcp-integration.md](mcp-integration.md)。

---

## 8. 代码与测试索引

| 关注点 | 代码位置 |
|---|---|
| Handler 协议、`ToolSchema`、`ToolDefinition`、`ToolEntry`、`ToolSnapshot`、`ToolCall`、`ToolResultMessage` | `tool_runtime/models.py` |
| 签名与规范化 JSON | `tool_runtime/models.py::canonical_json`、`ToolSchema.signature` |
| 能力面、租户策略与解析 | `tool_runtime/capability.py` |
| 启停 / 退役状态持久化 | `tool_runtime/tool_state.py` |
| schema 反射与参数校验 | `tool_runtime/validation.py::schema_from_model`、`validate_arguments`；`check_external_schema`、`validate_external_arguments`（外部 JSON Schema） |
| 注册、两级启停、退役、快照、`snapshot_id`、`describe` | `tool_runtime/registry.py` |
| 12 步 + 4.5 TTL 流水线、超时、截断、收尾与日志 | `tool_runtime/runtime.py::execute` |
| 权限通配与风险审批 | `tool_runtime/policy.py` |
| 上下文、身份四项与预算 | `tool_runtime/context.py` |
| 4 个工具版本的声明、能力面、租户策略、装配校验 | `tools/__init__.py` |
| MCP 配置、发现注册、TTL 刷新 | `mcp_source/config.py`、`mcp_source/host.py`、`mcp_source/naming.py`、`mcp_source/schema.py` |
| 能力面 overlay / 能力面合并 / 版本治理 / 刷新协调 | `tool_runtime/catalog.py` 的 `ToolCatalog` |
| MCP 工具 Handler（参数转发 / 错误映射 / 结果归一化） | `mcp_source/handler.py` |
| MCP 离线客户端替身 | `mcp_source/fake.py` |
| 每轮编排、快照重建、刷新钩子与动态能力面解析 | `agent/loop.py::AgentLoop.run`（`tool_refresher` / `catalog`）、`tool_runtime/sources.py::ToolRefresher` |
| 模型调用 → `ToolCall` 转换 | `llm/adapter.py::to_tool_calls` |

| 阶段 | 对应测试 |
|---|---|
| 注册 | `tests/test_tools.py`（工具声明与行为、多版本 schema）、`tests/test_validation.py`（schema 反射、参数校验、同族两版本独立）、`tests/test_capability.py`（重复注册、状态持久化、装配校验）、`tests/test_contract_leak.py`（下发给模型的内容不含 handler/内部字段） |
| 发现 | `tests/test_capability.py`（能力面白名单、族级停用压过 profile、钉版缺失只跳过）、`tests/test_runtime.py`（漂移三层场景）、`tests/test_agent_loop.py`（每轮重建快照、能力面隐藏工具） |
| 执行 | `tests/test_runtime.py`（停用 / 退役 / 版本不可用 / 超时 / 截断 / handler 崩溃）、`tests/test_policy.py`（权限裁剪、撤权兜底、风险审批）、`tests/test_validation.py`（错误码与 details） |
| 注册 / 发现 / 执行（MCP + TTL） | `tests/test_ttl.py`（TTL 过期跳过、续期、`TOOL_EXPIRED`、来源无关校验）、`tests/test_mcp_config.py`（配置解析与校验）、`tests/test_mcp_naming_schema.py`（名称映射与 schema 规范化）、`tests/test_mcp_host.py`（发现、过滤、两阶段落地、`catalog` overlay 与合并、`ensure_mcp_source`）、`tests/test_mcp_execution.py`（经 Runtime 执行、错误映射、结果归一化）、`tests/test_mcp_refresh.py`（刷新单飞、schema 变化 freeze/repin）、`tests/test_mcp_agent.py`（AgentLoop 刷新钩子与 catalog 动态能力面解析）、`tests/test_catalog.py`（overlay 治理、能力面合并、刷新协调、版本治理、协议契约） |

```powershell
python -m pytest -q      # 172 passed（本地工具 79 + MCP/来源编排 93）
```
