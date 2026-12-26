"""Shared helpers for pytest suite."""
from __future__ import annotations

import textwrap
from pathlib import Path

from glossary import Glossary, GlossaryTerm
from cache import ResponseCache
from config import (
    ApiKeyConfig,
    AppConfig,
    CacheConfig,
    LimitsConfig,
    ModelConfig,
    UpstreamConfig,
)


def make_upstream(uid: str = "up1", url: str = "https://upstream.test/v1/chat/completions", api_key: str = "sk-up") -> UpstreamConfig:
    return UpstreamConfig(id=uid, url=url, api_key=api_key, available_models=[])


def make_model(
    mid: str = "test-model",
    upstream: UpstreamConfig | None = None,
    upstream_model: str | None = None,
    system_prompt: str = "You are a translator.",
    system_prompt_position: str = "system",
    glossary=None,
    glossary_mode: str = "system_message",
    thinking_mode: str = "none",
    default_reasoning_effort: str | None = None,
    allowed_reasoning_efforts: tuple[str, ...] | None = None,
    max_tokens_field: str = "max_tokens",
    default_max_tokens: int | None = 16384,
    force_non_stream: bool = False,
    include_thoughts: bool = False,
    thinking_heartbeat: bool = False,
    extra_body: dict | None = None,
) -> ModelConfig:
    up = upstream or make_upstream()
    m = ModelConfig(
        id=mid,
        upstream_id=up.id,
        upstream_model=upstream_model or mid,
        owned_by=up.id,
        system_prompt=system_prompt,
        system_prompt_position=system_prompt_position,
        glossary=glossary,
        glossary_mode=glossary_mode,
        thinking_mode=thinking_mode,
        default_reasoning_effort=default_reasoning_effort,
        allowed_reasoning_efforts=allowed_reasoning_efforts,
        max_tokens_field=max_tokens_field,
        default_max_tokens=default_max_tokens,
        force_non_stream=force_non_stream,
        include_thoughts=include_thoughts,
        thinking_heartbeat=thinking_heartbeat,
        extra_body=dict(extra_body or {}),
    )
    m.upstream = up
    return m


def make_app_config(
    models: list[ModelConfig],
    api_keys: list[tuple[str, str]] | None = None,
    limits: LimitsConfig | None = None,
    cache: CacheConfig | None = None,
) -> AppConfig:
    upstreams = {m.upstream.id: m.upstream for m in models}
    keys = api_keys or [("main", "sk-client-1"), ("backup", "sk-client-2")]
    return AppConfig(
        upstreams=upstreams,
        models={m.id: m for m in models},
        api_keys={k: ApiKeyConfig(name=n, key=k) for n, k in keys},
        limits=limits or LimitsConfig(
            max_user_messages=1,
            max_chars=10000,
            cors_origins=["https://paratranz.cn"],
            allowed_referers=["https://paratranz.cn/"],
        ),
        cache=cache or CacheConfig(enabled=False),
        log_level="info",
    )


def write_yaml(tmp_path: Path, text: str) -> str:
    p = tmp_path / "config.yaml"
    p.write_text(textwrap.dedent(text), encoding="utf-8")
    return str(p)


def make_glossary(*entries: tuple[str, str, str]) -> Glossary:
    return Glossary([GlossaryTerm(english=e, chinese=c, notes=n) for e, c, n in entries])
