---
kind: external_dependency
name: OpenAI Python SDK（用于 DeepSeek 兼容调用）
slug: openai-sdk
category: external_dependency
category_hints:
    - sdk_real_api
    - framework_behavior
scope:
    - '**'
---

### 身份与角色
- `openai>=1.40` 是 requirements.txt 中声明的唯一第三方运行时依赖，被 `llm/deepseek.py` 用作 DeepSeek 的 OpenAI 兼容客户端。

### 集成方式
- 通过 `base_url` 指向 DeepSeek 的 OpenAI 兼容端点（`DEEPSEEK_BASE_URL`），`api_key` 取自 `DEEPSEEK_API_KEY`，`model` 取自 `DEEPSEEK_MODEL`。

### 稳定约束
- 适配器要求下一轮 `assistant.tool_calls` 与 `role=tool` 的 `tool_call_id` 严格配对，缺一就会触发 400，因此 `llm/adapter.py` 必须原样保留 `id → tool_call_id` 映射。
- 由于实际后端是 DeepSeek，其 function name 正则限制同样适用（见 DeepSeek 卡片）。

verify exact API/params against official docs.