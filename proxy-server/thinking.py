from __future__ import annotations

from typing import TYPE_CHECKING

from errors import OpenAIHTTPError

if TYPE_CHECKING:
    from config import ModelConfig

THINKING_MODE_ALLOWED_EFFORTS: dict[str, tuple[str, ...]] = {
    "none": (),
    "qwen": ("none", "low", "high", "xhigh"),
    "deepseek": ("none", "low", "high", "max"),
    "glm_always_on": ("low", "high", "max"),
    "openai_effort": ("low", "medium", "high", "xhigh"),
    "gemini_effort": ("low", "medium", "high", "xhigh"),
    "kimi_effort": ("none", "low", "high", "max"),
}

RAW_THINKING_KEYS = (
    "thinking",
    "enable_thinking",
    "reasoning_effort",
    "thinking_budget",
    "reasoning",
)


def valid_efforts_for(model: ModelConfig) -> tuple[str, ...]:
    if model.allowed_reasoning_efforts is not None:
        return model.allowed_reasoning_efforts
    return THINKING_MODE_ALLOWED_EFFORTS[model.thinking_mode]


def resolve_reasoning_effort(model: ModelConfig, requested: object) -> str | None:
    """Validate and resolve the effective reasoning_effort for a model."""
    mode = model.thinking_mode
    if mode == "none":
        return None

    allowed = valid_efforts_for(model)
    if requested is None:
        return model.default_reasoning_effort

    if not isinstance(requested, str) or not requested.strip():
        raise OpenAIHTTPError(
            status_code=400,
            message=f"Invalid reasoning_effort for model '{model.id}'. Expected one of: {', '.join(allowed)}.",
            error_type="invalid_request_error",
            code="unsupported_reasoning_effort",
        )

    effort = requested.strip().lower()
    if effort not in allowed:
        raise OpenAIHTTPError(
            status_code=400,
            message=(
                f"Model '{model.id}' does not support reasoning_effort='{effort}'. "
                f"Supported values: {', '.join(allowed)}."
            ),
            error_type="invalid_request_error",
            code="unsupported_reasoning_effort",
        )
    return effort


def apply_thinking(payload: dict, model: ModelConfig, requested: object) -> str | None:
    """Strip raw thinking keys and apply normalized upstream parameters for model."""
    for key in RAW_THINKING_KEYS:
        payload.pop(key, None)

    effort = resolve_reasoning_effort(model, requested)
    mode = model.thinking_mode

    if mode == "none" or effort is None:
        return None

    if mode == "qwen":
        if effort == "none":
            payload["enable_thinking"] = False
        else:
            payload["reasoning_effort"] = effort
    elif mode == "deepseek":
        if effort == "none":
            payload["thinking"] = {"type": "disabled"}
        else:
            payload["thinking"] = {"type": "enabled"}
            payload["reasoning_effort"] = effort
    elif mode == "glm_always_on":
        payload["thinking"] = {"type": "enabled"}
        payload["reasoning_effort"] = effort
    elif mode == "gemini_effort":
        if model.include_thoughts:
            # Google OpenAI-compat rejects having both reasoning_effort and thinking_config.
            eb = dict(payload.get("extra_body") or {})
            google_cfg = dict(eb.get("google") or {})
            thinking_cfg = dict(google_cfg.get("thinking_config") or {})
            thinking_cfg["thinking_level"] = effort
            thinking_cfg["include_thoughts"] = True
            google_cfg["thinking_config"] = thinking_cfg
            eb["google"] = google_cfg
            payload["extra_body"] = eb
        else:
            payload["reasoning_effort"] = effort
    elif mode in ("openai_effort", "kimi_effort"):
        payload["reasoning_effort"] = effort

    return effort
