# 模型与路由（v2）

所有有效 API Key 权限一致，均可通过 `GET /v1/models`（或别名 `GET /models`）获取全部可用模型，并通过 `POST /v1/chat/completions` 的 `model` 字段显式选择。已移除多租户分 Key 路由、自动升级机制及 Claude 上游。

## 当前模型清单（2026-12-26 实测通过）

| 模型 ID | 上游 ID | 协议 / 端点 | `thinking_mode` | 支持的 `reasoning_effort` | 默认档位 | 备注 |
|---|---|---|---|---|---|---|
| `qwen4-max` | `aliyun-sig` | OpenAI 兼容 | `qwen` | `none`, `low`, `high`, `xhigh` | `high` | `none` 映射为 `enable_thinking=false`；`user_prefix` 注入 |
| `qwen-mt-plus` | `aliyun-us` | OpenAI 兼容 | `none` | 无（忽略思考参数） | 无 | `translation_options` 注入术语；原生流式会返回累积全文，启用 `force_non_stream: true` 转 SSE |
| `glm-5.4` | `zhipu-intl` | OpenAI 兼容 | `glm_always_on` | `low`, `high`, `max` | `high` | 上游强制思考，不支持 `none` |
| `deepseek-flash` | `deepseek-cn` | OpenAI 兼容 | `deepseek` | `none`, `low`, `high`, `max` | `high` | `none` → `thinking.type=disabled`，其余 → `enabled` + `reasoning_effort` |
| `gpt-6.3-astra` | `openai-main` | OpenAI Chat Completions | `openai_effort` | `low`, `medium`, `high`, `xhigh` | `high` | 不支持 `none`；使用 `max_completion_tokens`；启用 `thinking_heartbeat: true`（等待首字期间每秒发送 `.` 心跳，不写入缓存） |
| `gemini-4-neon` | `google-main` | OpenAI 兼容 | `gemini_effort` | `low`, `medium`, `high`, `xhigh` | `medium` | 官方 `v1beta/openai/chat/completions`；启用 `include_thoughts: true`，`<thought>` 剥离至 `reasoning_content` |
| `gemini-4-carbon` | `google-main` | OpenAI 兼容 | `gemini_effort` | `low`, `medium`, `high` | `low` | 官方 `v1beta/openai/chat/completions`；启用 `include_thoughts: true`，`<thought>` 剥离至 `reasoning_content` |
| `kimi-k3.1-pro` | `moonshot-cn` | OpenAI 兼容 | `kimi_effort` | `none`, `low`, `high`, `max` | `high` | Moonshot 官方 `https://api.moonshot.cn/v1/chat/completions` |

对模型传不支持的 `reasoning_effort` 会返回 `HTTP 400`（错误码 `unsupported_reasoning_effort`）并列出可用值。

## 离线剧情译稿

`kind: draft_lookup` 的虚拟模型 `starsector-story-draft` 与默认 `kind: upstream` 的模型一同出现在 `/v1/models`。在原始 `system` 消息中用 `The text is from the file "..."` 和 `The text's key is "..."` 标识文件与键，唯一一条 `user` 消息为完整原文。`allowed_files` 中的相对路径可用无歧义的短文件名请求，完整路径必须精确匹配。键和原文保留大小写、空白、换行及转义。

- `draft_file` 相对于配置目录，指向只读挂载目录内的单个 UTF-8 JSON。按 [fossic-drafts-v1 契约](https://github.com/jnxyp/fossic-ai-proxy/issues/6) 配置 `project_id` 和 `game_version`。`release_id` 使用不含空格的可打印 ASCII 标识。请求时检测修改时间与大小，整包校验成功才切换索引，坏包沿用上次有效版本。
- 命中时 `content` 只含译稿，`[译稿命中]` 头部注明批次，正文按 `review_info` 展示所属剧情、前情线索和非空审校说明。查表不使用缓存和强刷，`X-Cache: DISABLED`，`X-Draft-Source: HIT`，`X-Draft-Release` 返回批次。`usage.db` 的 `draft_result` 区分结果，查表记零 token。
- 元信息缺失或有歧义返回 400，无有效包返回 503（`UNAVAILABLE`），未收录返回 404（`MISS`），原文不符返回 409（`STALE`）。流式请求也在开启 SSE 前返回结构化错误。`fallback_on_miss` 与 `fallback_on_stale` 默认关闭。
- 范围外有效请求转给 `fallback_model`，目标必须为已配置的真实模型；未配置目标时返回 404。转发沿用目标的注入、思考参数、缓存和用量统计，`X-Draft-Source: FALLBACK`，在缓存状态标签后插入 `超出离线剧情译稿范围，`。该提示不进入共享缓存。

## 防滥用校验

所有错误均以 OpenAI 格式返回（`{"error": {"message", "type", "code"}}`）：

| 错误码 | 状态码 | 触发条件 |
|---|---|---|
| `invalid_api_key` | 401 | 缺少或无效的 Bearer Key |
| `referer_not_allowed` | 403 | Referer 不在 `limits.allowed_referers` 前缀列表 |
| `too_many_messages` | 400 | `role=user` 消息数超过 `limits.max_user_messages` |
| `request_too_long` | 400 | 所有消息文本总长超过 `limits.max_chars` |
| `unsupported_content_type` | 400 | 消息 `content` 非纯文本字符串（拦截数组/多模态绕过） |
| `invalid_max_tokens` | 400 | `max_tokens` / `max_completion_tokens` 非正整数 |
| `max_tokens_exceeded` | 400 | 请求输出上限超过模型配置的 `default_max_tokens`（当前通用模型均为 `16384`） |
| `unsupported_parameter` | 400 | 传入 `n != 1`，或传入 `tools`、`functions`、`tool_choice`、`function_call` |

## 缓存与思考标注

- 缓存键在完成系统提示词注入、术语匹配与注入、模型路由、`extra_body` 合并、`max_tokens`/`max_completion_tokens` 与 `reasoning_effort` 归一化**之后**计算。
- 剔除 `stream` 与 `stream_options`，让流式与非流式共享同一缓存；其余请求体按 `sort_keys=True` 序列化后取 `SHA-256`。
- 存储于独立 SQLite `data/cache.db`（WAL），默认 `ttl_seconds: 0`（永不过期）、`max_entries: 0`（不限条数，仅手动清理）；如需按时间过期或按条数 LRU 淘汰，可在配置中改为正整数。
- 仅缓存 HTTP 200、`finish_reason == "stop"` 且 `content` 非空的完整响应；进程内按 `cache_key` 使用 singleflight 避免并发穿透。
- 强制重译机制：同一来源 IP（取 `X-Forwarded-For` 首值或客户端 IP）在上一条请求返回后 `force_refresh_window_seconds`（默认 `120` 秒，设为 `0` 可关闭）内再次请求相同 `cache_key`，跳过缓存重新调用上游并在成功完成后覆盖更新缓存。
- JSON、SSE 和缓存回放均用 `\n\n---\n\n` 分隔元信息与正文。无法显示思考过程的模型在分割线下显示 `(本模型不支持显示思考过程)`。等待心跳 `.` 与后续正文分段，头部、心跳和提示均不写入缓存。
- 真实模型无论是否命中缓存，均在 `reasoning_content` 头部显著说明缓存状态，并配合 `X-Cache` 响应头返回：`[缓存命中]`（`HIT`）、`[缓存未命中]`（`MISS`）、`[强制重译]`（`REFRESH`）、`[跳过缓存]`（`BYPASS`，客户端传 `Cache-Control: no-cache`）或 `[缓存未启用]`（`DISABLED`）。
