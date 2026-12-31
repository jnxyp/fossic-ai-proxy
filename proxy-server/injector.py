from __future__ import annotations

from config import LimitsConfig, ModelConfig
from errors import OpenAIHTTPError
from thinking import RAW_THINKING_KEYS, apply_thinking


def validate_messages(body: dict, limits: LimitsConfig, *, single_user: bool = False) -> list[dict]:
    raw_messages = body.get("messages")
    if not isinstance(raw_messages, list) or not raw_messages:
        raise OpenAIHTTPError(
            status_code=400,
            message="messages must be a non-empty list.",
            error_type="invalid_request_error",
            code="invalid_messages",
        )

    for idx, msg in enumerate(raw_messages):
        if not isinstance(msg, dict) or not isinstance(msg.get("role"), str):
            raise OpenAIHTTPError(
                status_code=400,
                message=f"Message at index {idx} must be an object with a string 'role'.",
                error_type="invalid_request_error",
                code="invalid_messages",
            )
        if not isinstance(msg.get("content"), str):
            raise OpenAIHTTPError(
                status_code=400,
                message=f"Message at index {idx} must have plain text string 'content'.",
                error_type="invalid_request_error",
                code="unsupported_content_type",
            )

    if "n" in body and body["n"] is not None:
        n_val = body["n"]
        if isinstance(n_val, bool) or not isinstance(n_val, int) or n_val != 1:
            raise OpenAIHTTPError(
                status_code=400,
                message="Parameter 'n' must be 1 for this translation proxy.",
                error_type="invalid_request_error",
                code="unsupported_parameter",
            )

    for key in ("tools", "functions", "tool_choice", "function_call"):
        if body.get(key):
            raise OpenAIHTTPError(
                status_code=400,
                message=f"Parameter '{key}' is not supported by this translation proxy.",
                error_type="invalid_request_error",
                code="unsupported_parameter",
            )

    user_msg_count = sum(m["role"] == "user" for m in raw_messages)
    if limits.max_user_messages is not None and user_msg_count > limits.max_user_messages:
        raise OpenAIHTTPError(
            status_code=400,
            message=f"Too many user messages: {user_msg_count} (max {limits.max_user_messages}).",
            error_type="invalid_request_error",
            code="too_many_messages",
        )

    if limits.max_chars is not None:
        total_chars = sum(len(m["content"]) for m in raw_messages)
        if total_chars > limits.max_chars:
            raise OpenAIHTTPError(
                status_code=400,
                message=f"Request too long: {total_chars} chars (max {limits.max_chars}).",
                error_type="invalid_request_error",
                code="request_too_long",
            )

    if single_user and user_msg_count != 1:
        raise OpenAIHTTPError(400, "Draft lookup requires exactly one user message.", code="invalid_messages")
    return raw_messages


def inject(body: dict, model: ModelConfig, limits: LimitsConfig) -> tuple[dict, str | None]:
    """
    1. Validate request limits (user message count, total char count).
    2. Strip all client role=system messages.
    3. Inject model system_prompt and matched glossary terms.
    4. Merge model.extra_body, normalize max_tokens field and reasoning_effort.
    5. Force upstream_model.
    Returns (upstream_body, effective_reasoning_effort).
    """
    raw_messages = validate_messages(body, limits)
    messages = [dict(m) for m in raw_messages if m.get("role") != "system"]

    glossary_system_text: str | None = None
    glossary_terms: list[dict] | None = None
    if model.glossary:
        user_text = " ".join(
            m["content"]
            for m in messages
            if m.get("role") == "user" and isinstance(m.get("content"), str)
        )
        matches = model.glossary.find_matches(user_text)
        if matches:
            if model.glossary_mode == "translation_options":
                seen: set[str] = set()
                glossary_terms = []
                for term in matches:
                    for form in term.all_forms():
                        if form not in seen:
                            glossary_terms.append({"source": form, "target": term.chinese})
                            seen.add(form)
            else:
                glossary_system_text = model.glossary.build_system_message(matches)

    if model.system_prompt_position == "user_prefix":
        parts = [p for p in (model.system_prompt, glossary_system_text) if p]
        if parts:
            prefix = "\n\n".join(parts)
            for i, msg in enumerate(messages):
                if msg.get("role") == "user" and isinstance(msg.get("content"), str):
                    messages[i] = {**msg, "content": f"{prefix}\n\n{msg['content']}"}
                    break
            else:
                messages = [{"role": "system", "content": prefix}] + messages
    else:
        parts = [p for p in (model.system_prompt, glossary_system_text) if p]
        if parts:
            messages = [{"role": "system", "content": "\n\n".join(parts)}] + messages

    excluded = {"messages", "model", *RAW_THINKING_KEYS}
    result = {k: v for k, v in body.items() if k not in excluded}

    # Merge static extra_body defaults (model config wins on conflicts)
    for k, v in model.extra_body.items():
        if k == "translation_options" and isinstance(v, dict):
            merged_to = dict(result.get("translation_options") or {})
            merged_to.update(v)
            result["translation_options"] = merged_to
        else:
            result[k] = v

    if glossary_terms is not None:
        result["translation_options"] = {
            **dict(result.get("translation_options") or {}),
            "terms": glossary_terms,
        }

    # Normalize and enforce hard cap on max_tokens vs max_completion_tokens
    other_tokens_field = (
        "max_tokens" if model.max_tokens_field == "max_completion_tokens" else "max_completion_tokens"
    )
    requested_tokens = result.get(model.max_tokens_field)
    if requested_tokens is None:
        requested_tokens = result.get(other_tokens_field)
    result.pop(other_tokens_field, None)
    if requested_tokens is not None:
        if isinstance(requested_tokens, bool) or not isinstance(requested_tokens, int) or requested_tokens < 1:
            raise OpenAIHTTPError(
                status_code=400,
                message=f"'{model.max_tokens_field}' must be a positive integer.",
                error_type="invalid_request_error",
                code="invalid_max_tokens",
            )
        if model.default_max_tokens is not None and requested_tokens > model.default_max_tokens:
            raise OpenAIHTTPError(
                status_code=400,
                message=(
                    f"Requested output limit {requested_tokens} exceeds maximum allowed "
                    f"{model.default_max_tokens} for model '{model.id}'."
                ),
                error_type="invalid_request_error",
                code="max_tokens_exceeded",
            )
        result[model.max_tokens_field] = requested_tokens
    elif model.default_max_tokens is not None:
        result[model.max_tokens_field] = model.default_max_tokens

    # Normalize thinking / reasoning_effort
    effective_effort = apply_thinking(result, model, body.get("reasoning_effort"))

    result["model"] = model.upstream_model
    result["messages"] = messages
    return result, effective_effort
