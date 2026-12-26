from __future__ import annotations

from config import LimitsConfig, ModelConfig
from errors import OpenAIHTTPError
from thinking import RAW_THINKING_KEYS, apply_thinking


def inject(body: dict, model: ModelConfig, limits: LimitsConfig) -> tuple[dict, str | None]:
    """
    1. Validate request limits (user message count, total char count).
    2. Strip all client role=system messages.
    3. Inject model system_prompt and matched glossary terms.
    4. Merge model.extra_body, normalize max_tokens field and reasoning_effort.
    5. Force upstream_model.
    Returns (upstream_body, effective_reasoning_effort).
    """
    raw_messages = body.get("messages")
    if not isinstance(raw_messages, list) or not raw_messages:
        raise OpenAIHTTPError(
            status_code=400,
            message="messages must be a non-empty list.",
            error_type="invalid_request_error",
            code="invalid_messages",
        )

    if limits.max_user_messages is not None:
        user_msg_count = sum(1 for m in raw_messages if isinstance(m, dict) and m.get("role") == "user")
        if user_msg_count > limits.max_user_messages:
            raise OpenAIHTTPError(
                status_code=400,
                message=f"Too many user messages: {user_msg_count} (max {limits.max_user_messages}).",
                error_type="invalid_request_error",
                code="too_many_messages",
            )

    if limits.max_chars is not None:
        total_chars = sum(
            len(m.get("content", ""))
            for m in raw_messages
            if isinstance(m, dict) and isinstance(m.get("content"), str)
        )
        if total_chars > limits.max_chars:
            raise OpenAIHTTPError(
                status_code=400,
                message=f"Request too long: {total_chars} chars (max {limits.max_chars}).",
                error_type="invalid_request_error",
                code="request_too_long",
            )

    messages = [dict(m) for m in raw_messages if isinstance(m, dict) and m.get("role") != "system"]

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

    # Normalize max_tokens vs max_completion_tokens
    other_tokens_field = (
        "max_tokens" if model.max_tokens_field == "max_completion_tokens" else "max_completion_tokens"
    )
    requested_tokens = result.get(model.max_tokens_field)
    if requested_tokens is None:
        requested_tokens = result.get(other_tokens_field)
    result.pop(other_tokens_field, None)
    if requested_tokens is not None:
        result[model.max_tokens_field] = requested_tokens
    elif model.default_max_tokens is not None:
        result[model.max_tokens_field] = model.default_max_tokens

    # Normalize thinking / reasoning_effort
    effective_effort = apply_thinking(result, model, body.get("reasoning_effort"))

    result["model"] = model.upstream_model
    result["messages"] = messages
    return result, effective_effort
