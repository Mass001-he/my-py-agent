---
kind: external_dependency
name: DeepSeek LLM（OpenAI 兼容 API）
slug: deepseek
category: external_dependency
category_hints:
    - vendor_identity
    - client_constraint
scope:
    - '**'
---

### 身份与角色
- DeepSeek 是本项目唯一的 LLM 提供方，通过 OpenAI 兼容的 chat.completions 接口调用。
- 凭据与端点全部来自 `.env`：`DEEPSEEK_API_KEY`、`DEEPSEEK_BASE_URL`、`DEEPSEEK_MODEL`（示例值为 `deepseek-v4-flash`），由 `app/config.py` 读取并校验，缺 key 且非 `--offline` 时明确报错退出，绝不打印 key 值。

### 集成点
- 主程序只消费 `DEEPSEEK_*` 环境变量，忽略 `LLM_PROVIDER`（该字段当前为 `minimax-cn`，启动时会打印提示）。

### 稳定约束
- **function.name 限制**：DeepSeek 强制 `function.name` 仅允许 `[a-zA-Z-a-zA-Z0-9_-]`，因此工具名必须去掉点号（如 `weather_get_weather` / `db_query`），注册期即做正则校验，避免线上 400。这一点已在联调中踩坑并修复。
- 模型/base_url 全从 env 注入，不硬编码；`--offline` 走 `llm/fake.py` 完全绕过网络。

verify exact API/params against official docs.