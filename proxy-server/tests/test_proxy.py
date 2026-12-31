"""Tests for OpenAI-compatible forwarding and SSE streaming."""
from __future__ import annotations

import asyncio
import json
from unittest.mock import MagicMock, patch

import httpx
import pytest

import proxy
from errors import OpenAIHTTPError
from tests.conftest import make_model


class FakeAsyncClient:
    def __init__(self, post_resp=None, stream_resp=None):
        self._post_resp = post_resp
        self._stream_resp = stream_resp

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def post(self, url, headers=None, json=None):
        return self._post_resp

    def build_request(self, method, url, headers=None, json=None):
        return (method, url, headers, json)

    async def send(self, req, stream=True):
        return self._stream_resp

    async def aclose(self):
        pass


class FakeStreamResponse:
    def __init__(self, lines, status_code=200):
        self._lines = lines
        self.status_code = status_code

    async def aiter_lines(self):
        for line in self._lines:
            yield line

    async def aread(self):
        return b'{"error":{"message":"bad upstream","type":"invalid_request_error"}}'

    async def aclose(self):
        pass


def test_non_stream_forward_prepends_meta_and_calls_callback():
    model = make_model(mid="qwen4-max", upstream_model="qwen4-max")
    resp = MagicMock()
    resp.status_code = 200
    resp.json.return_value = {
        "id": "chatcmpl-1",
        "object": "chat.completion",
        "model": "qwen4-max",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "你好", "reasoning_content": "raw"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 5, "completion_tokens": 2},
    }
    captured = {}

    def on_complete(content, rc, finish, usage, ok, status):
        captured.update(content=content, rc=rc, finish=finish, usage=usage, ok=ok, status=status)

    async def run():
        with patch.object(httpx, "AsyncClient", return_value=FakeAsyncClient(post_resp=resp)):
            out = await proxy.forward({"model": "qwen4-max", "messages": []}, model, "low", False, False, on_complete)
        return out

    out = asyncio.run(run())
    assert out.status_code == 200
    assert out.headers["X-Cache"] == "MISS"
    body = json.loads(out.body)
    assert "qwen4-max" in body["choices"][0]["message"]["reasoning_content"]
    assert body["choices"][0]["message"]["reasoning_content"].endswith("\n\n---\n\nraw")
    assert captured == {"content": "你好", "rc": "raw", "finish": "stop", "usage": {"prompt_tokens": 5, "completion_tokens": 2}, "ok": True, "status": 200}


def test_stream_forward_accumulates_and_forwards():
    model = make_model(mid="deepseek-flash", upstream_model="deepseek-flash")
    lines = [
        'data: {"id":"1","object":"chat.completion.chunk","model":"deepseek-flash","choices":[{"index":0,"delta":{"reasoning_content":"思考"},"finish_reason":null}]}',
        "",
        'data: {"id":"1","object":"chat.completion.chunk","model":"deepseek-flash","choices":[{"index":0,"delta":{"content":"你"},"finish_reason":null}]}',
        "",
        'data: {"id":"1","object":"chat.completion.chunk","model":"deepseek-flash","choices":[{"index":0,"delta":{"content":"好"},"finish_reason":"stop"}]}',
        "",
        "data: [DONE]",
        "",
    ]
    captured = {}

    def on_complete(content, rc, finish, usage, ok, status):
        captured.update(content=content, rc=rc, finish=finish, ok=ok, status=status)

    async def run():
        with patch.object(httpx, "AsyncClient", return_value=FakeAsyncClient(stream_resp=FakeStreamResponse(lines))):
            resp = await proxy.forward({"model": "deepseek-flash", "messages": []}, model, "low", True, False, on_complete)
            chunks = [c async for c in resp.body_iterator]
        return chunks

    chunks = asyncio.run(run())
    joined = b"".join(chunks).decode("utf-8")
    assert "deepseek-flash" in joined
    assert "data: [DONE]" in joined
    assert captured == {"content": "你好", "rc": "思考", "finish": "stop", "ok": True, "status": 200}


def test_upstream_error_mapped_to_openai_error():
    model = make_model()
    resp = MagicMock()
    resp.status_code = 429
    resp.content = b'{"error":{"message":"rate limit","type":"rate_limit_error","code":"429"}}'

    async def run():
        with patch.object(httpx, "AsyncClient", return_value=FakeAsyncClient(post_resp=resp)):
            await proxy.forward({"model": "m", "messages": []}, model, "low", False, False)

    with pytest.raises(OpenAIHTTPError) as exc:
        asyncio.run(run())
    assert exc.value.status_code == 429
    assert exc.value.message == "rate limit"


def test_extract_thought_tags_non_stream():
    t, c = proxy.extract_thought_tags("<thought>thinking here</thought>\n\n你好，舰长。")
    assert t == "thinking here"
    assert c == "你好，舰长。"

    t2, c2 = proxy.extract_thought_tags("纯译文")
    assert t2 == ""
    assert c2 == "纯译文"


def test_thought_tag_splitter_across_chunk_boundaries():
    splitter = proxy.ThoughtTagSplitter()
    pieces = ["<tho", "ught>步骤1", "\n步骤2</tho", "ught>\n\n", "你好，<", "舰长>"]
    r_all, c_all = [], []
    for p in pieces:
        r, c = splitter.feed(p)
        r_all.append(r)
        c_all.append(c)
    r, c = splitter.flush()
    r_all.append(r)
    c_all.append(c)
    assert "".join(r_all) == "步骤1\n步骤2"
    assert "".join(c_all) == "你好，<舰长>"


def test_non_stream_gemini_extracts_thought_into_reasoning_content():
    model = make_model(mid="gemini-4-neon", upstream_model="gemini-4-neon", include_thoughts=True)
    resp = MagicMock()
    resp.status_code = 200
    resp.json.return_value = {
        "id": "chatcmpl-g1",
        "object": "chat.completion",
        "model": "gemini-4-neon",
        "choices": [{
            "index": 0,
            "message": {"role": "assistant", "content": "<thought>评估语气</thought>\n\n你好，舰长。"},
            "finish_reason": "stop",
        }],
    }
    captured = {}

    def on_complete(content, rc, finish, usage, ok, status):
        captured.update(content=content, rc=rc, finish=finish, ok=ok)

    async def run():
        with patch.object(httpx, "AsyncClient", return_value=FakeAsyncClient(post_resp=resp)):
            return await proxy.forward({"model": "gemini-4-neon", "messages": []}, model, "medium", False, False, on_complete)

    out = asyncio.run(run())
    body = json.loads(out.body)
    assert body["choices"][0]["message"]["content"] == "你好，舰长。"
    assert body["choices"][0]["message"]["reasoning_content"].endswith("\n\n---\n\n评估语气")
    assert captured["content"] == "你好，舰长。"
    assert captured["rc"] == "评估语气"


@pytest.mark.parametrize("native", ["", "原生摘要"])
def test_stream_thinking_heartbeat_emits_dots_without_polluting_cache(native):
    model = make_model(mid="gpt-6.3-astra", upstream_model="gpt-6.3-astra-fast", thinking_heartbeat=True)

    class SlowStreamResponse:
        status_code = 200

        async def aiter_lines(self):
            await asyncio.sleep(1.25)
            if native:
                yield 'data: ' + json.dumps({"choices": [{"delta": {"reasoning_content": native}}]})
                yield ""
            yield 'data: {"id":"hb1","object":"chat.completion.chunk","model":"gpt-6.3-astra-fast","choices":[{"index":0,"delta":{"content":"你好"},"finish_reason":"stop"}]}'
            yield ""
            yield "data: [DONE]"
            yield ""

        async def aclose(self):
            pass

    captured = {}

    def on_complete(content, rc, finish, usage, ok, status):
        captured.update(content=content, rc=rc, finish=finish, ok=ok)

    async def run():
        with patch.object(httpx, "AsyncClient", return_value=FakeAsyncClient(stream_resp=SlowStreamResponse())):
            resp = await proxy.forward({"model": "gpt-6.3-astra", "messages": []}, model, "high", True, False, on_complete)
            return [c async for c in resp.body_iterator]

    chunks = asyncio.run(run())
    text = b"".join(chunks).decode("utf-8")
    assert '"reasoning_content": "."' in text
    assert '"content": "你好"' in text
    assert "data: [DONE]" in text
    reasoning = "".join(
        json.loads(chunk[6:])["choices"][0]["delta"].get("reasoning_content", "") for chunk in chunks[:-1]
    )
    assert reasoning.split("\n\n---\n\n")[1:] == [".\n\n" + (native or "(本模型不支持显示思考过程)")]
    # Heartbeat dots must NEVER be persisted into cached reasoning_content!
    assert captured == {"content": "你好", "rc": native, "finish": "stop", "ok": True}
