# fossic-ai-proxy（proxy-server）

统一 OpenAI 风格翻译 API 代理，所有上游均为 OpenAI Chat Completions 兼容协议。

## 接口

| 路径 | 方法 | 说明 |
|---|---|---|
| `/healthz` | `GET` | 健康检查（免鉴权） |
| `/v1/models`、`/models` | `GET`、`OPTIONS` | 返回全部可用模型列表（需 Bearer Key，所有有效 Key 返回一致） |
| `/v1/chat/completions` | `POST`、`OPTIONS` | 统一对话/翻译入口，按 `model` 选择模型，支持流式与非流式 |

错误响应统一遵循 OpenAI 格式：`{"error": {"message": "...", "type": "...", "code": "..."}}`。

## 核心配置（`config.yaml`）

完整示例见 [config.yaml.example](config.yaml.example)；模型、思考参数与缓存规则见 [MODELS.md](MODELS.md)。

- **`upstreams`**：上游 `id`、`url`、`api_key`、`available_models`。
- **`models`**：对外暴露的模型列表。`kind: draft_lookup` 使用只读译稿包与可选的回退模型，详见 [离线剧情译稿](MODELS.md#离线剧情译稿)。默认 `kind: upstream`，含 `upstream_id`、`upstream_model`、`owned_by`、`system_prompt_file`、`system_prompt_position`、`glossary_file`、`virtual_glossary_file`、`thinking_mode`、`allowed_reasoning_efforts`、`default_reasoning_effort`、`max_tokens_field`、`default_max_tokens`、`extra_body`。
- **`api_keys`**：多把客户端 Key（`name` 与 `key` 均须唯一），仅用于鉴权与统计，不区分模型权限。
- **`limits`**：全局 `max_user_messages`、`max_chars`、`cors_origins`、`allowed_referers`。
- **`cache`**：`enabled`、`db_path`（默认 `data/cache.db`）、`ttl_seconds`（默认 `0`，永不过期）、`max_entries`（默认 `0`，不限条数，仅手动清理）。
- **`log_level`**：推荐生产使用 `info`，避免将正文写入容器日志。

## 术语注入

在线模型的 `glossary_file: starsector-terms.json` 指定人工表，可搭配 `virtual_glossary_file: starsector-entities.json`。文件名相对配置目录下的 `glossary/`。各层独立按修改时间热加载；缺少实体表时只用人工表，解析或校验失败时继续使用该层上次有效索引。离线译稿命中时不经过在线注入。

只检索用户原文，按 `(?<!\w)…(?!\w)` 匹配完整名称，起点相同取最长。单词船级、战机和武器区分大小写，紧邻 `-class` 或 ` class` 时放宽；其他实体忽略大小写。人工主词和变体优先，同名不重复注入；船级译法不同且有明确 class 后缀时并列提示。实体附类型及适用范围，随提示词进入缓存键。

## 用量统计（`data/usage.db`）

自动创建并向后兼容迁移既有表结构。常用字段：`ts`（UTC）、`key_name`、`key_hint`、`model`、`stream`、`input_chars`、`output_chars`、`elapsed_ms`、`status`、`cache_hit`、`reasoning_effort`、`prompt_tokens`、`completion_tokens`。

```sql
SELECT key_name, model, cache_hit, COUNT(*) AS reqs, SUM(input_chars) AS in_chars
FROM requests
GROUP BY key_name, model, cache_hit
ORDER BY key_name, model;
```

## 测试

在 `proxy-server/` 目录执行：

```bash
python -X utf8 -m pytest -q
```
