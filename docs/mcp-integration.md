# MCP 集成：Host · Client · Server

本文说明 MCP（Model Context Protocol）如何接入本项目的工具系统：**发现 → 过滤 → 命名映射 → schema 规范化 → 统一注册 → 能力面合并 → TTL 刷新 → 经 Runtime 执行**。

- 配套阅读：[execution-flow.md](execution-flow.md)（一条命令的端到端流程）、[tool-lifecycle.md](tool-lifecycle.md)（注册 / 发现 / 执行三阶段）
- 涉及目录：`mcp_source/`（MCP 接入层）、`tool_runtime/`（契约、Registry、Runtime、策略、`ToolCatalog`、来源协议）、`agent/loop.py`（每轮快照前的刷新钩子与动态能力面解析）
- 图中 Mermaid 可直接在 GitHub / VS Code Markdown 预览渲染
- 文中字段名、错误码、日志事件名均与当前代码一致

> **当前进度（M0 / M1 已完成，M2 未开始）**
>
> - 已实现：契约层扩展（来源 / TTL / 外部 JSON Schema 校验）、完整的 `mcp_source` 接入层与内核 `ToolCatalog`（能力面合并 / overlay / 版本治理 / 刷新协调）；使用 `FakeMCPClient` 可离线跑通「启动发现 → 注册 → 快照 → Runtime 执行 → TTL 刷新」全链路，测试共 172 passed。
> - 尚未实现：真实 MCP SDK 的 stdio / streamable_http 客户端适配器，以及 `main.py` / CLI 的 MCP 装配接入（加载配置、启动 Host、合并能力面、注入 `catalog`/`tool_refresher`；当前 `main.py` 已装配 `ToolCatalog`，但尚未加载 MCP 配置）。因此**当前 `python main.py ...` 还不会连接任何 MCP server**；配置示例 [mcp_config.example.json](../mcp_config.example.json) 已可按 [config.py](../mcp_source/config.py) 的格式解析校验。

---

## 目录

1. [核心概念与不变量](#1-核心概念与不变量)
2. [模块布局](#2-模块布局)
3. [配置：mcp_config.json](#3-配置mcp_configjson)
4. [启动与发现：从 tools/list 到注册表](#4-启动与发现从-toolslist-到注册表)
5. [命名映射与 schema 规范化](#5-命名映射与-schema-规范化)
6. [注册元数据：来源 / TTL / 校验模式](#6-注册元数据来源--ttl--校验模式)
7. [能力面 overlay：MCP 工具如何可见](#7-能力面-overlaymcp-工具如何可见)
8. [TTL 与刷新：快照前 ensure_fresh](#8-ttl-与刷新快照前-ensure_fresh)
9. [执行：统一经过 Runtime](#9-执行统一经过-runtime)
10. [错误映射与结果归一化](#10-错误映射与结果归一化)
11. [日志事件](#11-日志事件)
12. [安全边界清单](#12-安全边界清单)
13. [装配示例（FakeMCPClient）](#13-装配示例fakemcpclient)
14. [测试索引](#14-测试索引)
15. [后续路线：M2 / M3](#15-后续路线m2--m3)

---

## 1. 核心概念与不变量

### 1.1 三概念在本项目的映射

| 概念 | 职责 | 本项目实现 |
|---|---|---|
| **Host** | 管理多个 server 连接；负责发现（initialize → tools/list）、白名单过滤、名称映射、schema 规范化、注册进 Registry、TTL 刷新与关闭（能力面 overlay / 版本治理 / 刷新协调委托 `ToolCatalog`） | [`mcp_source/host.py`](../mcp_source/host.py) 的 `MCPHost`；[`tool_runtime/catalog.py`](../tool_runtime/catalog.py) 的 `ToolCatalog` |
| **Client** | 一条到单个 server 的连接，只负责协议细节：initialize / list_tools / call_tool / close | [`mcp_source/protocol.py`](../mcp_source/protocol.py) 的 `MCPClientProtocol`；离线替身 `FakeMCPClient`（`fake.py`）；真实 SDK 适配器属 M2 |
| **Server** | 外部进程（stdio）或 HTTP 服务；其工具名、描述、`inputSchema` **一律视为不可信输入** | 配置中的 `MCPServerConfig`（`--stdio` 命令或 `url`） |

### 1.2 四条关键不变量

1. **不旁路**：MCP 工具必须注册进 `ToolRegistry`，经 `build_snapshot` 下发，并由 `ToolRuntime.execute()` 执行；`MCPToolHandler` 只在 Runtime 第 9 步被调用，与本地 Handler 走同一条流水线（参数校验、权限、风险、超时、截断、日志、错误码全部生效）。
2. **宿主决定一切策略**：风险等级、权限点、超时、TTL 全部来自宿主配置，绝不采信 MCP server 自报；`include_tools` 默认空 = 不暴露任何工具（默认拒绝）。
3. **来源与 TTL 内部可见、模型不可见**：`source` / `ttl_s` / `schema_mode` 只存在于 `ToolDefinition`、`describe()` 与日志，`public_tools()` 仍只有 `name / description / parameters`。
4. **契约变化只能新版本 + 旧版本退役**：刷新时 schema 变化 → 注册新版本（版本号由 schema 指纹派生）+ 旧版本 `retire`；是否把能力面钉版切到新版由 `on_schema_change` 决定；刷新失败不续期，过期工具不静默使用。

---

## 2. 模块布局

| 文件 | 职责 |
|---|---|
| `mcp_source/protocol.py` | `MCPToolInfo` / `MCPCallResult` / 四个错误类（`MCPClientError` 及子类）/ `MCPClientProtocol`；不绑定传输实现 |
| `mcp_source/config.py` | `MCPServerConfig` / `MCPConfig` / `load_mcp_config()` / `MCPConfigError`；JSON 校验、默认拒绝、凭据只存环境变量名 |
| `mcp_source/naming.py` | `map_tool_name()`：远端名 → 合法本地名（确定性、可逆） |
| `mcp_source/schema.py` | `normalize_input_schema()` / `schema_signature()` / `version_from_signature()` / `MCPSchemaError` |
| `mcp_source/handler.py` | `MCPToolHandler`：参数转发、错误映射、结果归一化；`ArgsModel = None` |
| `mcp_source/host.py` | `MCPHost` / `MCPHostError` / `MCP_SOURCE_KIND` / `ensure_mcp_source()`：生命周期、发现、两阶段落地、TTL 刷新；overlay / 版本治理委托 `ToolCatalog` |
| `mcp_source/fake.py` | `FakeMCPClient`：零 IO 可编程客户端（故障注入、延迟注入、调用记录），用于演示与测试 |
| `mcp_source/__init__.py` | 导出上述公共符号 |

`tool_runtime/` 侧的配套改动：

- `models.py`：`ToolSource`（`kind` 为自由字符串，本地默认 `local`，MCP 用 `mcp`）/ `SchemaMode`；`ToolDefinition` 新增 `source`、`ttl_s`、`schema_mode`。
- `errors.py`：新增错误码 `TOOL_EXPIRED`。
- `validation.py`：新增 `check_external_schema()`、`validate_external_arguments()`（`jsonschema` Draft 2020-12）。
- `registry.py`：新增 `build_external_definition()`、TTL 状态（`clock` 注入、`registered_at` / `expires_at`、`now()` / `is_expired()` / `expires_at()` / `renew_ttl()`）、`describe()` 增加来源与 TTL 字段、快照新增 `expired` 跳过桶；`_validate()` 只做来源无关的通用校验（来源完整校验由适配层负责）。
- `runtime.py`：新增第 4.5 步 TTL 检查（`TOOL_EXPIRED`）；第 6 步按 `schema_mode` 分派 pydantic / 外部 JSON Schema 校验；日志增加 `source_kind` / `server_id`。
- `sources.py`：来源无关的协议契约 `ToolRefresher`（`async ensure_fresh()`）与 `ToolSourceProvider`（含 `is_started` / `start()` / `ensure_fresh()` / `aclose()`）。
- `catalog.py`：`ToolCatalog` / `ToolCatalogError`——能力面 overlay 单一所有者（`pin` / `unpin` / `repin` / `overlays`）、能力面合并与解析（`merge_profiles()` / `profiles()` / `profile()`）、版本治理（`is_reusable_version()` / `allocate_version()` / `retire()`）、刷新协调（`add_refresher()` / `ensure_fresh()` / `aclose()`）。
- `agent/loop.py`：构造参数支持 `tool_refresher`（契约来自 `tool_runtime.sources`）与 `catalog`；每轮 `build_snapshot` 前 `await ensure_fresh()`，并从 `catalog` 动态解析能力面（`repin` 即时生效）。

---

## 3. 配置：mcp_config.json

MCP 配置是结构复杂的嵌套对象，不适合单行环境变量，因此使用 JSON 文件；示例见 [mcp_config.example.json](../mcp_config.example.json)。

### 3.1 完整字段表

| 字段 | 类型 | 默认 | 说明 |
|---|---|---|---|
| `id` | str | 必填 | server 标识，匹配 `^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$`，全局唯一 |
| `enabled` | bool | `true` | 为 false 时跳过连接，且不强制传输必填项（便于保留模板） |
| `transport` | str | `"stdio"` | `stdio` 或 `streamable_http` |
| `command` | str | `""` | stdio 传输；启用时必填 |
| `args` | str[] | `[]` | stdio 启动参数（仅字符串） |
| `env_allowlist` | str[] | `[]` | stdio 子进程透传的环境变量名白名单（供 M2 传输适配器使用；配置里不写值） |
| `url` | str | `""` | streamable_http 传输；启用时必填 |
| `headers_env` | obj | `{}` | `{"Authorization": "MCP_TOKEN"}` 形式：header 名 → 环境变量名；**不保存凭据值** |
| `ttl_s` | number | `300.0` | 定义有效期（秒），必须为正数；到期后工具不进新快照 |
| `timeout_s` | number | `8.0` | 单次 `tools/call` 超时（交给 Runtime 的 `timeout_s`），必须为正数 |
| `connect_timeout_s` | number | `10.0` | 连接/握手超时（供 M2 传输适配器使用） |
| `fail_policy` | str | `"fail_fast"` | `fail_fast`：连接/发现失败抛 `MCPHostError`；`skip`：仅告警并跳过该 server |
| `default_risk` | str | `"MEDIUM"` | 该 server 全部工具的风险等级（`LOW` / `MEDIUM` / `HIGH` / `CRITICAL`） |
| `permissions` | str[] | `[]` | 所需权限点；**留空时默认 `tool.mcp.<id>.call`** |
| `include_tools` | str[] | `[]` | 白名单；**空 = 默认拒绝**；`"*"` 表示全部 |
| `exclude_tools` | str[] | `[]` | 黑名单，优先级高于 `include_tools` |
| `expose_to_profiles` | str[] | `[]` | 工具暴露到哪些能力面（overlay 注入；profile 不存在时 `ToolCatalog.merge_profiles()` 报错） |
| `on_schema_change` | str | `"freeze"` | 刷新发现 schema 变化：`freeze` 保持旧钉版并告警；`repin` 把 overlay 切到新版本 |
| `auto_expose_new_tools` | bool | `false` | 运行期新增的远端工具是否自动暴露；`false` 时仅注册不暴露 |

### 3.2 示例

```json
{
  "servers": [
    {
      "id": "demo",
      "enabled": true,
      "transport": "stdio",
      "command": "python",
      "args": ["-m", "your_mcp_server"],
      "env_allowlist": ["API_TOKEN_ENV_NAME"],
      "ttl_s": 300,
      "timeout_s": 8,
      "fail_policy": "fail_fast",
      "default_risk": "MEDIUM",
      "include_tools": ["echo"],
      "exclude_tools": [],
      "expose_to_profiles": ["ops"],
      "on_schema_change": "freeze",
      "auto_expose_new_tools": false
    },
    {
      "id": "remote_docs",
      "enabled": false,
      "transport": "streamable_http",
      "url": "https://example.com/mcp",
      "headers_env": {"Authorization": "MCP_DOCS_TOKEN"},
      "include_tools": ["*"],
      "expose_to_profiles": ["customer_service"]
    }
  ]
}
```

### 3.3 配置校验规则（`load_mcp_config`）

- `path` 为 `None` 或文件不存在 → 返回空配置（MCP 未启用，不报错）。
- JSON 非法、根节点不是对象、`servers` 不是数组、元素不是对象 → `MCPConfigError`（`ValueError` 子类）。
- `id` 非法或重复；布尔/字符串/数字字段类型不对；`ttl_s` / `timeout_s` / `connect_timeout_s` 非正数；`transport` / `fail_policy` / `on_schema_change` / `default_risk` 值域非法；启用的 stdio 缺 `command`、启用的 HTTP 缺 `url` → 均抛 `MCPConfigError`。
- 列表字段会自动去空白并丢弃空字符串项。

---

## 4. 启动与发现：从 tools/list 到注册表

`MCPHost.start()` 按配置顺序遍历启用的 server，每个 server 的流程：

```mermaid
flowchart TD
    A["config.servers（enabled=true）"] --> B["client_factory(cfg) 创建 Client"]
    B --> C["client.initialize() 握手"]
    C -- "失败" --> C1{"fail_policy?"}
    C1 -- "fail_fast" --> CX["关闭 client<br/>写 mcp.connect_failed<br/>抛 MCPHostError"]
    C1 -- "skip" --> CS["关闭 client<br/>写 mcp.connect_failed 告警<br/>跳过该 server"]
    C --> D["client.list_tools() 拿全部工具"]
    D -- "失败" --> C1
    D --> E["阶段 1：纯校验（不改状态）<br/>空名丢弃 / include-exclude 过滤<br/>名称映射 + 同 server 内映射冲突检测<br/>schema 规范化与限制<br/>注册表来源冲突检测"]
    E -- "名冲突等致命错误" --> EX["关闭 client，向上抛 MCPHostError<br/>（start 会 aclose 其余已建连接）"]
    E -- "单个工具 schema 非法" --> E1["mcp.tool_rejected 告警<br/>仅跳过该工具，不中断其它工具"]
    E --> F["阶段 2：落地<br/>契约未变 → renew_ttl<br/>新/变化 → 分配版本并注册<br/>schema 变化 → 旧版 retire + 按策略 repin/freeze<br/>新工具 → 按初始/auto_expose 注入 overlay<br/>消失工具 → retire + 移出 overlay"]
    F --> G["登记 _clients / _server_configs<br/>_server_expires_at = now() + ttl_s<br/>写 mcp.server_started"]
```

- **两阶段落地**：阶段 1 只做纯校验（过滤、映射、schema、冲突），任何致命错误在修改注册表前抛出，避免出现「一半注册、一半没注册」的半更新状态；阶段 2 才写 Registry 与 `ToolCatalog` 管理的 overlay。
- `start()` 幂等；`fail_fast` 或注册失败时会 `await aclose()` 关闭所有已建立连接，不泄漏资源；推荐用 `async with MCPHost(...) as host:`。
- `aclose()` 会先取消并等待全部在途刷新任务，再逐个容错关闭 client。
- `FakeMCPClient` 之外，真实 Server 连接由 `client_factory: Callable[[MCPServerConfig], MCPClientProtocol]` 注入；M2 将提供 stdio / streamable_http 的工厂实现。

---

## 5. 命名映射与 schema 规范化

### 5.1 名称映射（`map_tool_name`）

LLM function calling 的 `name` 只允许 `[a-zA-Z0-9_-]` 且最长 64 字符，而 MCP server 的工具名可能含点号、空格、中文或超长。

```text
mcp_<清洗后的 server_id>_<清洗后的 remote_name>
```

- 非法字符逐字替换为 `_`；空片段兜底为 `server` / `tool`。
- 结果超过 64 字符或不匹配 `TOOL_NAME_PATTERN` 时，降级为：
  `mcp_<server 前 16 字符>_<tool 截断>_<sha256(server_id + ":" + remote_name) 前 8 位>`
- 同输入必同输出（确定性）；远端原名完整保留在 `ToolSource.original_name`，调用时用它发 `tools/call`。
- 同一 server 内两个远端名映射到同一本地名 → `MCPHostError`（启动失败）。
- 映射名与本地工具、其它 server、或其它远端工具冲突（`_check_name_conflict` 检查注册表中同名版本的来源）→ `MCPHostError`，并记 `mcp.name_conflict`。

### 5.2 schema 规范化（`normalize_input_schema`）

| 规则 | 说明 |
|---|---|
| 顶层 | 必须是 JSON 对象；`type` 缺省补 `"object"`，显式非 `"object"` 拒绝；`properties` 缺省补 `{}`，非对象拒绝 |
| 上限 | 体积 ≤ 64 KB、嵌套深度 ≤ 32、`properties` 属性总数 ≤ 200（迭代检查，避免深递归） |
| 合法性 | `Draft202012Validator.check_schema()` 校验；非法则 `MCPSchemaError` |
| 语义 | **不篡改 server schema 语义**，尤其不强行补 `additionalProperties: false`（与本地 pydantic 工具不同：本地工具强制 `additionalProperties=false`） |
| 失败处理 | 单个工具 schema 非法只拒绝该工具并告警，不中断同 server 其它工具；若该工具此前存在，会因不在新清单中走「消失」分支被退役 |

### 5.3 指纹与版本号

- `schema_signature(parameters)`：规范化 JSON 的 `sha256`（与 `ToolSchema.signature()` 同算法）。
- `version_from_signature(parameters)`：`s<sha256[:8]>`，符合版本号正则 `^[0-9A-Za-z][0-9A-Za-z._-]{0,31}$`。
  - 同名同 schema → 同版本号（刷新幂等，仅续期）；
  - schema 变化 → 新版本号 → 新版本注册 + 旧版本 `retire(reason="mcp_schema_changed")`；
  - 极少数指纹前缀碰撞（同名同候选版本但不可复用）时退避为 `s<8位>-1`、`-2` …（防御上限 100 次）。

> 这也意味着 MCP 工具的版本号看起来是 `s1a2b3c4d` 这类指纹版本，而不是 `1.0.0`；它们同样受多版本注册键 `(name, version)` 与能力面钉版机制管理。

---

## 6. 注册元数据：来源 / TTL / 校验模式

MCP 工具通过 `build_external_definition()` 构造定义（`schema_mode=SchemaMode.JSON_SCHEMA`），字段来源全部是宿主配置：

| 定义字段 | 取值来源 |
|---|---|
| `schema.name` | `map_tool_name(server_id, remote_name)` |
| `schema.description` | 远端 `description` 去空白；空则 `MCP 工具 <name>（server <id>）`；超过 1000 字符截断加 `...` |
| `schema.parameters` | `normalize_input_schema(input_schema)` |
| `handler` | `MCPToolHandler(name, remote_name, server_id, client)`，`ArgsModel=None` |
| `risk_level` | `cfg.default_risk` |
| `required_permissions` | `cfg.resolved_permissions()`（配置的 `permissions`，否则 `tool.mcp.<id>.call`） |
| `timeout_s` | `cfg.timeout_s` |
| `version` | `version_from_signature(parameters)`（冲突时退避后缀） |
| `tags` | `("mcp", server_id, transport)` |
| `source` | `ToolSource(kind="mcp", server_id, original_name, transport)` |
| `ttl_s` | `cfg.ttl_s` |
| `schema_mode` | `JSON_SCHEMA` |

注册期校验分两层：内核 `ToolRegistry._validate()` 只做来源无关的通用校验（TTL 若非 `None` 必须为正数；外部 schema 必须通过 `check_external_schema()`）；MCP 来源完整性由适配层 `mcp_source.ensure_mcp_source()` 强制（`kind == "mcp"` 且必须同时带 `server_id` 与 `original_name`，不满足抛 `MCPHostError`）。

`registry.describe()`（CLI `/tools` 的展示视图）新增字段：`source`（`{"kind": "mcp", "server_id", "original_name", "transport"}`）、`ttl_s`、`expired`、`schema_mode`。

---

## 7. 能力面 overlay：MCP 工具如何可见

MCP 工具**不写进 `tools/__init__.py` 的 `DEFAULT_PROFILES`**，而是由 `MCPHost` 把暴露关系写入 `ToolCatalog` 的 overlay；`ToolCatalog` 作为能力面单一所有者同时持有「基础能力面 + 各来源 overlay」，并在合并 / 解析时叠加：

```python
catalog = ToolCatalog(registry, base_profiles=DEFAULT_PROFILES)
host = MCPHost(registry, config, client_factory, catalog=catalog)
catalog.add_refresher(host)
merged_profiles = catalog.profiles()          # 或 catalog.merge_profiles(DEFAULT_PROFILES)
validate_assembly(registry, profiles=merged_profiles, tenants=DEFAULT_TENANTS)
```

规则：

- overlay 结构：`profile 名 -> {映射工具名: 版本}`，由 `ToolCatalog` 深拷贝持有，`catalog.overlays` 返回快照拷贝；
- 首次发现（`initial=True`）的新工具：按 `cfg.expose_to_profiles` 调用 `catalog.pin(profile, mapped, version)`；
- 运行期刷新出现的新工具：仅当 `cfg.auto_expose_new_tools=True` 才注入，否则记 `mcp.new_tool_unexposed`（**默认不自动扩张能力面**）；
- 远端消失的工具：旧版本退役（`reason="mcp_tool_removed"`），并经 `catalog.unpin(mapped, version=old.version)` 从所有 overlay 移除；
- `ToolCatalog.merge_profiles()` 不修改入参 `base_profiles`；overlay 指向不存在的能力面 → `ToolCatalogError`；同名工具同时被基础 profile 与 overlay 钉不同版本 → `ToolCatalogError`；
- 未暴露给当前 profile 的工具：**快照中不可见**，即使模型硬调也只会得到 `TOOL_NOT_AVAILABLE`。

> 注意：`AgentLoop` 注入同一 `catalog` 时，每轮通过 `catalog.profile(self.profile.name)` 动态解析能力面，`repin` 更新 overlay 后下一轮立即看到新钉版，无需替换 `loop.profile`。若只向 `AgentLoop` 传 `tool_refresher=host` 而未注入 `catalog`，循环仍持有装配时的静态 `CapabilityProfile`，需由调用方重新调用 `catalog.profiles()` 并替换 `loop.profile`。

---

## 8. TTL 与刷新：快照前 ensure_fresh

### 8.1 两处时间状态（共用 `registry.now()` 时钟，默认 `time.monotonic`）

| 层级 | 位置 | 到期后的效果 |
|---|---|---|
| server 级 | `MCPHost._server_expires_at[server_id]` | 到期后 `ensure_fresh()` 才去 `list_tools()`；未到期零开销返回 |
| 工具版本级 | `RegisteredTool.expires_at`（`registered_at + ttl_s`） | 到期后 `build_snapshot()` 跳过该版本（`skipped["expired"]`）；旧快照调用返回 `TOOL_EXPIRED` |

`ttl_s=None`（本地工具默认）表示永不过期；MCP 工具的 `ttl_s` 必为正数。

### 8.2 刷新流程

```mermaid
sequenceDiagram
    participant AG as AgentLoop（每轮）
    participant HOST as MCPHost
    participant CL as Client
    participant RG as ToolRegistry

    AG->>HOST: await ensure_fresh()
    alt 无到期的 server
        HOST-->>AG: 直接返回（零开销）
    else server 级 TTL 到期
        HOST->>HOST: 单飞：复用已有在途刷新任务
        HOST->>CL: list_tools()
        alt list_tools 失败
            CL-->>HOST: 异常
            HOST->>HOST: 记 mcp.refresh_failed，不续期（下轮重试）
        else 成功
            HOST->>RG: 增量应用工具清单
            HOST->>RG: 契约未变 → renew_ttl()
            HOST->>RG: schema 变化 → 注册新版本 + retire 旧版本
            HOST->>HOST: 更新 _server_expires_at；按 on_schema_change repin/freeze
            HOST->>HOST: 记 mcp.refreshed
        end
        HOST-->>AG: 不抛业务异常
    end
    AG->>RG: build_snapshot(profile, ctx)
    Note over RG: 过期 / 退役版本被跳过<br/>续期或新钉版版本进入本轮快照
```

### 8.3 刷新语义要点

| 事件 | 处理 |
|---|---|
| 契约未变（同名同签名，版本可复用且未退役） | `registry.renew_ttl(name, version, ttl_s)`，不新增版本、不改快照内容 |
| schema 变化 | 新版本注册（新指纹版本号）+ 旧版本 `retire("mcp_schema_changed")` |
| `on_schema_change="repin"` | overlay 中指向旧版本的钉版改为新版本（告警事件 `mcp.tool_repinned`） |
| `on_schema_change="freeze"` | overlay 保持旧钉版（记 `mcp.tool_frozen` 告警）；旧版已退役，新快照中该工具不可见，直到运维调整配置或下一次接管道 |
| 新旧工具增删 | 新工具按 `initial` / `auto_expose_new_tools` 决定是否暴露；消失工具退役并移出 overlay |
| 刷新失败（`list_tools` 异常，或应用到注册表时冲突） | 记 `mcp.refresh_failed` / `mcp.refresh_apply_failed`；**不续期** → 工具保持过期（快照不可见），下轮 `ensure_fresh` 继续重试；不向 Agent 循环抛异常 |
| 并发调用 `ensure_fresh` | 同一 server 单飞（`_refresh_tasks`），并发调用复用同一任务，`list_tools` 只调用一次 |
| 未启动 / 已关闭 | `ensure_fresh()` 安全返回 |
| 旧快照调用已过期版本 | Runtime 第 4.5 步返回 `TOOL_EXPIRED`（`retryable=True`，`stage="ttl"`），而不是静默使用过期契约 |

`AgentLoop` 的接入方式：构造时传入 `catalog=catalog`（推荐：`ToolCatalog` 同时承担刷新协调与能力面动态解析），或传 `tool_refresher=host`（仅刷新，满足 `tool_runtime.sources.ToolRefresher` 协议：`async ensure_fresh()`）；每轮循环在 `build_snapshot` 之前调用。未传（本地工具场景）则行为与之前完全一致。

---

## 9. 执行：统一经过 Runtime

MCP 工具调用没有专用执行通道，完全复用现有流水线（12 步 + 4.5 TTL 兜底，详见 [tool-lifecycle.md](tool-lifecycle.md)）：

```text
LLM tool_call（本地名 mcp_demo_echo）
  → Runtime 0~3：快照绑定 → 钉版 → 启停
  → Runtime 4：版本退役检查
  → Runtime 4.5：TTL 到期检查（TOOL_EXPIRED）
  → Runtime 5：快照一致性（snapshot_id / 版本 / signature）
  → Runtime 6：schema_mode == JSON_SCHEMA → validate_external_arguments(parameters, arguments_json)
  → Runtime 7~8：权限 / 风险审批（来自宿主配置）
  → Runtime 9：asyncio.wait_for(MCPToolHandler.handle(args, ctx), timeout_s)
        └→ client.call_tool(remote_name, args)   # 用 ToolSource.original_name，不是本地映射名
  → Runtime 10~11：结果归一化 / 截断 / tool.call 日志 / ToolResultMessage
```

- 第 6 步：MCP 工具按外部 JSON Schema 校验，错误结构与本地 pydantic 路径同构（`INVALID_ARGUMENTS` + `details.reason` ∈ `malformed_json` / `arguments_not_object` / `schema_validation_failed`，`details.errors[]` 含 `path` / `type` / `message` / `input_preview`；`required` 错误会把缺失字段名提到 `path`）。
- 参数通过校验后以原始 JSON 对象转发给远端（不注入默认值、不改写类型）；是否存在 `additionalProperties` 限制完全由远端 schema 决定。
- 返回给模型的 `content` 为 `{"content": [...], "structured"?: ...}`；`tool.call` 日志额外记录 `source_kind` 与 `server_id`（`server_id` 仅在来源为 MCP 时有值）。

---

## 10. 错误映射与结果归一化

### 10.1 异常 → 结构化错误

| 触发 | Runtime 错误码 | `details`（回喂模型） | `retryable` | `internal_details` / 日志 |
|---|---|---|---|---|
| 客户端抛 `MCPInvalidParamsError`（JSON-RPC -32602） | `INVALID_ARGUMENTS` | `tool`、`reason="mcp_invalid_params"` | `true` | `server_id`、`remote_name`、`reason`、`error`（异常原文前 200 字符） |
| 客户端抛 `MCPConnectionError` | `HANDLER_ERROR` | `tool`、`reason="mcp_unavailable"` | `false` | 同上，`reason="mcp_connection_lost"` |
| 客户端抛其它 `MCPClientError`（如 `MCPProtocolError`） | `HANDLER_ERROR` | `tool`、`reason="mcp_protocol_error"` | `false` | `server_id`、`remote_name`、`error` |
| 远端返回 `is_error=True` | `BUSINESS_ERROR` | `tool`、`reason="mcp_tool_error"`、`message`（文本块优先，截断到 500 字符） | `false` | `server_id`、`remote_name` |
| Handler 返回不可 JSON 序列化结构 | `HANDLER_ERROR` | `tool`、`exception_type`（Runtime 第 10 步统一处理） | `false` | 堆栈只进日志 |
| 调用超过 `timeout_s`（或本轮预算耗尽） | `TIMEOUT` | `tool`、`timeout_s` / `remaining_s` | `true` | — |

约定：异常原文绝不直接回喂模型；`CancelledError` 不捕获、继续向上传播。

### 10.2 结果归一化

`MCPCallResult` → Runtime 可序列化对象：

```json
{
  "content": [
    {"type": "text", "text": "..."},
    {"type": "image", "mimeType": "image/png", "size": 12345, "omitted": true}
  ],
  "structured": { "...": "仅当远端返回 structuredContent 时出现" }
}
```

- `text` 块保留 `text`；`image` / `audio` 块**丢弃 base64 数据**，只保留 `type`、`mimeType`（如有）、`size` 与 `omitted: true`，避免吃光上下文或回喂敏感二进制；其它块经 `jsonable` 降级为纯 JSON。
- 整体结果仍受 `ToolRuntime.max_result_chars`（默认 4000，`MAX_RESULT_CHARS`）截断并标记 `truncated`。

---

## 11. 日志事件

JSON Lines 日志（`logs/agent.log`）中与 MCP 相关的事件：

| 事件 | 级别 | 关键字段 | 含义 |
|---|---|---|---|
| `mcp.server_started` | INFO | `server_id`、`transport`、`tools`、`ttl_s` | 某 server 启动成功并完成注册 |
| `mcp.connect_failed` | ERROR（fail_fast）/ WARNING（skip） | `server_id`、`fail_policy`、`error_type`、`error` | 初始化或 `tools/list` 失败 |
| `mcp.tools_filtered` | INFO | `server_id`、`filtered`、`filtered_count` | 被白名单/黑名单过滤掉的远端工具 |
| `mcp.tool_rejected` | WARNING | `server_id`、`tool` / `remote_name`、`reason` | 空名或 schema 非法被拒绝的工具 |
| `mcp.name_conflict` | ERROR | `server_id`、`tool`、`reason` | 映射后名称与其它来源冲突 |
| `mcp.tool_registered` | INFO | `server_id`、`tool`、`remote_name`、`version`、`risk`、`ttl_s` | 新版本注册 |
| `mcp.tool_exposed` / `mcp.new_tool_unexposed` | INFO | `server_id`、`tool`、`version`、`profile` | 运行时新工具是否注入 overlay |
| `mcp.tool_repinned` | WARNING | `server_id`、`tool`、`profile`、`old_version`、`new_version` | schema 变化且 `on_schema_change=repin` |
| `mcp.tool_frozen` | WARNING | `server_id`、`tool`、`old_version`、`new_version`、`profiles` | schema 变化但策略为 `freeze` |
| `mcp.tool_unexposed` / `mcp.tool_removed` | INFO / WARNING | `server_id`、`tool`、`version`、`profile` | 远端消失，从 overlay 移除并退役 |
| `mcp.refreshed` | INFO | `server_id`、`tools`、`ttl_s` | 刷新成功并续期 server 级 TTL |
| `mcp.refresh_failed` | WARNING | `server_id`、`error_type`、`error` | 刷新 `list_tools` 失败（不续期） |
| `mcp.refresh_apply_failed` | ERROR | `server_id`、`error_type`、`error` | 刷新结果应用失败（不续期） |

Registry / Runtime 侧的配套事件：`tool.register`（新增 `source_kind`、`server_id`、`ttl_s`）、`tool.ttl_renew`、`tool.retire`（MCP 场景 `reason` 为 `mcp_schema_changed` / `mcp_tool_removed`）、`snapshot.build`（`skipped.expired`）、`tool.call`（新增 `source_kind`、`server_id`）。

---

## 12. 安全边界清单

| 风险 | 防线 |
|---|---|
| 远端工具膨胀能力面 | `include_tools` 默认空 = 全部拒绝；`exclude_tools` 优先；未暴露工具不在快照中，硬调返回 `TOOL_NOT_AVAILABLE` |
| 远端自报低风险/宽松权限 | 风险、权限、超时、TTL 一律取宿主配置 `default_risk` / `permissions` / `timeout_s` / `ttl_s`；默认权限点为独立命名空间 `tool.mcp.<id>.call` |
| 工具名污染（点号/超长/中文/伪造本地名） | 统一映射为 `mcp_<server>_<tool>` 并清洗；同 server 映射冲突、跨来源名冲突均启动失败 |
| 恶意/畸形 `inputSchema` | 顶层必须 object；体积/深度/属性数上限；Draft 2020-12 校验；单个坏工具只拒绝自身 |
| 超长描述 / 超长错误文本 / 二进制结果 | 描述截断到 1000 字符；远端错误文本截断到 500 字符；图片/音频丢弃 base64；整体结果受 `max_result_chars` 截断 |
| 凭据落盘 | 配置只存环境变量名（`env_allowlist`、`headers_env`），不存值；异常原文只进 `internal_details` 与日志 |
| 过期契约被静默使用 | 快照跳过 `expired`；旧快照调用返回 `TOOL_EXPIRED`；刷新失败不续期，下轮重试 |
| 契约热更新破坏钉版语义 | schema 变化强制新版本注册 + 旧版退役；是否重钉版由显式策略 `on_schema_change` 决定，默认 `freeze` |
| 刷新慢阻塞对话 | 单飞刷新；`list_tools` 失败不抛异常；未到期 server 零开销跳过 |
| 不可信工具绕过 Runtime | MCP 工具与本地工具共用 Registry → Snapshot → Runtime 唯一通道，`MCPToolHandler.handle` 只被 Runtime 调用 |

---

## 13. 装配示例（FakeMCPClient）

M2 的 `main.py` 会按同样的顺序装配；在接入之前，可直接用 `FakeMCPClient` 在代码里跑通：

```python
import asyncio

from agent.loop import AgentLoop
from mcp_source import FakeMCPClient, MCPHost, MCPToolInfo, load_mcp_config
from tool_runtime.capability import CapabilityProfile
from tool_runtime.catalog import ToolCatalog
from tool_runtime.registry import ToolRegistry


async def main() -> None:
    config = load_mcp_config("mcp_config.json")
    registry = ToolRegistry(clock=lambda: 0.0)  # 测试中可用假时钟驱动 TTL
    clients = {
        cfg.id: FakeMCPClient(
            server_id=cfg.id,
            tools=[
                MCPToolInfo(
                    name="echo",
                    description="回声工具",
                    input_schema={
                        "type": "object",
                        "properties": {"text": {"type": "string"}},
                        "required": ["text"],
                    },
                )
            ],
        )
        for cfg in config.servers
        if cfg.enabled
    }
    catalog = ToolCatalog(registry, base_profiles={"ops": CapabilityProfile(name="ops", tools={})})
    host = MCPHost(registry, config, lambda cfg: clients[cfg.id], catalog=catalog)
    catalog.add_refresher(host)

    async with host:
        profiles = catalog.profiles()
        # 之后把 profiles["ops"]（或 catalog 本身）传给 AgentLoop(profile=..., catalog=catalog)
        # 每轮 run() 会先 await catalog.ensure_fresh()，再动态解析能力面并 build_snapshot
        print(profiles["ops"].tools)  # {"mcp_demo_echo": "s<8位指纹>"}
        print([row["source"] for row in registry.describe()])


asyncio.run(main())
```

要点：

- `catalog` 实现 `tool_runtime.sources.ToolRefresher`（`runtime_checkable`），`MCPHost` 结构化满足 `ToolSourceProvider` / `ToolRefresher`；`AgentLoop(catalog=catalog)` 同时获得刷新协调与能力面动态解析（`repin` 即时生效），仅传 `tool_refresher=host` 时只做刷新。
- `registry` 的时钟可通过 `clock` 注入，测试用可推进的假时钟验证 TTL 过期、续期与刷新；Host 与 Registry 共用 `registry.now()`，保证两边时间判断一致。
- 完整可运行示例见测试：`tests/test_mcp_agent.py`（AgentLoop 闭环）、`tests/test_mcp_refresh.py`（刷新生命周期）。

---

## 14. 测试索引

```powershell
python -m pytest -q      # 172 passed（本地工具 79 + MCP/来源编排 93）
```

| 文件 | 覆盖点 |
|---|---|
| `tests/test_ttl.py` | 契约层 TTL / 来源：外部定义不强制 `additionalProperties=false`、本地 pydantic 仍强制、非法 schema / 非正 TTL 被拒、来源无关校验（内核允许缺 `server_id`/`original_name` 的外部来源，完整性由适配层负责）、`validate_external_arguments` 各错误路径、到期隐藏与旧快照 `TOOL_EXPIRED`、`renew_ttl` 恢复与错误、`ttl=None` 不过期、`public_tools` 不泄露 source/ttl 元数据 |
| `tests/test_mcp_config.py` | 缺文件/`None` 返回空配置；完整字段解析；22 组非法配置全部 `MCPConfigError`；`include_tools` 默认拒绝 / 通配 / exclude 优先；默认与自定义权限点 |
| `tests/test_mcp_naming_schema.py` | 名称映射（清洗、超长哈希、长 server id、空名）；schema 规范化（补默认、保留语义、深拷贝、非法形状/超限拒绝）；指纹与版本号稳定性 |
| `tests/test_mcp_host.py` | 启动注册与元数据校验（source/ttl/risk/permissions/timeout/overlay/describe）；默认拒绝与 include/exclude；坏 schema 只拒单工具；本地/跨 server/同 server 冲突抛错并关闭连接；`fail_fast` 与 `skip`；`enabled=false` 不连接；未暴露工具不可见且硬调 `TOOL_NOT_AVAILABLE`；`catalog.merge_profiles` 合并且不改入参、未知 profile / 钉版冲突报错；`ensure_mcp_source` 拒绝不完整 MCP 元数据；异步上下文、`start` 幂等、未启动 `ensure_fresh` 安全 |
| `tests/test_mcp_execution.py` | 经 Runtime 端到端执行；`public_tools` 无元数据；外部 schema 校验失败不调用远端、额外字段按 schema 放行；默认/撤权/自定义权限；HIGH 风险审批；三类客户端异常映射且不泄露异常原文；`isError` → `BUSINESS_ERROR` 与 600 字符截断；图片/音频丢弃 base64；超时 → `TIMEOUT`；`max_result_chars` 截断 |
| `tests/test_mcp_refresh.py` | 到期隐藏 + 旧快照 `TOOL_EXPIRED` + 刷新续期；未到期空操作；`freeze`（新版注册、旧版退役、不动 overlay）；`repin`（overlay 切新版、新快照生效、旧快照 `TOOL_RETIRED`）；远端移除工具退役并移出 overlay；运行期新工具默认不暴露、`auto_expose_new_tools` 自动暴露；刷新失败不续期并可重试恢复；应用冲突不半更新；并发 `ensure_fresh` 单飞 |
| `tests/test_mcp_agent.py` | AgentLoop 闭环端到端；每轮先刷新再建快照；过期后下一轮自动恢复；无 refresher 时过期隐藏；自定义 `ToolRefresher` 每轮调用；刷新失败不打断循环；注入 `catalog` 后动态解析能力面（`repin` 无需替换 `loop.profile`） |
| `tests/test_catalog.py` | `ToolCatalog` overlay `pin`/`unpin`/`repin` 与深拷贝；能力面合并与未知 profile / 钉版冲突；刷新协调去重与失败隔离；`aclose` 仅关闭可关闭刷新器且隔离失败；版本复用 / 分配 / 退役；`ToolCatalog` 与 `MCPHost` 协议契约 |

---

## 15. 后续路线：M2 / M3

以下内容**尚未实现**，仅作接口与范围说明（实现时本文档会同步更新）：

- **M2：真实传输适配器 + CLI 装配**
  - 基于官方 MCP SDK 或 stdlib 实现 `MCPClientProtocol` 的 stdio 与 streamable_http 客户端（使用 `command` / `args` / `env_allowlist` / `url` / `headers_env` / `connect_timeout_s`），处理分页 `tools/list` 与 JSON-RPC 错误到 `MCPInvalidParamsError` / `MCPConnectionError` / `MCPProtocolError` 的映射。
  - `main.py` 接入单一事件循环生命周期：`load_mcp_config` → `MCPHost.start()` → `catalog = ToolCatalog(registry, base_profiles=DEFAULT_PROFILES)` → `MCPHost(..., catalog=catalog)` → `catalog.add_refresher(host)` → `catalog.profiles()` → `validate_assembly(..., profiles=merged)` → 注入 `AgentLoop(catalog=catalog)`；退出时 `catalog.aclose()`（或 `host.aclose()`）；REPL 改为在同一事件循环内运行，避免每次 `asyncio.run` 销毁连接。
  - 增加 CLI 选项（如 `--mcp-config`）与启动横幅/`/tools` 对 `source`/`ttl`/`expired` 的展示。
- **M3：运行期动态能力面刷新（部分已落地）**
  - 已落地：`AgentLoop(catalog=catalog)` 每轮通过 `catalog.profile(name)` 动态解析能力面，`repin` 无需替换 `loop.profile` 即时可见。
  - 待完成：`repin` 后同步租户策略与 `ctx.profile_name`；可选：按 profile / 租户的灰度钉版与刷新指标。
