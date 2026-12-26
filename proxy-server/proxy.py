from __future__ import annotations

import json
import time
from typing import Callable

import httpx
from fastapi.responses import JSONResponse, StreamingResponse

from cache import CacheEntry
from config import ModelConfig
from errors import OpenAIHTTPError

TIMEOUT = httpx.Timeout(connect=10.0, read=120.0, write=10.0, pool=5.0)


def format_miss_meta(
    model: ModelConfig,
    reasoning_effort: str | None,
    cache_status: str = "MISS",
    refresh_window_seconds: int = 120,
) -> str:
    effort_text = f"，思考档位 {reasoning_effort}" if reasoning_effort else ""
    if cache_status == "REFRESH":
        return (
            f"[强制重译] 检测到同来源 IP 在 {refresh_window_seconds} 秒内重复请求相同内容，"
            f"已跳过缓存重新调用模型「{model.id}」"
            f"（上游 {model.upstream.id}，实际模型 {model.upstream_model}{effort_text}）并更新缓存。\n\n"
        )
    if cache_status == "BYPASS":
        return (
            f"[跳过缓存] 请求头包含 Cache-Control: no-cache，"
            f"本次请求由模型「{model.id}」处理"
            f"（上游 {model.upstream.id}，实际模型 {model.upstream_model}{effort_text}）并更新缓存。\n\n"
        )
    if cache_status == "DISABLED":
        return (
            f"[缓存未启用] 本次请求由模型「{model.id}」处理"
            f"（上游 {model.upstream.id}，实际模型 {model.upstream_model}{effort_text}）。\n\n"
        )
    return (
        f"[缓存未命中] 本次请求由模型「{model.id}」处理"
        f"（上游 {model.upstream.id}，实际模型 {model.upstream_model}{effort_text}）。\n\n"
    )


def format_hit_meta(entry: CacheEntry) -> str:
    effort_text = f"，思考档位 {entry.reasoning_effort}" if entry.reasoning_effort else ""
    return (
        f"[缓存命中] 直接返回缓存结果"
        f"（模型「{entry.model_id}」{effort_text}，首次生成于 {entry.created_at} UTC，未调用上游）。\n\n"
    )


def _sse_bytes(payload: dict) -> bytes:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode("utf-8")


def _meta_sse_chunk(text: str, model_id: str) -> bytes:
    return _sse_bytes({
        "id": "proxy-meta",
        "object": "chat.completion.chunk",
        "created": int(time.time()),
        "model": model_id,
        "choices": [{
            "index": 0,
            "delta": {"reasoning_content": text},
            "finish_reason": None,
        }],
    })


def _extract_upstream_error(status_code: int, raw_body: bytes) -> OpenAIHTTPError:
    text = raw_body.decode("utf-8", errors="replace")
    try:
        parsed = json.loads(text)
        err = parsed.get("error")
        if isinstance(err, dict):
            return OpenAIHTTPError(
                status_code=status_code,
                message=str(err.get("message") or text),
                error_type=str(err.get("type") or "upstream_error"),
                code=err.get("code"),
            )
    except Exception:
        pass
    return OpenAIHTTPError(
        status_code=status_code,
        message=text or f"Upstream returned HTTP {status_code}",
        error_type="upstream_error",
    )


def _build_completion_json(
    model_id: str,
    content: str,
    reasoning_content: str,
    finish_reason: str,
    usage: dict | None,
    meta_prefix: str,
    response_id: str | None = None,
) -> dict:
    data: dict = {
        "id": response_id or f"chatcmpl-proxy-{int(time.time() * 1000)}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model_id,
        "choices": [{
            "index": 0,
            "message": {
                "role": "assistant",
                "content": content,
                "reasoning_content": meta_prefix + (reasoning_content or ""),
            },
            "finish_reason": finish_reason,
        }],
    }
    if usage is not None:
        data["usage"] = usage
    return data


def _build_synthetic_sse_stream(
    model_id: str,
    content: str,
    reasoning_content: str,
    finish_reason: str,
    usage: dict | None,
    meta_prefix: str,
    include_usage: bool,
    response_id: str | None = None,
):
    rid = response_id or f"chatcmpl-proxy-{int(time.time() * 1000)}"
    created = int(time.time())

    async def gen():
        yield _meta_sse_chunk(meta_prefix, model_id)
        if reasoning_content:
            yield _sse_bytes({
                "id": rid,
                "object": "chat.completion.chunk",
                "created": created,
                "model": model_id,
                "choices": [{
                    "index": 0,
                    "delta": {"reasoning_content": reasoning_content},
                    "finish_reason": None,
                }],
            })
        yield _sse_bytes({
            "id": rid,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model_id,
            "choices": [{
                "index": 0,
                "delta": {"role": "assistant", "content": content},
                "finish_reason": finish_reason,
            }],
        })
        if include_usage and usage is not None:
            yield _sse_bytes({
                "id": rid,
                "object": "chat.completion.chunk",
                "created": created,
                "model": model_id,
                "choices": [],
                "usage": usage,
            })
        yield b"data: [DONE]\n\n"

    return gen()


def serve_cached(
    entry: CacheEntry,
    stream: bool,
    include_usage: bool = False,
) -> JSONResponse | StreamingResponse:
    meta = format_hit_meta(entry)
    headers = {"X-Cache": "HIT"}
    if stream:
        return StreamingResponse(
            _build_synthetic_sse_stream(
                model_id=entry.model_id,
                content=entry.content,
                reasoning_content=entry.reasoning_content,
                finish_reason=entry.finish_reason,
                usage=entry.usage,
                meta_prefix=meta,
                include_usage=include_usage,
            ),
            media_type="text/event-stream",
            headers=headers,
        )
    return JSONResponse(
        content=_build_completion_json(
            model_id=entry.model_id,
            content=entry.content,
            reasoning_content=entry.reasoning_content,
            finish_reason=entry.finish_reason,
            usage=entry.usage,
            meta_prefix=meta,
        ),
        status_code=200,
        headers=headers,
    )


def _usage_tokens(usage: dict | None) -> tuple[int | None, int | None]:
    if not isinstance(usage, dict):
        return None, None
    pt = usage.get("prompt_tokens")
    ct = usage.get("completion_tokens")
    return (
        int(pt) if isinstance(pt, (int, float)) else None,
        int(ct) if isinstance(ct, (int, float)) else None,
    )


async def forward(
    upstream_body: dict,
    model: ModelConfig,
    reasoning_effort: str | None,
    client_stream: bool,
    include_usage: bool,
    on_complete: Callable[[str, str, str | None, dict | None, bool, int], None] | None = None,
    cache_status: str = "MISS",
    refresh_window_seconds: int = 120,
) -> JSONResponse | StreamingResponse:
    """
    Forward normalized OpenAI request to upstream.
    on_complete(content, reasoning_content, finish_reason, usage, ok, status_code)
    is called once the full response has been received.
    """
    headers = {
        "Authorization": f"Bearer {model.upstream.api_key}",
        "Content-Type": "application/json",
    }
    meta = format_miss_meta(model, reasoning_effort, cache_status, refresh_window_seconds)
    resp_headers = {"X-Cache": cache_status}
    use_non_stream = (not client_stream) or model.force_non_stream

    if use_non_stream:
        body_to_send = {k: v for k, v in upstream_body.items() if k != "stream_options"}
        body_to_send["stream"] = False
        try:
            async with httpx.AsyncClient(timeout=TIMEOUT) as client:
                resp = await client.post(model.upstream.url, headers=headers, json=body_to_send)
        except httpx.TimeoutException:
            raise OpenAIHTTPError(504, "Upstream timed out.", "upstream_timeout")
        except httpx.HTTPError as exc:
            raise OpenAIHTTPError(502, f"Upstream connection failed: {exc}", "upstream_error")

        if resp.status_code != 200:
            raise _extract_upstream_error(resp.status_code, resp.content)

        try:
            data = resp.json()
            choice = (data.get("choices") or [{}])[0]
            message = choice.get("message") or {}
            content = message.get("content") or ""
            reasoning_content = message.get("reasoning_content") or ""
            finish_reason = choice.get("finish_reason") or "stop"
            usage = data.get("usage")
            rid = data.get("id")
        except Exception as exc:
            raise OpenAIHTTPError(502, f"Invalid upstream JSON response: {exc}", "upstream_error")

        if on_complete is not None:
            on_complete(content, reasoning_content, finish_reason, usage, True, 200)

        if client_stream:
            return StreamingResponse(
                _build_synthetic_sse_stream(
                    model_id=model.id,
                    content=content,
                    reasoning_content=reasoning_content,
                    finish_reason=finish_reason,
                    usage=usage,
                    meta_prefix=meta,
                    include_usage=include_usage,
                    response_id=rid,
                ),
                media_type="text/event-stream",
                headers=resp_headers,
            )

        data["model"] = model.id
        if "choices" in data and data["choices"]:
            msg = data["choices"][0].setdefault("message", {})
            msg["reasoning_content"] = meta + (msg.get("reasoning_content") or "")
        return JSONResponse(content=data, status_code=200, headers=resp_headers)

    # Streaming pass-through with SSE framing and accumulation
    body_to_send = dict(upstream_body)
    body_to_send["stream"] = True

    client = httpx.AsyncClient(timeout=TIMEOUT)
    resp = None
    try:
        req = client.build_request("POST", model.upstream.url, headers=headers, json=body_to_send)
        resp = await client.send(req, stream=True)
        if resp.status_code != 200:
            err_body = await resp.aread()
            await resp.aclose()
            await client.aclose()
            raise _extract_upstream_error(resp.status_code, err_body)
    except OpenAIHTTPError:
        raise
    except httpx.TimeoutException:
        if resp is not None:
            await resp.aclose()
        await client.aclose()
        raise OpenAIHTTPError(504, "Upstream timed out.", "upstream_timeout")
    except httpx.HTTPError as exc:
        if resp is not None:
            await resp.aclose()
        await client.aclose()
        raise OpenAIHTTPError(502, f"Upstream connection failed: {exc}", "upstream_error")

    async def stream_gen():
        content_parts: list[str] = []
        reasoning_parts: list[str] = []
        finish_reason: str | None = None
        usage: dict | None = None
        saw_done = False
        saw_error = False
        status_code = 200
        data_lines: list[str] = []

        def process_event(lines: list[str]) -> bytes | None:
            nonlocal finish_reason, usage, saw_done, saw_error
            raw = "\n".join(lines).strip()
            if not raw:
                return None
            if raw == "[DONE]":
                saw_done = True
                return b"data: [DONE]\n\n"
            try:
                parsed = json.loads(raw)
            except Exception:
                return f"data: {raw}\n\n".encode("utf-8")

            if isinstance(parsed, dict) and parsed.get("error"):
                saw_error = True
                return _sse_bytes(parsed)

            if isinstance(parsed, dict):
                if parsed.get("usage") is not None:
                    usage = parsed["usage"]
                choices = parsed.get("choices") or []
                if choices:
                    choice0 = choices[0]
                    delta = choice0.get("delta") or {}
                    if isinstance(delta.get("content"), str):
                        content_parts.append(delta["content"])
                    if isinstance(delta.get("reasoning_content"), str):
                        reasoning_parts.append(delta["reasoning_content"])
                    if choice0.get("finish_reason"):
                        finish_reason = choice0["finish_reason"]
                parsed["model"] = model.id
                return _sse_bytes(parsed)
            return f"data: {raw}\n\n".encode("utf-8")

        try:
            yield _meta_sse_chunk(meta, model.id)
            async for line in resp.aiter_lines():
                if not line:
                    if data_lines:
                        out = process_event(data_lines)
                        data_lines.clear()
                        if out is not None:
                            yield out
                elif line.startswith("data:"):
                    data_lines.append(line[5:].lstrip(" "))
            if data_lines:
                out = process_event(data_lines)
                data_lines.clear()
                if out is not None:
                    yield out
        except httpx.HTTPError:
            saw_error = True
            status_code = 502
            yield _sse_bytes({
                "error": {
                    "message": "Upstream stream interrupted.",
                    "type": "upstream_error",
                    "code": "stream_interrupted",
                }
            })
        finally:
            await resp.aclose()
            await client.aclose()
            completed_ok = (not saw_error) and (saw_done or finish_reason is not None)
            if on_complete is not None:
                on_complete(
                    "".join(content_parts),
                    "".join(reasoning_parts),
                    finish_reason,
                    usage,
                    completed_ok,
                    status_code,
                )

    return StreamingResponse(
        stream_gen(),
        media_type="text/event-stream",
        headers=resp_headers,
    )
