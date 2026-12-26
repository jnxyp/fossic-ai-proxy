"""Tests for post-injection SQLite response cache."""
from __future__ import annotations

import asyncio
import sqlite3

from cache import ResponseCache, compute_cache_key
from config import CacheConfig


def test_cache_key_ignores_stream_and_key_order():
    a = {"model": "qwen4-max", "messages": [{"role": "user", "content": "hi"}], "stream": True, "reasoning_effort": "low"}
    b = {"reasoning_effort": "low", "messages": [{"role": "user", "content": "hi"}], "model": "qwen4-max", "stream": False, "stream_options": {"include_usage": True}}
    c = {"model": "qwen4-max", "messages": [{"role": "user", "content": "hi"}], "reasoning_effort": "high"}
    assert compute_cache_key(a) == compute_cache_key(b)
    assert compute_cache_key(a) != compute_cache_key(c)


def test_cache_put_get_and_hit_count(tmp_path):
    cache = ResponseCache(CacheConfig(enabled=True, db_path=str(tmp_path / "cache.db"), ttl_seconds=60, max_entries=10))
    cache.put("k1", "qwen4-max", "qwen4-max", "low", "你好", "think", "stop", {"prompt_tokens": 10, "completion_tokens": 2})
    entry1 = cache.get("k1")
    entry2 = cache.get("k1")
    assert entry1 is not None and entry1.content == "你好" and entry1.hit_count == 1
    assert entry2 is not None and entry2.hit_count == 2
    assert entry2.usage == {"prompt_tokens": 10, "completion_tokens": 2}


def test_cache_skips_non_stop_or_empty(tmp_path):
    cache = ResponseCache(CacheConfig(enabled=True, db_path=str(tmp_path / "cache.db")))
    cache.put("k-len", "m", "m", "low", "cut", "", "length")
    cache.put("k-empty", "m", "m", "low", "", "", "stop")
    assert cache.get("k-len") is None
    assert cache.get("k-empty") is None


def test_cache_ttl_expiration(tmp_path):
    db_file = tmp_path / "cache.db"
    cache = ResponseCache(CacheConfig(enabled=True, db_path=str(db_file), ttl_seconds=60))
    cache.put("k1", "m", "m", "low", "ok", "", "stop")
    with sqlite3.connect(db_file) as conn:
        conn.execute("UPDATE responses SET created_at = '2020-01-01 00:00:00' WHERE cache_key = 'k1'")
        conn.commit()
    assert cache.get("k1") is None


def test_cache_lru_pruning(tmp_path):
    db_file = tmp_path / "cache.db"
    cache = ResponseCache(CacheConfig(enabled=True, db_path=str(db_file), ttl_seconds=0, max_entries=2))
    cache.put("k1", "m", "m", "low", "one", "", "stop")
    cache.put("k2", "m", "m", "low", "two", "", "stop")
    with sqlite3.connect(db_file) as conn:
        conn.execute("UPDATE responses SET last_hit_at = '2026-01-01 00:00:01' WHERE cache_key = 'k1'")
        conn.execute("UPDATE responses SET last_hit_at = '2026-01-01 00:00:02' WHERE cache_key = 'k2'")
        conn.commit()
    # Touch k1 so k2 becomes the oldest
    assert cache.get("k1") is not None
    cache.put("k3", "m", "m", "low", "three", "", "stop")
    assert cache.get("k1") is not None
    assert cache.get("k3") is not None
    assert cache.get("k2") is None


def test_singleflight_serializes_same_key(tmp_path):
    cache = ResponseCache(CacheConfig(enabled=True, db_path=str(tmp_path / "cache.db")))
    order = []

    async def runner():
        async def worker(name, delay):
            async with cache.singleflight("same"):
                order.append(f"start-{name}")
                await asyncio.sleep(delay)
                order.append(f"end-{name}")

        await asyncio.gather(worker("a", 0.03), worker("b", 0.01))

    asyncio.run(runner())
    assert order in (["start-a", "end-a", "start-b", "end-b"], ["start-b", "end-b", "start-a", "end-a"])
    assert cache._inflight == {}


def test_force_refresh_window_scoped_to_ip_and_key(tmp_path):
    cache = ResponseCache(CacheConfig(enabled=True, db_path=str(tmp_path / "cache.db"), force_refresh_window_seconds=120))
    assert cache.should_force_refresh("1.1.1.1", "k1") is False

    cache.record_response("1.1.1.1", "k1")
    assert cache.should_force_refresh("1.1.1.1", "k1") is True
    assert cache.should_force_refresh("2.2.2.2", "k1") is False
    assert cache.should_force_refresh("1.1.1.1", "k2") is False

    # Simulate window expiry
    cache._last_returned[("1.1.1.1", "k1")] -= 121
    assert cache.should_force_refresh("1.1.1.1", "k1") is False


def test_force_refresh_disabled_when_window_zero(tmp_path):
    cache = ResponseCache(CacheConfig(enabled=True, db_path=str(tmp_path / "cache.db"), force_refresh_window_seconds=0))
    cache.record_response("1.1.1.1", "k1")
    assert cache.should_force_refresh("1.1.1.1", "k1") is False
