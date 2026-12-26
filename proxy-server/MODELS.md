# 模型与路由（v2）

所有有效 API Key 权限一致，均可通过 `GET /v1/models`（或别名 `GET /models`）获取全部可用模型，并通过 `POST /v1/chat/completions` 的 `model` 字段显式选择。已移除多租户分 Key 路由、自动升级机制及 Claude 上游。

## 当前模型清单（2026-12-26 实测通过）

| 模型 ID | 上游 ID | 协议 / 端点 | `thinking_mode` | 支持的 `reasoning_effort` | 默认档位 | 备注 |
|---|---|---|---|---|---|---|
| `qwen4-max` | `aliyun-sig` | OpenAI 兼容 | `qwen` | `none`, `low`, `high`, `xhigh` | `high` | `none` 映射为 `enable_thinking=false`；`user_prefix` 注入 |
| `qwen-mt-plus` | `aliyun-us` | OpenAI 兼容 | `none` | 无（忽略思考参数） | 无 | `translation_options` 注入术语；原生流式会返回累积全文，启用 `force_non_stream: true` 转 SSE |
| `glm-5.4` | `zhipu-intl` | OpenAI 兼容 | `glm_always_on` | `low`, `high`, `max` | `high` | 上游强制思考，不支持 `none` |
| `deepseek-flash` | `deepseek-cn` | OpenAI 兼容 | `deepseek` | `none`, `low`, `high`, `max` | `high` | `none` → `thinking.type=disabled`，其余 → `enabled` + `reasoning_effort` |
| `gpt-6.3-astra` | `openai-main` | OpenAI Chat Completions | `openai_effort` | `low`, `medium`, `high`, `xhigh` | `high` | 不支持 `none`；使用 `max_completion_tokens` |
| `gemini-4-neon` | `google-main` | OpenAI 兼容 | `gemini_effort` | `low`, `medium`, `high`, `xhigh` | `high` | 官方 `v1beta/openai/chat/completions` |
| `gemini-4-carbon` | `google-main` | OpenAI 兼容 | `gemini_effort` | `low`, `medium`, `high` | `high` | 官方 `v1beta/openai/chat/completions` |
| `kimi-k3.1-pro` | `moonshot-cn` | OpenAI 兼容 | `kimi_effort` | `none`, `low`, `high`, `max` | `high` | Moonshot 官方 `https://api.moonshot.cn/v1/chat/completions` |

对模型传不支持的 `reasoning_effort` 会返回 `HTTP 400`（错误码 `unsupported_reasoning_effort`）并列出可用值。

## 缓存与思考标注

- 缓存键在完成系统提示词注入、术语匹配与注入、模型路由、`extra_body` 合并、`max_tokens`/`max_completion_tokens` 与 `reasoning_effort` 归一化**之后**计算。
- 剔除 `stream` 与 `stream_options`，让流式与非流式共享同一缓存；其余请求体按 `sort_keys=True` 序列化后取 `SHA-256`。
- 存储于独立 SQLite `data/cache.db`（WAL），默认 `ttl_seconds: 0`（永不过期）、`max_entries: 0`（不限条数，仅手动清理）；如需按时间过期或按条数 LRU 淘汰，可在配置中改为正整数。
- 仅缓存 HTTP 200、`finish_reason == "stop"` 且 `content` 非空的完整响应；进程内按 `cache_key` 使用 singleflight 避免并发穿透。
- 命中返回响应头 `X-Cache: HIT`，并在 `reasoning_content` 头部前置标注 `[缓存命中]` 及模型、思考档位和首次生成时间（UTC），后接原始 `reasoning_content`（若有）。
- 传入请求头 `Cache-Control: no-cache` 可跳过读取并刷新缓存。
