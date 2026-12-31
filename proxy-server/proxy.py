from __future__ import annotations

import asyncio
import json
import re
import time
from typing import Callable

import httpx
from fastapi.responses import JSONResponse, StreamingResponse

from cache import CacheEntry
from config import ModelConfig
from errors import OpenAIHTTPError
from lookup import Draft

TIMEOUT = httpx.Timeout(connect=10.0, read=120.0, write=10.0, pool=5.0)

_THOUGHT_OPEN = "<thought>"
_THOUGHT_CLOSE = "</thought>"
_THOUGHT_BLOCK_RE = re.compile(r"<thought>(.*?)</thought>\s*", re.DOTALL)


def extract_thought_tags(text: str) -> tuple[str, str]:
    """Extract inline <thought>...</thought> blocks from non-streaming content."""
    if not text or _THOUGHT_OPEN not in text:
        return "", text
    thoughts: list[str] = []

    def _collect(match: re.Match) -> str:
        t = match.group(1).strip()
        if t:
            thoughts.append(t)
        return ""

    cleaned = _THOUGHT_BLOCK_RE.sub(_collect, text)
    return "\n\n".join(thoughts), cleaned.lstrip() if thoughts else cleaned


class ThoughtTagSplitter:
    """Stateful streaming parser that routes <thought>...</thought> to reasoning_content."""

    def __init__(self) -> None:
        self._buf = ""
        self._in_thought = False
        self._trim_content_leading = False

    def _partial_suffix_len(self, text: str, tag: str) -> int:
        max_len = min(len(text), len(tag) - 1)
        for length in range(max_len, 0, -1):
            if tag.startswith(text[-length:]):
                return length
        return 0

    def feed(self, text: str) -> tuple[str, str]:
        if not text:
            return "", ""
        self._buf += text
        reasoning_out: list[str] = []
        content_out: list[str] = []

        while self._buf:
            if self._in_thought:
                end_idx = self._buf.find(_THOUGHT_CLOSE)
                if end_idx != -1:
                    if end_idx > 0:
                        reasoning_out.append(self._buf[:end_idx])
                    self._buf = self._buf[end_idx + len(_THOUGHT_CLOSE):]
                    self._in_thought = False
                    self._trim_content_leading = True
                    continue
                keep = self._partial_suffix_len(self._buf, _THOUGHT_CLOSE)
                if keep:
                    emit = self._buf[:-keep]
                    self._buf = self._buf[-keep:]
                else:
                    emit = self._buf
                    self._buf = ""
                if emit:
                    reasoning_out.append(emit)
                break
            else:
                if self._trim_content_leading:
                    stripped = self._buf.lstrip()
                    if not stripped:
                        self._buf = ""
                        break
                    self._buf = stripped
                    self._trim_content_leading = False
                start_idx = self._buf.find(_THOUGHT_OPEN)
                if start_idx != -1:
                    if start_idx > 0:
                        content_out.append(self._buf[:start_idx])
                    self._buf = self._buf[start_idx + len(_THOUGHT_OPEN):]
                    self._in_thought = True
                    continue
                keep = self._partial_suffix_len(self._buf, _THOUGHT_OPEN)
                if keep:
                    emit = self._buf[:-keep]
                    self._buf = self._buf[-keep:]
                else:
                    emit = self._buf
                    self._buf = ""
                if emit:
                    content_out.append(emit)
                break

        return "".join(reasoning_out), "".join(content_out)

    def flush(self) -> tuple[str, str]:
        if not self._buf:
            return "", ""
        leftover = self._buf
        self._buf = ""
        if self._in_thought:
            return leftover, ""
        if self._trim_content_leading:
            leftover = leftover.lstrip()
            self._trim_content_leading = False
        return "", leftover


_DIVIDER = "\n\n---\n\n"
_NO_THOUGHTS = "(本模型不支持显示思考过程)"


def format_miss_meta(
    model: ModelConfig,
    reasoning_effort: str | None,
    cache_status: str = "MISS",
    refresh_window_seconds: int = 120,
    notice: str = "",
) -> str:
    effort = f"，思考档位 {reasoning_effort}" if reasoning_effort else ""
    details = f"（上游 {model.upstream.id}，实际模型 {model.upstream_model}{effort}）"
    if cache_status == "REFRESH":
        return (
            f"[强制重译] {notice}检测到同来源 IP 在 {refresh_window_seconds} 秒内重复请求相同内容，"
            f"已跳过缓存重新调用模型「{model.id}」{details}并更新缓存。{_DIVIDER}"
        )
    message = f"本次请求由模型「{model.id}」处理{details}"
    if cache_status == "BYPASS":
        return f"[跳过缓存] {notice}请求头包含 Cache-Control: no-cache，{message}并更新缓存。{_DIVIDER}"
    label = "缓存未启用" if cache_status == "DISABLED" else "缓存未命中"
    return f"[{label}] {notice}{message}。{_DIVIDER}"


def format_hit_meta(entry: CacheEntry, notice: str = "") -> str:
    effort_text = f"，思考档位 {entry.reasoning_effort}" if entry.reasoning_effort else ""
    return (
        f"[缓存命中] {notice}直接返回缓存结果"
        f"（模型「{entry.model_id}」{effort_text}，首次生成于 {entry.created_at} UTC，未调用上游）。{_DIVIDER}"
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


def _serve_synthetic(
    stream: bool, include_usage: bool, headers: dict[str, str], **completion,
) -> JSONResponse | StreamingResponse:
    if stream:
        return StreamingResponse(
            _build_synthetic_sse_stream(**completion, include_usage=include_usage),
            media_type="text/event-stream",
            headers=headers,
        )
    return JSONResponse(content=_build_completion_json(**completion), headers=headers)


def serve_draft(
    model_id: str, draft: Draft, release_id: str, stream: bool, include_usage: bool,
) -> JSONResponse | StreamingResponse:
    return _serve_synthetic(
        stream, include_usage,
        {"X-Cache": "DISABLED", "X-Draft-Source": "HIT", "X-Draft-Release": release_id},
        model_id=model_id, content=draft.translation, reasoning_content=draft.review,
        finish_reason="stop", usage={"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
        meta_prefix=f"[译稿命中] 直接返回离线剧情译稿（模型「{model_id}」，批次 {release_id}，未调用上游）。{_DIVIDER}",
    )


def serve_cached(
    entry: CacheEntry,
    stream: bool,
    include_usage: bool = False,
    *,
    model: ModelConfig,
    notice: str = "",
) -> JSONResponse | StreamingResponse:
    return _serve_synthetic(
        stream, include_usage, {"X-Cache": "HIT"},
        model_id=entry.model_id, content=entry.content,
        reasoning_content=entry.reasoning_content or (_NO_THOUGHTS if model.needs_thinking_notice else ""),
        finish_reason=entry.finish_reason, usage=entry.usage, meta_prefix=format_hit_meta(entry, notice),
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
    notice: str = "",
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
    meta = format_miss_meta(model, reasoning_effort, cache_status, refresh_window_seconds, notice)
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
            if model.include_thoughts and content:
                extracted_thought, content = extract_thought_tags(content)
                if extracted_thought:
                    reasoning_content = (
                        f"{extracted_thought}\n\n{reasoning_content}" if reasoning_content else extracted_thought
                    )
            finish_reason = choice.get("finish_reason") or "stop"
            usage = data.get("usage")
            rid = data.get("id")
        except Exception as exc:
            raise OpenAIHTTPError(502, f"Invalid upstream JSON response: {exc}", "upstream_error")

        if on_complete is not None:
            on_complete(content, reasoning_content, finish_reason, usage, True, 200)

        if not reasoning_content and model.needs_thinking_notice:
            reasoning_content = _NO_THOUGHTS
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
            msg["content"] = content
            msg["reasoning_content"] = meta + reasoning_content
        return JSONResponse(content=data, status_code=200, headers=resp_headers)

    # Streaming pass-through with SSE framing, optional <thought> extraction, heartbeat, and accumulation
    body_to_send = dict(upstream_body)
    body_to_send["stream"] = True

    def _make_event_processor(state: dict, splitter: ThoughtTagSplitter | None):
        def display_reasoning(text: str) -> str:
            if state.pop("heartbeat", False):
                return "\n\n" + text
            return text

        def final_notice() -> list[bytes]:
            if (not model.needs_thinking_notice or state["reasoning_parts"] or state["saw_error"]
                    or state.get("sent_notice")):
                return []
            state["sent_notice"] = True
            return [_sse_bytes({
                "id": state["rid"] or "chatcmpl-proxy",
                "object": "chat.completion.chunk",
                "created": int(time.time()),
                "model": model.id,
                "choices": [{"index": 0, "delta": {"reasoning_content": display_reasoning(_NO_THOUGHTS)},
                             "finish_reason": None}],
            })]

        def process_event(lines: list[str]) -> list[bytes]:
            raw = "\n".join(lines).strip()
            if not raw:
                return []
            if raw == "[DONE]":
                state["saw_done"] = True
                out: list[bytes] = []
                if splitter is not None:
                    rem_r, rem_c = splitter.flush()
                    if rem_r:
                        state["reasoning_parts"].append(rem_r)
                        state["received_any"] = True
                        out.append(_sse_bytes({
                            "id": state["rid"] or "chatcmpl-proxy",
                            "object": "chat.completion.chunk",
                            "created": int(time.time()),
                            "model": model.id,
                            "choices": [{"index": 0, "delta": {"reasoning_content": display_reasoning(rem_r)}, "finish_reason": None}],
                        }))
                    if rem_c:
                        state["content_parts"].append(rem_c)
                        state["received_any"] = True
                        out.append(_sse_bytes({
                            "id": state["rid"] or "chatcmpl-proxy",
                            "object": "chat.completion.chunk",
                            "created": int(time.time()),
                            "model": model.id,
                            "choices": [{"index": 0, "delta": {"content": rem_c}, "finish_reason": None}],
                        }))
                out.extend(final_notice())
                out.append(b"data: [DONE]\n\n")
                return out
            try:
                parsed = json.loads(raw)
            except Exception:
                return [f"data: {raw}\n\n".encode("utf-8")]

            if isinstance(parsed, dict) and parsed.get("error"):
                state["saw_error"] = True
                return [_sse_bytes(parsed)]

            if not isinstance(parsed, dict):
                return [f"data: {raw}\n\n".encode("utf-8")]

            if parsed.get("id"):
                state["rid"] = parsed["id"]
            if parsed.get("usage") is not None:
                state["usage"] = parsed["usage"]

            parsed["model"] = model.id
            choices = parsed.get("choices") or []
            if choices:
                choice0 = choices[0]
                delta = choice0.get("delta") or {}
                if choice0.get("finish_reason"):
                    state["finish_reason"] = choice0["finish_reason"]
                if isinstance(delta.get("reasoning_content"), str) and delta["reasoning_content"]:
                    state["reasoning_parts"].append(delta["reasoning_content"])
                    state["received_any"] = True

                raw_content = delta.get("content")
                if splitter is not None and isinstance(raw_content, str) and raw_content:
                    thought_delta, content_delta = splitter.feed(raw_content)
                    new_delta = {k: v for k, v in delta.items() if k != "content"}
                    if thought_delta:
                        state["reasoning_parts"].append(thought_delta)
                        state["received_any"] = True
                        new_delta["reasoning_content"] = (delta.get("reasoning_content") or "") + thought_delta
                    if content_delta:
                        state["content_parts"].append(content_delta)
                        state["received_any"] = True
                        new_delta["content"] = content_delta
                    if not new_delta and not choice0.get("finish_reason"):
                        return []
                    delta = choice0["delta"] = new_delta
                elif isinstance(raw_content, str) and raw_content:
                    state["content_parts"].append(raw_content)
                    state["received_any"] = True

                if delta.get("reasoning_content"):
                    delta["reasoning_content"] = display_reasoning(delta["reasoning_content"])
                if choice0.get("finish_reason"):
                    return final_notice() + [_sse_bytes(parsed)]
            return [_sse_bytes(parsed)]

        return process_event

    if model.thinking_heartbeat:
        async def heartbeat_stream_gen():
            state = {
                "content_parts": [],
                "reasoning_parts": [],
                "finish_reason": None,
                "usage": None,
                "saw_done": False,
                "saw_error": False,
                "received_any": False,
                "rid": None,
                "status_code": 200,
            }
            splitter = ThoughtTagSplitter() if model.include_thoughts else None
            process_event = _make_event_processor(state, splitter)
            queue: asyncio.Queue = asyncio.Queue()

            async def producer():
                client = httpx.AsyncClient(timeout=TIMEOUT)
                resp = None
                try:
                    req = client.build_request("POST", model.upstream.url, headers=headers, json=body_to_send)
                    resp = await client.send(req, stream=True)
                    if resp.status_code != 200:
                        err_body = await resp.aread()
                        await queue.put(("http_error", (resp.status_code, err_body)))
                        return
                    async for line in resp.aiter_lines():
                        await queue.put(("line", line))
                except httpx.TimeoutException:
                    await queue.put(("timeout", None))
                except httpx.HTTPError as exc:
                    await queue.put(("net_error", str(exc)))
                finally:
                    if resp is not None:
                        await resp.aclose()
                    await client.aclose()
                    await queue.put(("eof", None))

            prod_task = asyncio.create_task(producer())
            data_lines: list[str] = []
            try:
                yield _meta_sse_chunk(meta, model.id)
                while True:
                    if not state["received_any"]:
                        try:
                            kind, payload = await asyncio.wait_for(queue.get(), timeout=1.0)
                        except asyncio.TimeoutError:
                            if not state["received_any"]:
                                state["heartbeat"] = True
                                yield _sse_bytes({
                                    "id": "proxy-heartbeat",
                                    "object": "chat.completion.chunk",
                                    "created": int(time.time()),
                                    "model": model.id,
                                    "choices": [{
                                        "index": 0,
                                        "delta": {"reasoning_content": "."},
                                        "finish_reason": None,
                                    }],
                                })
                            continue
                    else:
                        kind, payload = await queue.get()

                    if kind == "line":
                        if not payload:
                            if data_lines:
                                for out in process_event(data_lines):
                                    yield out
                                data_lines.clear()
                        elif payload.startswith("data:"):
                            data_lines.append(payload[5:].lstrip(" "))
                    elif kind == "http_error":
                        status_code, err_body = payload
                        err = _extract_upstream_error(status_code, err_body)
                        state["saw_error"] = True
                        state["status_code"] = status_code
                        yield _sse_bytes({"error": {"message": err.message, "type": err.error_type, "code": err.code}})
                    elif kind == "timeout":
                        state["saw_error"] = True
                        state["status_code"] = 504
                        yield _sse_bytes({"error": {"message": "Upstream timed out.", "type": "upstream_timeout", "code": "timeout"}})
                    elif kind == "net_error":
                        state["saw_error"] = True
                        state["status_code"] = 502
                        yield _sse_bytes({"error": {"message": f"Upstream connection failed: {payload}", "type": "upstream_error", "code": "stream_interrupted"}})
                    elif kind == "eof":
                        if data_lines:
                            for out in process_event(data_lines):
                                yield out
                            data_lines.clear()
                        break
            finally:
                if not prod_task.done():
                    prod_task.cancel()
                    try:
                        await prod_task
                    except (asyncio.CancelledError, Exception):
                        pass
                completed_ok = (not state["saw_error"]) and (state["saw_done"] or state["finish_reason"] is not None)
                if on_complete is not None:
                    on_complete(
                        "".join(state["content_parts"]),
                        "".join(state["reasoning_parts"]),
                        state["finish_reason"],
                        state["usage"],
                        completed_ok,
                        state["status_code"],
                    )

        return StreamingResponse(
            heartbeat_stream_gen(),
            media_type="text/event-stream",
            headers=resp_headers,
        )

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
        state = {
            "content_parts": [],
            "reasoning_parts": [],
            "finish_reason": None,
            "usage": None,
            "saw_done": False,
            "saw_error": False,
            "received_any": False,
            "rid": None,
        }
        splitter = ThoughtTagSplitter() if model.include_thoughts else None
        process_event = _make_event_processor(state, splitter)
        status_code = 200
        data_lines: list[str] = []

        try:
            yield _meta_sse_chunk(meta, model.id)
            async for line in resp.aiter_lines():
                if not line:
                    if data_lines:
                        for out in process_event(data_lines):
                            yield out
                        data_lines.clear()
                elif line.startswith("data:"):
                    data_lines.append(line[5:].lstrip(" "))
            if data_lines:
                for out in process_event(data_lines):
                    yield out
                data_lines.clear()
        except httpx.HTTPError:
            state["saw_error"] = True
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
            completed_ok = (not state["saw_error"]) and (state["saw_done"] or state["finish_reason"] is not None)
            if on_complete is not None:
                on_complete(
                    "".join(state["content_parts"]),
                    "".join(state["reasoning_parts"]),
                    state["finish_reason"],
                    state["usage"],
                    completed_ok,
                    status_code,
                )

    return StreamingResponse(
        stream_gen(),
        media_type="text/event-stream",
        headers=resp_headers,
    )
