# fossic-ai-proxy

面向翻译场景的统一 OpenAI 风格 LLM API 代理，支持 `GET /v1/models`（兼容 `/models`）、`POST /v1/chat/completions` 与注入后精确缓存。

当前模型、思考参数适配与缓存策略见 [模型与路由说明](proxy-server/MODELS.md)。

## 组成

### [proxy-server](./proxy-server/)

核心代理服务。所有有效 API Key 拥有完全相同的模型列表与调用权限（多 Key 仅用于鉴权和 `usage.db` 按 `key_name` 统计）；按模型注入系统提示词与术语表，转发到 OpenAI 兼容上游（含 Gemini OpenAI 兼容端点），并对注入上下文后的完整请求体进行精确缓存。

### [terms-fetcher](./terms-fetcher/)

两个任务按 `interval_seconds` 独立运行。人工表从 ParaTranz 拉取，虚拟实体表从 GitHub 公开仓库的同一提交读取六份正式快照。两表分别原子替换到 `proxy-server/glossary/`。网络或数据异常时保留有效文件，代理只读热加载。GitHub 客户端不接收平台凭据。

Compose 可通过环境变量配置实体任务：

| 变量 | 默认值 | 用途 |
|---|---|---|
| `ENTITIES_ENABLED` | `true` | 设为 `false` 停止同步；停用注入需同时取消模型的 `virtual_glossary_file` |
| `ENTITIES_REPO` | `TruthOriginem/Starsector-Localization-CN` | 公开仓库，格式 `owner/repo` |
| `ENTITIES_BRANCH` | `master` | 先查提交 SHA，已有同版本有效文件时跳过下载和写入 |
| `ENTITIES_OUTPUT` | 人工表同目录下的 `starsector-entities.json` | 容器内应位于 `/app/glossary/`，与模型配置对应，不能覆盖人工表 |

### [draft-builder](./draft-builder/)

离线剧情译稿按单元生成上下文，和代理共用 [实体提取及匹配规则](starsector_glossary/)。在仓库根目录可单独从本地汉化检出生成实体表和人工冲突清单：

```bash
python -B -X utf8 -m starsector_glossary --repo ../Starsector-Localization-CN --output starsector-entities.json --glossary proxy-server/glossary/starsector-terms.json --report conflicts.json
```

`--glossary`、`--report` 可一并省略。报告忽略大小写，比较人工主词和变体，统计同译并列出异译。实体只取状态 1、5 且原译文非空的名称。舰体按 ID 分组，仅缺少名称字段时取型号；工程模块需显式 `--include-modules`。皮肤取 `hullName`，武器、物资、特殊物品、船插取完整名称。同名同译的实体合并类型。

## 快速开始

```bash
cp proxy-server/config.yaml.example proxy-server/config.yaml
cp terms-fetcher/config.yaml.example terms-fetcher/config.yaml
# 编辑两个 config.yaml，填入上游、客户端与 ParaTranz 凭据

docker compose up -d --build
```
