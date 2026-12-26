"""Tests for proxy formatting helpers."""
from __future__ import annotations

from cache import CacheEntry
from proxy import format_hit_meta, format_miss_meta
from tests.conftest import make_model


def test_meta_formatting():
    model = make_model(mid="qwen4-max", upstream_model="qwen4-max")
    miss_text = format_miss_meta(model, "high")
    assert "[缓存未命中]" in miss_text
    assert "qwen4-max" in miss_text
    assert "high" in miss_text

    refresh_text = format_miss_meta(model, "high", cache_status="REFRESH", refresh_window_seconds=120)
    assert "[强制重译]" in refresh_text
    assert "120 秒" in refresh_text

    bypass_text = format_miss_meta(model, "high", cache_status="BYPASS")
    assert "[跳过缓存]" in bypass_text

    disabled_text = format_miss_meta(model, "high", cache_status="DISABLED")
    assert "[缓存未启用]" in disabled_text

    entry = CacheEntry(
        cache_key="abc",
        model_id="qwen4-max",
        upstream_model="qwen4-max",
        reasoning_effort="low",
        content="你好",
        reasoning_content="",
        finish_reason="stop",
        usage=None,
        created_at="2026-12-26 14:00:00",
        last_hit_at="2026-12-26 14:01:00",
        hit_count=1,
    )
    hit_text = format_hit_meta(entry)
    assert "[缓存命中]" in hit_text
    assert "qwen4-max" in hit_text
    assert "2026-12-26 14:00:00" in hit_text
