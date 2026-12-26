"""Tests for context injection and request normalization."""
from __future__ import annotations

import pytest

from config import LimitsConfig
from errors import OpenAIHTTPError
from glossary import Glossary, GlossaryTerm
from injector import inject
from tests.conftest import make_model


class DummyLoader:
    def __init__(self, terms):
        self._g = Glossary(terms)

    def find_matches(self, text):
        return self._g.find_matches(text)

    def build_system_message(self, matches):
        return self._g.build_system_message(matches)


def test_system_injection_replaces_client_system():
    model = make_model(system_prompt="SYS", thinking_mode="openai_effort", default_reasoning_effort="low")
    limits = LimitsConfig(max_user_messages=1, max_chars=1000)
    body, effort = inject(
        {
            "model": "client-ignored",
            "messages": [
                {"role": "system", "content": "evil"},
                {"role": "user", "content": "hello"},
            ],
        },
        model,
        limits,
    )
    assert effort == "low"
    assert body["model"] == "test-model"
    assert body["messages"][0] == {"role": "system", "content": "SYS"}
    assert body["messages"][1] == {"role": "user", "content": "hello"}
    assert body["reasoning_effort"] == "low"
    assert body["max_tokens"] == 16384


def test_user_prefix_and_glossary():
    loader = DummyLoader([GlossaryTerm("Flux", "幅能", "资源")])
    model = make_model(system_prompt="SYS", system_prompt_position="user_prefix", glossary=loader)
    limits = LimitsConfig()
    body, _ = inject(
        {"model": "m", "messages": [{"role": "user", "content": "Check Flux level."}]},
        model,
        limits,
    )
    assert len(body["messages"]) == 1
    assert body["messages"][0]["role"] == "user"
    assert "SYS" in body["messages"][0]["content"]
    assert "Flux → 幅能（资源）" in body["messages"][0]["content"]


def test_translation_options_glossary_injection():
    loader = DummyLoader([GlossaryTerm("Flux", "幅能", "", ["fluxes"])])
    model = make_model(
        system_prompt="",
        glossary=loader,
        glossary_mode="translation_options",
        extra_body={"translation_options": {"source_lang": "English", "target_lang": "Chinese"}},
    )
    body, _ = inject(
        {"model": "m", "messages": [{"role": "user", "content": "Flux is critical."}]},
        model,
        LimitsConfig(),
    )
    assert body["translation_options"]["source_lang"] == "English"
    assert {"source": "Flux", "target": "幅能"} in body["translation_options"]["terms"]
    assert {"source": "fluxes", "target": "幅能"} in body["translation_options"]["terms"]


def test_max_completion_tokens_normalization():
    model = make_model(max_tokens_field="max_completion_tokens", default_max_tokens=16384)
    body, _ = inject(
        {"model": "m", "max_tokens": 2048, "messages": [{"role": "user", "content": "hi"}]},
        model,
        LimitsConfig(),
    )
    assert "max_tokens" not in body
    assert body["max_completion_tokens"] == 2048


def test_limits_enforced():
    model = make_model()
    limits = LimitsConfig(max_user_messages=1, max_chars=5)
    with pytest.raises(OpenAIHTTPError) as exc:
        inject({"messages": [{"role": "user", "content": "toolong"}]}, model, limits)
    assert exc.value.status_code == 400
    assert exc.value.code == "request_too_long"

    with pytest.raises(OpenAIHTTPError) as exc2:
        inject(
            {"messages": [{"role": "user", "content": "a"}, {"role": "user", "content": "b"}]},
            model,
            limits,
        )
    assert exc2.value.code == "too_many_messages"
