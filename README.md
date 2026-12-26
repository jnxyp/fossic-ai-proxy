# fossic-ai-proxy

面向翻译场景的统一 OpenAI 风格 LLM API 代理，支持 `GET /v1/models`（兼容 `/models`）、`POST /v1/chat/completions` 与注入后精确缓存。

当前模型、思考参数适配与缓存策略见 [模型与路由说明](proxy-server/MODELS.md)。

## 组成

### [proxy-server](./proxy-server/)

核心代理服务。所有有效 API Key 拥有完全相同的模型列表与调用权限（多 Key 仅用于鉴权和 `usage.db` 按 `key_name` 统计）；按模型注入系统提示词与术语表，转发到 OpenAI 兼容上游（含 Gemini OpenAI 兼容端点，已移除 Claude 上游），并对注入上下文后的完整请求体进行精确缓存。

### [terms-fetcher](./terms-fetcher/)

附属服务。定期从 [ParaTranz](https://paratranz.cn) 翻译平台拉取术语，原子写入 `proxy-server/glossary/` 供代理热加载。

## 快速开始

```bash
cp proxy-server/config.yaml.example proxy-server/config.yaml
cp terms-fetcher/config.yaml.example terms-fetcher/config.yaml
# 编辑两个 config.yaml，填入上游与客户端 API Key

docker compose up -d --build
```
