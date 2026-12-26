"""End-to-end FastAPI tests for /v1/models, /models, auth, errors, and cache."""
from __future__ import annotations

import asyncio
import json
from unittest.mock import patch

import httpx
from fastapi.responses import JSONResponse

import db
import main as main_module
from cache import ResponseCache
from config import CacheConfig
from tests.conftest import make_app_config, make_model


def _setup_app(tmp_path, monkeypatch, cache_enabled=True):
    m1 = make_model(mid="qwen4-max", thinking_mode="qwen", default_reasoning_effort="low")
    m2 = make_model(mid="glm-5.4", thinking_mode="glm_always_on", default_reasoning_effort="low")
    cfg = make_app_config(
        [m1, m2],
        api_keys=[("key-a", "sk-aaa"), ("key-b", "sk-bbb")],
        cache=CacheConfig(enabled=cache_enabled, db_path=str(tmp_path / "cache.db")),
    )
    monkeypatch.setattr(main_module, "app_config", cfg)
    monkeypatch.setattr(main_module, "response_cache", ResponseCache(cfg.cache))
    db_file = tmp_path / "usage.db"
    monkeypatch.setattr(db, "DB_PATH", db_file)
    db.init_db()
    return cfg, db_file


async def _req(method, path, headers=None, json_body=None):
    transport = httpx.ASGITransport(app=main_module.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.request(method, path, headers=headers or {}, json=json_body)


def test_models_endpoints_return_all_models_for_every_key(tmp_path, monkeypatch):
    _setup_app(tmp_path, monkeypatch)

    for path in ("/v1/models", "/models"):
        r1 = asyncio.run(_req("GET", path, headers={"Authorization": "Bearer sk-aaa"}))
        r2 = asyncio.run(_req("GET", path, headers={"Authorization": "Bearer sk-bbb"}))
        assert r1.status_code == 200
        assert r2.status_code == 200
        ids1 = [item["id"] for item in r1.json()["data"]]
        ids2 = [item["id"] for item in r2.json()["data"]]
        assert ids1 == ids2 == ["qwen4-max", "glm-5.4"]


def test_auth_and_error_format_with_cors(tmp_path, monkeypatch):
    _setup_app(tmp_path, monkeypatch)
    r = asyncio.run(
        _req(
            "POST",
            "/v1/chat/completions",
            headers={"Origin": "https://paratranz.cn"},
            json_body={"model": "qwen4-max", "messages": [{"role": "user", "content": "hi"}]},
        )
    )
    assert r.status_code == 401
    assert r.headers.get("access-control-allow-origin") == "https://paratranz.cn"
    assert r.json()["error"]["code"] == "invalid_api_key"


def test_unknown_model_and_bad_reasoning_effort(tmp_path, monkeypatch):
    _setup_app(tmp_path, monkeypatch)
    headers = {"Authorization": "Bearer sk-aaa", "Referer": "https://paratranz.cn/"}

    r_missing = asyncio.run(_req("POST", "/v1/chat/completions", headers=headers, json_body={"model": "no-such", "messages": [{"role": "user", "content": "hi"}]}))
    assert r_missing.status_code == 404
    assert r_missing.json()["error"]["code"] == "model_not_found"

    r_bad_eff = asyncio.run(_req("POST", "/v1/chat/completions", headers=headers, json_body={"model": "glm-5.4", "reasoning_effort": "none", "messages": [{"role": "user", "content": "hi"}]}))
    assert r_bad_eff.status_code == 400
    assert r_bad_eff.json()["error"]["code"] == "unsupported_reasoning_effort"


def test_cache_hit_across_keys_and_stream_modes(tmp_path, monkeypatch):
    _setup_app(tmp_path, monkeypatch, cache_enabled=True)
    call_count = 0

    async def fake_forward(upstream_body, model, reasoning_effort, client_stream, include_usage, on_complete=None):
        nonlocal call_count
        call_count += 1
        if on_complete:
            on_complete("你好，船长。", "original thought", "stop", {"prompt_tokens": 12, "completion_tokens": 5}, True, 200)
        return JSONResponse(
            content={
                "id": "chatcmpl-x",
                "object": "chat.completion",
                "model": model.id,
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "你好，船长。", "reasoning_content": "original thought"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 12, "completion_tokens": 5},
            },
            headers={"X-Cache": "MISS"},
        )

    headers_a = {"Authorization": "Bearer sk-aaa", "Referer": "https://paratranz.cn/"}
    headers_b = {"Authorization": "Bearer sk-bbb", "Referer": "https://paratranz.cn/"}
    payload_non_stream = {"model": "qwen4-max", "messages": [{"role": "user", "content": "Hello, captain."}], "stream": False}
    payload_stream = {"model": "qwen4-max", "messages": [{"role": "user", "content": "Hello, captain."}], "stream": True}

    with patch.object(main_module, "forward", side_effect=fake_forward):
        r1 = asyncio.run(_req("POST", "/v1/chat/completions", headers=headers_a, json_body=payload_non_stream))
        r2 = asyncio.run(_req("POST", "/v1/chat/completions", headers=headers_b, json_body=payload_non_stream))
        r3 = asyncio.run(_req("POST", "/v1/chat/completions", headers=headers_b, json_body=payload_stream))

    assert call_count == 1
    assert r1.headers["x-cache"] == "MISS"
    assert r2.headers["x-cache"] == "HIT"
    assert "[缓存命中]" in r2.json()["choices"][0]["message"]["reasoning_content"]
    assert "original thought" in r2.json()["choices"][0]["message"]["reasoning_content"]
    assert r2.json()["choices"][0]["message"]["content"] == "你好，船长。"

    assert r3.headers["x-cache"] == "HIT"
    assert "[缓存命中]" in r3.text
    assert "你好，船长。" in r3.text
    assert "data: [DONE]" in r3.text


def test_cache_invalidates_when_glossary_or_reasoning_changes(tmp_path, monkeypatch):
    _setup_app(tmp_path, monkeypatch, cache_enabled=True)
    call_count = 0

    async def fake_forward(upstream_body, model, reasoning_effort, client_stream, include_usage, on_complete=None):
        nonlocal call_count
        call_count += 1
        if on_complete:
            on_complete(f"reply-{call_count}", "", "stop", None, True, 200)
        return JSONResponse(
            content={
                "id": f"chatcmpl-{call_count}",
                "object": "chat.completion",
                "model": model.id,
                "choices": [{"index": 0, "message": {"role": "assistant", "content": f"reply-{call_count}"}, "finish_reason": "stop"}],
            },
            headers={"X-Cache": "MISS"},
        )

    headers = {"Authorization": "Bearer sk-aaa", "Referer": "https://paratranz.cn/"}
    with patch.object(main_module, "forward", side_effect=fake_forward):
        r1 = asyncio.run(_req("POST", "/v1/chat/completions", headers=headers, json_body={"model": "qwen4-max", "reasoning_effort": "low", "messages": [{"role": "user", "content": "Hello"}]}))
        r2 = asyncio.run(_req("POST", "/v1/chat/completions", headers=headers, json_body={"model": "qwen4-max", "reasoning_effort": "high", "messages": [{"role": "user", "content": "Hello"}]}))

    assert call_count == 2
    assert r1.json()["choices"][0]["message"]["content"] == "reply-1"
    assert r2.json()["choices"][0]["message"]["content"] == "reply-2"
