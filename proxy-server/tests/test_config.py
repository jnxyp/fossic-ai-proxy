"""Tests for v2 configuration loader and validation."""
from __future__ import annotations

import pytest

import config as config_module
from tests.conftest import write_yaml


BASE_CONFIG = """
    upstreams:
      - id: up1
        url: https://example.com/v1/chat/completions
        api_key: sk-up
        available_models: [m1]
    models:
      - id: m1
        upstream_id: up1
        system_prompt: "hello"
        thinking_mode: openai_effort
        default_reasoning_effort: low
        max_tokens_field: max_completion_tokens
        default_max_tokens: 16384
    api_keys:
      - name: main
        key: sk-key-1
      - name: test
        key: sk-key-2
    limits:
      max_user_messages: 1
      max_chars: 10000
      cors_origins: ["https://paratranz.cn"]
      allowed_referers: ["https://paratranz.cn/"]
    cache:
      enabled: true
      db_path: data/cache.db
      ttl_seconds: 3600
      max_entries: 100
"""


def test_load_valid_config(tmp_path):
    cfg = config_module.load_config(write_yaml(tmp_path, BASE_CONFIG))
    assert list(cfg.upstreams.keys()) == ["up1"]
    assert list(cfg.models.keys()) == ["m1"]
    assert cfg.models["m1"].upstream_model == "m1"
    assert cfg.models["m1"].max_tokens_field == "max_completion_tokens"
    assert cfg.api_keys["sk-key-1"].name == "main"
    assert cfg.api_keys["sk-key-2"].name == "test"
    assert cfg.cache.enabled is True
    assert cfg.cache.ttl_seconds == 3600
    assert cfg.cache.max_entries == 100


def test_duplicate_api_key_rejected(tmp_path):
    bad = BASE_CONFIG.replace("key: sk-key-2", "key: sk-key-1")
    with pytest.raises(ValueError, match="Duplicate api_keys key"):
        config_module.load_config(write_yaml(tmp_path, bad))


def test_duplicate_api_key_name_rejected(tmp_path):
    bad = BASE_CONFIG.replace("name: test", "name: main")
    with pytest.raises(ValueError, match="Duplicate api_keys name"):
        config_module.load_config(write_yaml(tmp_path, bad))


def test_unknown_upstream_rejected(tmp_path):
    bad = BASE_CONFIG.replace("upstream_id: up1", "upstream_id: missing")
    with pytest.raises(ValueError, match="unknown upstream_id"):
        config_module.load_config(write_yaml(tmp_path, bad))


def test_invalid_default_reasoning_effort_rejected(tmp_path):
    bad = BASE_CONFIG.replace("default_reasoning_effort: low", "default_reasoning_effort: none")
    with pytest.raises(ValueError, match="default_reasoning_effort"):
        config_module.load_config(write_yaml(tmp_path, bad))


def test_invalid_allowed_reasoning_effort_rejected(tmp_path):
    bad = BASE_CONFIG.replace(
        "thinking_mode: openai_effort",
        "thinking_mode: openai_effort\n        allowed_reasoning_efforts: [low, invalid]",
    )
    with pytest.raises(ValueError, match="allowed_reasoning_efforts"):
        config_module.load_config(write_yaml(tmp_path, bad))


def test_missing_prompt_file_rejected(tmp_path):
    bad = BASE_CONFIG.replace('system_prompt: "hello"', "system_prompt_file: nope.txt")
    with pytest.raises(ValueError, match="system_prompt_file"):
        config_module.load_config(write_yaml(tmp_path, bad))


def test_negative_cache_settings_rejected(tmp_path):
    bad = BASE_CONFIG.replace("ttl_seconds: 3600", "ttl_seconds: -1")
    with pytest.raises(ValueError, match="ttl_seconds"):
        config_module.load_config(write_yaml(tmp_path, bad))


def test_example_config_is_valid():
    cfg = config_module.load_config("config.yaml.example")
    assert set(cfg.models.keys()) == {
        "starsector-story-draft",
        "qwen4-max",
        "glm-5.4",
        "deepseek-flash",
        "gpt-6.3-astra",
        "gemini-4-neon",
        "gemini-4-carbon",
        "kimi-k3.1-pro",
    }
    assert set(cfg.upstreams) == {m.upstream_id for m in cfg.models.values() if m.kind == "upstream"}
    assert cfg.log_level == "info"
    assert cfg.cache.ttl_seconds == 0
    assert cfg.cache.max_entries == 0
    assert cfg.cache.force_refresh_window_seconds == 120
    expected_defaults = {
        "starsector-story-draft": None,
        "gemini-4-carbon": "low",
        "gemini-4-neon": "medium",
    }
    for mid, model in cfg.models.items():
        assert model.default_reasoning_effort == expected_defaults.get(mid, "high")
        if model.kind == "upstream":
            assert model.glossary.human.path.name == "starsector-terms.json"
            assert model.glossary.virtual.path.name == "starsector-entities.json"


def test_cache_defaults_never_expire(tmp_path):
    minimal = BASE_CONFIG.split("    cache:")[0]
    cfg = config_module.load_config(write_yaml(tmp_path, minimal))
    assert cfg.cache.enabled is True
    assert cfg.cache.ttl_seconds == 0
    assert cfg.cache.max_entries == 0
    assert cfg.cache.force_refresh_window_seconds == 120
