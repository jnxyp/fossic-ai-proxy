from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, Optional

import yaml

from glossary import GlossaryLoader, make_glossary_loader
from logger import get_logger
from lookup import DraftLoader, valid_file
from thinking import THINKING_MODE_ALLOWED_EFFORTS

log = get_logger()
PROMPTS_DIR = Path("prompts")

VALID_GLOSSARY_MODES = ("system_message", "translation_options")
VALID_PROMPT_POSITIONS = ("system", "user_prefix")
VALID_MAX_TOKENS_FIELDS = ("max_tokens", "max_completion_tokens")


@dataclass
class UpstreamConfig:
    id: str
    url: str
    api_key: str
    available_models: list[str] = field(default_factory=list)


@dataclass
class ApiKeyConfig:
    name: str
    key: str


@dataclass
class LimitsConfig:
    max_user_messages: Optional[int] = None
    max_chars: Optional[int] = None
    cors_origins: list[str] = field(default_factory=list)
    allowed_referers: list[str] = field(default_factory=list)


@dataclass
class CacheConfig:
    enabled: bool = True
    db_path: str = "data/cache.db"
    ttl_seconds: int = 0  # 0 = never expire
    max_entries: int = 0  # 0 = unlimited
    force_refresh_window_seconds: int = 120  # same IP repeat within window forces refresh; 0 = disabled


@dataclass
class ModelConfig:
    id: str
    upstream_id: str = ""
    upstream_model: str = ""
    owned_by: str = "fossic"
    system_prompt: str = ""
    system_prompt_position: Literal["system", "user_prefix"] = "system"
    glossary: Optional[GlossaryLoader] = None
    glossary_mode: Literal["system_message", "translation_options"] = "system_message"
    thinking_mode: str = "none"
    default_reasoning_effort: Optional[str] = None
    allowed_reasoning_efforts: Optional[tuple[str, ...]] = None
    max_tokens_field: Literal["max_tokens", "max_completion_tokens"] = "max_tokens"
    default_max_tokens: Optional[int] = None
    force_non_stream: bool = False
    include_thoughts: bool = False
    thinking_heartbeat: bool = False
    extra_body: dict = field(default_factory=dict)
    upstream: UpstreamConfig = field(init=False, repr=False)
    kind: Literal["upstream", "draft_lookup"] = "upstream"
    draft_file: Path | None = None
    project_id: int | None = None
    game_version: str | None = None
    allowed_files: tuple[str, ...] = ()
    fallback_model: str | None = None
    fallback_on_miss: bool = False
    fallback_on_stale: bool = False
    draft_loader: DraftLoader | None = field(init=False, default=None, repr=False)

    @property
    def needs_thinking_notice(self) -> bool:
        return self.thinking_mode in ("none", "openai_effort") or self.thinking_heartbeat


@dataclass
class AppConfig:
    upstreams: dict[str, UpstreamConfig]
    models: dict[str, ModelConfig]
    api_keys: dict[str, ApiKeyConfig]
    limits: LimitsConfig = field(default_factory=LimitsConfig)
    cache: CacheConfig = field(default_factory=CacheConfig)
    log_level: str = "info"


def _load_glossary(entry: dict, name: str) -> Optional[GlossaryLoader]:
    glossary_file = entry.get("glossary_file")
    if not glossary_file:
        return None
    loader = make_glossary_loader(glossary_file)
    log.info(f"model '{name}' glossary registered: {glossary_file} (loaded on first use)")
    return loader


def _load_prompt(entry: dict, name: str, base_dir: Path) -> str:
    prompt_file = entry.get("system_prompt_file")
    if prompt_file:
        file_path = base_dir / PROMPTS_DIR / prompt_file
        if not file_path.exists():
            file_path = PROMPTS_DIR / prompt_file
        if not file_path.exists():
            raise ValueError(f"Model '{name}' system_prompt_file '{prompt_file}' not found")
        return file_path.read_text(encoding="utf-8").strip()
    return entry.get("system_prompt", "")


def _load_draft_model(entry: dict, base_dir: Path) -> ModelConfig:
    mid = entry["id"]
    for key in ("draft_file", "game_version"):
        if not isinstance(entry.get(key), str) or not entry[key].strip():
            raise ValueError(f"Model '{mid}' requires a non-empty {key}")
    project = entry.get("project_id")
    if type(project) is not int or project <= 0:
        raise ValueError(f"Model '{mid}' requires a positive integer project_id")
    files = entry.get("allowed_files")
    if not isinstance(files, list) or not files or not all(map(valid_file, files)) or len(set(files)) != len(files):
        raise ValueError(f"Model '{mid}' requires unique relative paths in allowed_files")
    fallback = entry.get("fallback_model")
    if fallback is not None and (not isinstance(fallback, str) or not fallback.strip()):
        raise ValueError(f"Model '{mid}' has invalid fallback_model")
    for key in ("fallback_on_miss", "fallback_on_stale"):
        flag = entry.get(key, False)
        if not isinstance(flag, bool) or (flag and not fallback):
            raise ValueError(f"Model '{mid}' requires boolean {key} and a fallback_model when enabled")
    path = base_dir / entry["draft_file"]
    model = ModelConfig(
        id=mid, kind="draft_lookup", owned_by=entry.get("owned_by") or "fossic",
        draft_file=path, project_id=project, game_version=entry["game_version"],
        allowed_files=tuple(files), fallback_model=fallback,
        fallback_on_miss=entry.get("fallback_on_miss", False),
        fallback_on_stale=entry.get("fallback_on_stale", False),
    )
    model.draft_loader = DraftLoader(path, project, entry["game_version"], model.allowed_files)
    return model


def load_config(path: str = "config.yaml") -> AppConfig:
    cfg_path = Path(path)
    raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    base_dir = cfg_path.resolve().parent

    upstreams: dict[str, UpstreamConfig] = {}
    for u in raw.get("upstreams", []):
        uid = u["id"]
        if uid in upstreams:
            raise ValueError(f"Duplicate upstream id '{uid}'")
        upstreams[uid] = UpstreamConfig(
            id=uid,
            url=u["url"],
            api_key=u["api_key"],
            available_models=list(u.get("available_models") or []),
        )

    models: dict[str, ModelConfig] = {}
    for m in raw.get("models", []):
        mid = m["id"]
        if mid in models:
            raise ValueError(f"Duplicate model id '{mid}'")

        kind = m.get("kind", "upstream")
        if kind == "draft_lookup":
            models[mid] = _load_draft_model(m, base_dir)
            continue
        if kind != "upstream":
            raise ValueError(f"Model '{mid}' has invalid kind '{kind}'")
        upstream_id = m["upstream_id"]
        if upstream_id not in upstreams:
            raise ValueError(f"Model '{mid}' references unknown upstream_id '{upstream_id}'")

        glossary_mode = m.get("glossary_mode", "system_message")
        if glossary_mode not in VALID_GLOSSARY_MODES:
            raise ValueError(f"Model '{mid}' has invalid glossary_mode '{glossary_mode}'")

        prompt_pos = m.get("system_prompt_position", "system")
        if prompt_pos not in VALID_PROMPT_POSITIONS:
            raise ValueError(f"Model '{mid}' has invalid system_prompt_position '{prompt_pos}'")

        max_tokens_field = m.get("max_tokens_field", "max_tokens")
        if max_tokens_field not in VALID_MAX_TOKENS_FIELDS:
            raise ValueError(f"Model '{mid}' has invalid max_tokens_field '{max_tokens_field}'")

        thinking_mode = m.get("thinking_mode", "none")
        if thinking_mode not in THINKING_MODE_ALLOWED_EFFORTS:
            raise ValueError(f"Model '{mid}' has invalid thinking_mode '{thinking_mode}'")

        mode_allowed = THINKING_MODE_ALLOWED_EFFORTS[thinking_mode]
        raw_allowed = m.get("allowed_reasoning_efforts")
        if raw_allowed is not None:
            allowed_efforts = tuple(str(x).strip().lower() for x in raw_allowed)
            for eff in allowed_efforts:
                if eff not in mode_allowed:
                    raise ValueError(
                        f"Model '{mid}' allowed_reasoning_efforts value '{eff}' "
                        f"is invalid for thinking_mode '{thinking_mode}'"
                    )
        else:
            allowed_efforts = None

        effective_allowed = allowed_efforts if allowed_efforts is not None else mode_allowed
        default_effort = m.get("default_reasoning_effort")
        if default_effort is not None:
            default_effort = str(default_effort).strip().lower()
            if thinking_mode == "none":
                raise ValueError(f"Model '{mid}' with thinking_mode='none' cannot set default_reasoning_effort")
            if default_effort not in effective_allowed:
                raise ValueError(
                    f"Model '{mid}' default_reasoning_effort='{default_effort}' "
                    f"must be one of: {', '.join(effective_allowed)}"
                )

        model = ModelConfig(
            id=mid,
            upstream_id=upstream_id,
            upstream_model=m.get("upstream_model") or mid,
            owned_by=m.get("owned_by") or upstream_id,
            system_prompt=_load_prompt(m, mid, base_dir),
            system_prompt_position=prompt_pos,
            glossary=_load_glossary(m, mid),
            glossary_mode=glossary_mode,
            thinking_mode=thinking_mode,
            default_reasoning_effort=default_effort,
            allowed_reasoning_efforts=allowed_efforts,
            max_tokens_field=max_tokens_field,
            default_max_tokens=m.get("default_max_tokens"),
            force_non_stream=bool(m.get("force_non_stream", False)),
            include_thoughts=bool(m.get("include_thoughts", False)),
            thinking_heartbeat=bool(m.get("thinking_heartbeat", False)),
            extra_body=dict(m.get("extra_body") or {}),
        )
        model.upstream = upstreams[upstream_id]
        models[mid] = model

    for model in models.values():
        if model.fallback_model:
            target = models.get(model.fallback_model)
            if target is None or target.kind != "upstream":
                raise ValueError(
                    f"Model '{model.id}' fallback_model '{model.fallback_model}' must reference an upstream model"
                )

    if not models:
        raise ValueError("Configuration must define at least one model")

    api_keys: dict[str, ApiKeyConfig] = {}
    seen_names: set[str] = set()
    for entry in raw.get("api_keys", []):
        name = str(entry.get("name") or "").strip()
        key = str(entry.get("key") or "").strip()
        if not name or not key:
            raise ValueError("Every api_keys entry must define non-empty 'name' and 'key'")
        if name in seen_names:
            raise ValueError(f"Duplicate api_keys name '{name}'")
        if key in api_keys:
            raise ValueError(f"Duplicate api_keys key for '{name}'")
        seen_names.add(name)
        api_keys[key] = ApiKeyConfig(name=name, key=key)

    if not api_keys:
        raise ValueError("Configuration must define at least one api_keys entry")

    raw_limits = raw.get("limits") or {}
    limits = LimitsConfig(
        max_user_messages=raw_limits.get("max_user_messages"),
        max_chars=raw_limits.get("max_chars"),
        cors_origins=list(raw_limits.get("cors_origins") or []),
        allowed_referers=list(raw_limits.get("allowed_referers") or []),
    )

    raw_cache = raw.get("cache") or {}
    ttl_seconds = int(raw_cache.get("ttl_seconds", 0))
    max_entries = int(raw_cache.get("max_entries", 0))
    force_refresh_window_seconds = int(raw_cache.get("force_refresh_window_seconds", 120))
    if ttl_seconds < 0:
        raise ValueError("cache.ttl_seconds must be >= 0")
    if max_entries < 0:
        raise ValueError("cache.max_entries must be >= 0")
    if force_refresh_window_seconds < 0:
        raise ValueError("cache.force_refresh_window_seconds must be >= 0")
    cache = CacheConfig(
        enabled=bool(raw_cache.get("enabled", True)),
        db_path=str(raw_cache.get("db_path", "data/cache.db")),
        ttl_seconds=ttl_seconds,
        max_entries=max_entries,
        force_refresh_window_seconds=force_refresh_window_seconds,
    )

    log_level = str(raw.get("log_level", "info"))
    log.info(
        f"loaded {len(api_keys)} api_key(s), {len(models)} model(s), "
        f"{len(upstreams)} upstream(s), cache={'on' if cache.enabled else 'off'}, "
        f"log_level={log_level.upper()}"
    )
    return AppConfig(
        upstreams=upstreams,
        models=models,
        api_keys=api_keys,
        limits=limits,
        cache=cache,
        log_level=log_level,
    )
