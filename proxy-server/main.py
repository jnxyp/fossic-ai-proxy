from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response, StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from starlette.exceptions import HTTPException as StarletteHTTPException

import db
from cache import ResponseCache, compute_cache_key
from config import ApiKeyConfig, AppConfig, ModelConfig, load_config
from errors import OpenAIHTTPError, error_response
from injector import inject, validate_messages
from logger import get_logger, set_level
from lookup import DraftResult, parse_request
from proxy import _usage_tokens, forward, serve_cached, serve_draft

log = get_logger()

app_config: AppConfig | None = None
response_cache: ResponseCache | None = None
bearer = HTTPBearer(auto_error=False)
_SERVER_START_TS = int(time.time())


@asynccontextmanager
async def lifespan(app: FastAPI):
    global app_config, response_cache
    db.init_db()
    app_config = load_config("config.yaml")
    set_level(app_config.log_level)
    response_cache = ResponseCache(app_config.cache)
    yield


app = FastAPI(title="fossic-ai-proxy", lifespan=lifespan)


def _get_client_ip(request: Request) -> str | None:
    xff = request.headers.get("x-forwarded-for", "")
    if xff:
        first = xff.split(",")[0].strip()
        if first:
            return first
    return request.client.host if request.client else None


def _cors_headers(origin: str) -> dict[str, str]:
    if app_config is None or not origin:
        return {}
    if origin in app_config.limits.cors_origins:
        return {
            "Access-Control-Allow-Origin": origin,
            "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
            "Access-Control-Allow-Headers": "Authorization, Content-Type, Cache-Control",
            "Access-Control-Expose-Headers": "X-Cache, X-Draft-Source, X-Draft-Release",
            "Vary": "Origin",
        }
    return {}


def get_api_key(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer),
) -> ApiKeyConfig:
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise OpenAIHTTPError(
            status_code=401,
            message="Missing or invalid Authorization header.",
            error_type="authentication_error",
            code="invalid_api_key",
        )
    if app_config is None:
        raise OpenAIHTTPError(500, "Server not initialized.", "server_error")
    api_key = app_config.api_keys.get(credentials.credentials)
    if api_key is None:
        raise OpenAIHTTPError(
            status_code=401,
            message="Invalid API key.",
            error_type="authentication_error",
            code="invalid_api_key",
        )
    return api_key


@app.exception_handler(OpenAIHTTPError)
async def openai_http_error(request: Request, exc: OpenAIHTTPError):
    return error_response(
        status_code=exc.status_code,
        message=exc.message,
        error_type=exc.error_type,
        code=exc.code,
        headers={**exc.headers, **_cors_headers(request.headers.get("origin", ""))},
    )


@app.exception_handler(StarletteHTTPException)
async def starlette_http_error(request: Request, exc: StarletteHTTPException):
    return error_response(
        status_code=exc.status_code,
        message=str(exc.detail),
        error_type="invalid_request_error",
        headers=_cors_headers(request.headers.get("origin", "")),
    )


@app.exception_handler(RequestValidationError)
async def validation_error(request: Request, exc: RequestValidationError):
    return error_response(
        status_code=400,
        message="Invalid request payload.",
        error_type="invalid_request_error",
        headers=_cors_headers(request.headers.get("origin", "")),
    )


@app.exception_handler(Exception)
async def internal_error(request: Request, exc: Exception):
    log.error(f"unhandled exception: {type(exc).__name__}: {exc}")
    return error_response(
        status_code=500,
        message="Internal Server Error",
        error_type="server_error",
        headers=_cors_headers(request.headers.get("origin", "")),
    )


@app.get("/healthz")
async def healthz():
    return {"status": "ok"}


def _preflight(request: Request) -> Response:
    origin = request.headers.get("origin", "")
    headers = _cors_headers(origin)
    if headers:
        headers["Access-Control-Max-Age"] = "86400"
        return Response(status_code=204, headers=headers)
    return Response(status_code=403)


@app.options("/v1/chat/completions")
async def chat_completions_preflight(request: Request):
    return _preflight(request)


@app.options("/v1/models")
@app.options("/models")
async def models_preflight(request: Request):
    return _preflight(request)


@app.get("/v1/models")
@app.get("/models")
async def list_models(
    request: Request,
    api_key: ApiKeyConfig = Depends(get_api_key),
):
    data = [
        {
            "id": model.id,
            "object": "model",
            "created": _SERVER_START_TS,
            "owned_by": model.owned_by,
        }
        for model in app_config.models.values()
    ]
    return JSONResponse(
        content={"object": "list", "data": data},
        status_code=200,
        headers=_cors_headers(request.headers.get("origin", "")),
    )


def _draft_error(result: DraftResult) -> OpenAIHTTPError:
    headers = {"X-Cache": "DISABLED", "X-Draft-Source": result.source}
    if result.release_id:
        headers["X-Draft-Release"] = result.release_id
    if result.source == "UNAVAILABLE":
        return OpenAIHTTPError(503, "离线译稿暂不可用。", "server_error", "draft_unavailable", headers)
    if result.source == "STALE":
        return OpenAIHTTPError(409, "词条原文已更新，离线稿已过期，请切换真实模型。",
                               code="draft_source_mismatch", headers=headers)
    return OpenAIHTTPError(404, "该词条暂无离线译稿，请切换真实模型。", code="draft_not_found", headers=headers)


def _fallback_notice(model: ModelConfig, result: DraftResult) -> str:
    if model.fallback_model:
        if result.source == "OUTSIDE":
            return "超出离线剧情译稿范围，"
        if result.source == "MISS" and model.fallback_on_miss:
            return "离线剧情译稿未收录，"
        if result.source == "STALE" and model.fallback_on_stale:
            return "离线剧情译稿原文已变更，"
    raise _draft_error(result)


@app.post("/v1/chat/completions")
async def chat_completions(
    request: Request,
    api_key: ApiKeyConfig = Depends(get_api_key),
):
    limits = app_config.limits
    if limits.allowed_referers:
        referer = request.headers.get("referer", "")
        if not any(referer.startswith(prefix) for prefix in limits.allowed_referers):
            log.warning(f"[{api_key.name}] blocked referer")
            raise OpenAIHTTPError(
                status_code=403,
                message="Referer not allowed.",
                error_type="permission_error",
                code="referer_not_allowed",
            )

    try:
        body = await request.json()
    except Exception:
        raise OpenAIHTTPError(400, "Invalid JSON body.", "invalid_request_error", "invalid_json")

    if not isinstance(body, dict):
        raise OpenAIHTTPError(400, "Request body must be a JSON object.", "invalid_request_error")

    requested_model = body.get("model")
    if not isinstance(requested_model, str) or not requested_model.strip():
        raise OpenAIHTTPError(
            status_code=400,
            message="Missing required 'model' field.",
            error_type="invalid_request_error",
            code="missing_model",
        )
    model_id = requested_model.strip()
    model = app_config.models.get(model_id)
    if model is None:
        raise OpenAIHTTPError(
            status_code=404,
            message=f"Model '{model_id}' not found. Available models: {', '.join(app_config.models)}.",
            error_type="invalid_request_error",
            code="model_not_found",
        )

    t0 = time.monotonic()
    effective_effort = None
    draft_result = None
    notice = ""
    client_stream = bool(body.get("stream", False))
    stream_options = body.get("stream_options")
    include_usage = bool(
        isinstance(stream_options, dict) and stream_options.get("include_usage")
    )

    messages = body.get("messages")
    input_chars = sum(
        len(m.get("content", ""))
        for m in (messages if isinstance(messages, list) else [])
        if isinstance(m, dict) and isinstance(m.get("content"), str)
    )

    def log_usage(
        cache_hit: bool,
        output_chars: int | None,
        status_code: int,
        usage: dict | None,
    ) -> None:
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        pt, ct = (0, 0) if model.kind == "draft_lookup" else _usage_tokens(usage)
        # Submit immediately; a detached coroutine may be cancelled before its first turn.
        asyncio.get_running_loop().run_in_executor(
            None, db.log_request, api_key.name, api_key.key, model.id, client_stream,
            input_chars, output_chars, elapsed_ms, status_code, cache_hit,
            effective_effort, pt, ct, draft_result,
        )

    headers = _cors_headers(request.headers.get("origin", ""))
    try:
        if model.kind == "draft_lookup":
            draft_result = "INVALID"
            headers["X-Cache"] = "DISABLED"
            messages = validate_messages(body, limits, single_user=True)
            file, key, original = parse_request(messages)
            result = await asyncio.to_thread(model.draft_loader.lookup, file, key, original)
            if result.source == "OUTSIDE" and not model.fallback_model:
                result = DraftResult("MISS")
            draft_result = result.source
            if result.draft is not None:
                log_usage(False, len(result.draft.translation), 200, None)
                response = serve_draft(model.id, result.draft, result.release_id, client_stream, include_usage)
                response.headers.update(headers)
                return response
            notice = _fallback_notice(model, result)
            model = app_config.models[model.fallback_model]
            draft_result = "FALLBACK"
            headers.pop("X-Cache")
            headers["X-Draft-Source"] = draft_result

        upstream_body, effective_effort = inject(body, model, limits)
        response = await _serve_upstream(
            request, api_key, model, upstream_body, effective_effort, client_stream,
            include_usage, input_chars, log_usage, notice,
        )
    except OpenAIHTTPError as exc:
        exc.headers.update(headers)
        log_usage(False, 0, exc.status_code, None)
        raise
    response.headers.update(headers)
    return response


async def _serve_upstream(
    request: Request, api_key: ApiKeyConfig, model: ModelConfig, upstream_body: dict,
    effective_effort: str | None, client_stream: bool, include_usage: bool, input_chars: int,
    log_usage, notice: str,
) -> Response:
    cache_control = request.headers.get("cache-control", "").lower()
    bypass_cache_read = "no-cache" in cache_control
    client_ip = _get_client_ip(request)
    cache_key = compute_cache_key(upstream_body)

    if response_cache is not None and response_cache.config.enabled:
        force_refresh = response_cache.should_force_refresh(client_ip, cache_key)
        refresh_window = response_cache.config.force_refresh_window_seconds

        if not bypass_cache_read and not force_refresh:
            cached = response_cache.get(cache_key)
            if cached is not None:
                response_cache.record_response(client_ip, cache_key)
                log.info(
                    f"[{api_key.name}] HIT {model.id} effort={effective_effort} "
                    f"stream={client_stream} key={cache_key[:12]}"
                )
                log_usage(True, len(cached.content), 200, cached.usage)
                return serve_cached(cached, client_stream, include_usage, model=model, notice=notice)

        # Singleflight prevents duplicate concurrent upstream calls for the same key.
        sf_cm = response_cache.singleflight(cache_key)
        await sf_cm.__aenter__()
        release_in_stream = False
        try:
            if not bypass_cache_read and not force_refresh:
                cached = response_cache.get(cache_key)
                if cached is not None:
                    response_cache.record_response(client_ip, cache_key)
                    log.info(
                        f"[{api_key.name}] HIT(sf) {model.id} effort={effective_effort} "
                        f"stream={client_stream} key={cache_key[:12]}"
                    )
                    log_usage(True, len(cached.content), 200, cached.usage)
                    return serve_cached(cached, client_stream, include_usage, model=model, notice=notice)

            if force_refresh:
                cache_status = "REFRESH"
            elif bypass_cache_read:
                cache_status = "BYPASS"
            else:
                cache_status = "MISS"

            log.info(
                f"[{api_key.name}] {cache_status} {model.id}->{model.upstream.id}/{model.upstream_model} "
                f"effort={effective_effort} stream={client_stream} chars={input_chars}"
            )

            def on_complete(
                content: str,
                reasoning_content: str,
                finish_reason: str | None,
                usage: dict | None,
                ok: bool,
                status_code: int,
            ) -> None:
                if ok:
                    response_cache.record_response(client_ip, cache_key)
                    if finish_reason == "stop" and content:
                        response_cache.put(
                            cache_key=cache_key,
                            model_id=model.id,
                            upstream_model=model.upstream_model,
                            reasoning_effort=effective_effort,
                            content=content,
                            reasoning_content=reasoning_content,
                            finish_reason=finish_reason,
                            usage=usage,
                        )
                log_usage(False, len(content) if content else 0, status_code, usage)

            resp = await forward(
                upstream_body=upstream_body,
                model=model,
                reasoning_effort=effective_effort,
                client_stream=client_stream,
                include_usage=include_usage,
                on_complete=on_complete,
                cache_status=cache_status,
                refresh_window_seconds=refresh_window,
                notice=notice,
            )
            if isinstance(resp, StreamingResponse):
                release_in_stream = True
                orig_iter = resp.body_iterator

                async def wrapped_stream():
                    try:
                        async for chunk in orig_iter:
                            yield chunk
                    finally:
                        await sf_cm.__aexit__(None, None, None)

                resp = StreamingResponse(
                    wrapped_stream(),
                    media_type="text/event-stream",
                    headers=dict(resp.headers),
                )
            return resp
        finally:
            if not release_in_stream:
                await sf_cm.__aexit__(None, None, None)

    # Cache disabled path
    log.info(
        f"[{api_key.name}] DISABLED {model.id}->{model.upstream.id}/{model.upstream_model} "
        f"effort={effective_effort} stream={client_stream} chars={input_chars}"
    )

    def on_complete_nocache(
        content: str,
        reasoning_content: str,
        finish_reason: str | None,
        usage: dict | None,
        ok: bool,
        status_code: int,
    ) -> None:
        log_usage(False, len(content) if content else 0, status_code, usage)

    resp = await forward(
        upstream_body=upstream_body,
        model=model,
        reasoning_effort=effective_effort,
        client_stream=client_stream,
        include_usage=include_usage,
        on_complete=on_complete_nocache,
        cache_status="DISABLED",
        notice=notice,
    )
    return resp
