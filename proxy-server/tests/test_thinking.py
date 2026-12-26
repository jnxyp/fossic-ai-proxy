"""Tests for thinking/reasoning_effort normalization."""
from __future__ import annotations

import pytest

from errors import OpenAIHTTPError
from tests.conftest import make_model
from thinking import apply_thinking


def test_qwen_none_disables_thinking():
    model = make_model(thinking_mode="qwen", default_reasoning_effort="low")
    payload = {"thinking": {"type": "enabled"}, "thinking_budget": 999}
    eff = apply_thinking(payload, model, "none")
    assert eff == "none"
    assert payload == {"enable_thinking": False}


def test_qwen_low_uses_reasoning_effort():
    model = make_model(thinking_mode="qwen", default_reasoning_effort="low")
    payload = {"enable_thinking": False}
    eff = apply_thinking(payload, model, "high")
    assert eff == "high"
    assert payload == {"reasoning_effort": "high"}


def test_deepseek_disabled_and_enabled():
    model = make_model(thinking_mode="deepseek", default_reasoning_effort="low")
    p1 = {}
    assert apply_thinking(p1, model, "none") == "none"
    assert p1 == {"thinking": {"type": "disabled"}}

    p2 = {}
    assert apply_thinking(p2, model, "max") == "max"
    assert p2 == {"thinking": {"type": "enabled"}, "reasoning_effort": "max"}


def test_glm_always_on_rejects_none():
    model = make_model(thinking_mode="glm_always_on", default_reasoning_effort="low")
    with pytest.raises(OpenAIHTTPError) as exc:
        apply_thinking({}, model, "none")
    assert exc.value.status_code == 400
    assert exc.value.code == "unsupported_reasoning_effort"

    payload = {}
    assert apply_thinking(payload, model, None) == "low"
    assert payload == {"thinking": {"type": "enabled"}, "reasoning_effort": "low"}


def test_openai_effort_rejects_none():
    model = make_model(thinking_mode="openai_effort", default_reasoning_effort="low")
    with pytest.raises(OpenAIHTTPError) as exc:
        apply_thinking({}, model, "none")
    assert exc.value.status_code == 400

    payload = {}
    assert apply_thinking(payload, model, "xhigh") == "xhigh"
    assert payload == {"reasoning_effort": "xhigh"}


def test_gemini_carbon_allowed_efforts_override():
    model = make_model(
        thinking_mode="gemini_effort",
        allowed_reasoning_efforts=("low", "medium", "high"),
        default_reasoning_effort="low",
    )
    with pytest.raises(OpenAIHTTPError) as exc:
        apply_thinking({}, model, "xhigh")
    assert exc.value.status_code == 400

    payload = {}
    assert apply_thinking(payload, model, "medium") == "medium"
    assert payload == {"reasoning_effort": "medium"}


def test_gemini_include_thoughts_uses_thinking_config_only():
    model = make_model(
        thinking_mode="gemini_effort",
        allowed_reasoning_efforts=("low", "medium", "high"),
        default_reasoning_effort="low",
        include_thoughts=True,
    )
    payload = {"reasoning_effort": "high"}
    assert apply_thinking(payload, model, "medium") == "medium"
    assert "reasoning_effort" not in payload
    assert payload["extra_body"] == {
        "google": {
            "thinking_config": {
                "thinking_level": "medium",
                "include_thoughts": True,
            }
        }
    }


def test_none_mode_strips_all_thinking_fields():
    model = make_model(thinking_mode="none")
    payload = {
        "reasoning_effort": "high",
        "enable_thinking": True,
        "thinking": {"type": "enabled"},
        "thinking_budget": 1000,
    }
    assert apply_thinking(payload, model, "high") is None
    assert payload == {}


def test_kimi_effort_supports_none_low_high_max():
    model = make_model(thinking_mode="kimi_effort", default_reasoning_effort="high")
    for effort in ("none", "low", "high", "max"):
        payload = {}
        assert apply_thinking(payload, model, effort) == effort
        assert payload == {"reasoning_effort": effort}

    payload_default = {}
    assert apply_thinking(payload_default, model, None) == "high"
    assert payload_default == {"reasoning_effort": "high"}

    with pytest.raises(OpenAIHTTPError) as exc:
        apply_thinking({}, model, "xhigh")
    assert exc.value.status_code == 400
