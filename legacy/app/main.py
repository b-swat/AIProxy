"""FastAPI-приложение LLMProxy: двойной Gateway-интерфейс, кэш, админка."""
from __future__ import annotations

import asyncio
import json
import logging
import time
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any, AsyncIterator

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

from . import __version__
from .auth import (
    COOKIE_NAME,
    LoginThrottle,
    change_admin_password,
    client_key_allowed,
    create_session,
    destroy_session,
    ensure_admin_password,
    extract_client_key,
    require_admin,
    verify_password,
)
from .cache import CacheManager, make_cache_key
from .config import EnvSettings
from .settings import SETTINGS_SPEC, SettingsError, SettingsService
from .store import Store
from .streams import Frame, SSEParser, error_frames, make_translator, render_frame, usage_from_event
from .translate import (
    anthropic_to_openai_request,
    anthropic_to_openai_response,
    extract_usage,
    openai_to_anthropic_request,
    openai_to_anthropic_response,
    translate_error,
)
from .upstream import UpstreamError, build_headers, join_url, send_request, upstream_path

log = logging.getLogger("llmproxy")

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
PRUNE_INTERVAL = 300.0
MAX_ERROR_CHARS = 500
ANTHROPIC_DEFAULT_VERSION = "2023-06-01"


def _client_ip(request: Request) -> str | None:
    forwarded = (request.headers.get("x-forwarded-for") or "").strip()
    if forwarded:
        return forwarded.split(",")[0].strip() or None
    return request.client.host if request.client else None


def _resolve_data_dir(raw: str) -> Path:
    """Гарантирует существование каталога данных, иначе откатывается на ./data."""
    candidates = [Path(raw)] if raw else [Path("/data"), Path.cwd() / "data"]
    for candidate in candidates:
        try:
            candidate.mkdir(parents=True, exist_ok=True)
            probe = candidate / ".write-test"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink(missing_ok=True)
            return candidate
        except OSError:
            log.warning("каталог данных %s недоступен для записи", candidate)
    fallback = Path.cwd() / "data"
    fallback.mkdir(parents=True, exist_ok=True)
    log.warning("используется резервный каталог данных %s", fallback)
    return fallback


def _error_response(inbound_protocol: str, status_code: int, message: str) -> JSONResponse:
    error_type = "invalid_request_error" if status_code < 500 else "api_error"
    if inbound_protocol == "openai":
        payload = {
            "error": {
                "message": message,
                "type": error_type,
                "param": None,
                "code": f"http_{status_code}",
            }
        }
    else:
        payload = {"type": "error", "error": {"type": error_type, "message": message}}
    return JSONResponse(payload, status_code=status_code)


async def _read_json(request: Request, max_bytes: int) -> dict[str, Any]:
    content_length = (request.headers.get("content-length") or "").strip()
    if content_length.isdigit() and int(content_length) > max_bytes:
        raise HTTPException(status_code=413, detail="тело запроса больше допустимого размера")
    raw = await request.body()
    if len(raw) > max_bytes:
        raise HTTPException(status_code=413, detail="тело запроса больше допустимого размера")
    if not raw:
        raise HTTPException(status_code=400, detail="пустое тело запроса")
    try:
        body = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=400, detail=f"некорректный JSON: {exc.msg}") from exc
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="тело запроса должно быть JSON-объектом")
    return body


async def _prune_loop(app: FastAPI) -> None:
    while True:
        try:
            settings = app.state.settings.all()
            app.state.store.prune(
                max_entries=int(settings.get("cache_max_entries") or 0),
                request_retention_days=int(settings.get("request_log_retention_days") or 0),
            )
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - фоновая задача не должна падать
            log.exception("ошибка фоновой очистки")
        await asyncio.sleep(PRUNE_INTERVAL)


def _int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _sse_error_response(inbound_protocol: str, message: str, status_code: int = 502) -> Response:
    frames = [render_frame(frame) for frame in error_frames(inbound_protocol, message, status_code)]

    async def body() -> AsyncIterator[bytes]:
        for chunk in frames:
            yield chunk

    return StreamingResponse(body(), media_type="text/event-stream", headers={"x-cache": "bypass"})


def _parse_error_payload(raw: bytes) -> Any:
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return raw.decode("utf-8", "replace")[:MAX_ERROR_CHARS]


async def _handle_proxy(request: Request, inbound_protocol: str) -> Response:
    """Общая логика обоих входящих интерфейсов."""
    started = time.perf_counter()
    state = request.app.state
    settings: dict[str, Any] = state.settings.all()
    store: Store = state.store
    cache: CacheManager = state.cache
    endpoint = request.url.path

    model = ""
    upstream_model = ""
    upstream_protocol = str(settings.get("upstream_protocol") or "anthropic")
    stream_requested = False
    cache_state = "bypass"
    upstream_ms: float | None = None
    prompt_tokens = 0
    completion_tokens = 0
    error_text: str | None = None

    def finish_log(status_code: int) -> None:
        if not settings.get("stats_enabled"):
            return
        store.log_request(
            ts=time.time(),
            protocol=inbound_protocol,
            endpoint=endpoint,
            model=model or None,
            upstream_model=upstream_model or None,
            upstream_protocol=upstream_protocol,
            stream=int(stream_requested),
            cache=cache_state,
            status=status_code,
            latency_ms=(time.perf_counter() - started) * 1000.0,
            upstream_ms=upstream_ms,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=prompt_tokens + completion_tokens,
            client_ip=_client_ip(request),
            error=error_text,
        )

    if settings.get("require_client_api_key"):
        key = extract_client_key(request.headers)
        if not client_key_allowed(key, settings.get("client_api_keys") or []):
            error_text = "неверный или отсутствующий ключ клиента"
            finish_log(401)
            return _error_response(inbound_protocol, 401, error_text)

    try:
        body = await _read_json(request, state.env.max_body_bytes)
    except HTTPException as exc:
        error_text = str(exc.detail)
        finish_log(exc.status_code)
        return _error_response(inbound_protocol, exc.status_code, error_text)

    model = str(body.get("model") or "").strip()
    model_map = settings.get("model_map") or {}
    upstream_model = str(model_map.get(model) or model)
    stream_requested = bool(body.get("stream"))
    if not model:
        error_text = "поле model обязательно"
        finish_log(400)
        return _error_response(inbound_protocol, 400, error_text)
    if settings.get("enforce_model_allowlist"):
        allowed = set(settings.get("models") or []) | set(model_map)
        if model not in allowed:
            error_text = f"модель {model} не разрешена настройками прокси"
            finish_log(400)
            return _error_response(inbound_protocol, 400, error_text)

    base_url = str(settings.get("upstream_base_url") or "").strip()
    if not base_url:
        error_text = "upstream_base_url не задан: укажите адрес Gateway в админке"
        finish_log(503)
        return _error_response(inbound_protocol, 503, error_text)

    ttl = cache.resolve_ttl(headers=request.headers, model=model)
    cacheable = ttl > 0 and (not stream_requested or bool(settings.get("cache_stream")))
    cache_key = make_cache_key(
        inbound_protocol=inbound_protocol,
        upstream_protocol=upstream_protocol,
        upstream_base_url=base_url,
        path=upstream_path(upstream_protocol),
        model=model,
        body=body,
        headers=request.headers,
    )

    if cacheable:
        cached = cache.lookup(cache_key)
        if cached is not None:
            cache_state = "hit"
            stored: dict[str, Any] = {}
            with suppress(json.JSONDecodeError, TypeError):
                stored = json.loads(cached.get("headers") or "{}")
            prompt_tokens = _int(stored.get("x-usage-prompt"))
            completion_tokens = _int(stored.get("x-usage-completion"))
            age = max(0.0, time.time() - float(cached["created_at"]))
            remaining = max(0, int(float(cached["expires_at"]) - time.time()))
            hit_headers = {
                "x-cache": "hit",
                "x-cache-key": cache_key,
                "x-cache-age": f"{age:.1f}",
                "x-cache-ttl": str(remaining),
            }
            finish_log(_int(cached["status"]))
            return Response(
                content=cached["body"],
                status_code=_int(cached["status"]),
                media_type=str(cached["content_type"]),
                headers=hit_headers,
            )

    if inbound_protocol == "openai" and upstream_protocol == "anthropic":
        payload = openai_to_anthropic_request(body, default_max_tokens=_int(settings.get("max_tokens_default")) or 4096)
    elif inbound_protocol == "anthropic" and upstream_protocol == "openai":
        payload = anthropic_to_openai_request(
            body, max_tokens_field=str(settings.get("openai_max_tokens_field") or "max_tokens")
        )
    else:
        payload = dict(body)
    payload["model"] = upstream_model
    if stream_requested:
        payload["stream"] = True
    else:
        payload.pop("stream", None)
        payload.pop("stream_options", None)
    if upstream_protocol == "anthropic":
        payload.pop("stream_options", None)

    upstream_headers = build_headers(
        protocol=upstream_protocol,
        api_key=str(settings.get("upstream_api_key") or ""),
        stream=stream_requested,
        extra=settings.get("upstream_extra_headers") or {},
        anthropic_version=str(settings.get("upstream_anthropic_version") or ANTHROPIC_DEFAULT_VERSION),
        client_headers=request.headers,
    )
    try:
        url = join_url(base_url, upstream_path(upstream_protocol))
    except ValueError as exc:
        error_text = str(exc)
        finish_log(503)
        return _error_response(inbound_protocol, 503, error_text)

    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    timeout = float(settings.get("upstream_timeout") or 120.0)
    retries = _int(settings.get("upstream_max_retries"))
    client: httpx.AsyncClient = state.http

    upstream_started = time.perf_counter()
    try:
        response = await send_request(
            client,
            url=url,
            body=data,
            headers=upstream_headers,
            timeout=timeout,
            max_retries=retries,
            stream=stream_requested,
        )
    except UpstreamError as exc:
        upstream_ms = (time.perf_counter() - upstream_started) * 1000.0
        error_text = str(exc)
        log.warning("апстрим недоступен: %s", error_text)
        finish_log(502)
        if stream_requested:
            return _sse_error_response(inbound_protocol, error_text, 502)
        return _error_response(inbound_protocol, 502, error_text)

    if not stream_requested:
        try:
            raw = await response.aread()
        finally:
            await response.aclose()
        upstream_ms = (time.perf_counter() - upstream_started) * 1000.0
        status_code = response.status_code
        if status_code != 200:
            error_payload = _parse_error_payload(raw)
            translated = translate_error(
                upstream_protocol=upstream_protocol,
                inbound_protocol=inbound_protocol,
                status_code=status_code,
                payload=error_payload,
            )
            error_text = str(error_payload)[:MAX_ERROR_CHARS]
            finish_log(status_code)
            return JSONResponse(translated, status_code=status_code)
        try:
            data_obj = json.loads(raw)
        except json.JSONDecodeError:
            error_text = "апстрим вернул некорректный JSON"
            finish_log(502)
            return _error_response(inbound_protocol, 502, error_text)
        if not isinstance(data_obj, dict):
            error_text = "апстрим вернул неожидаемый JSON"
            finish_log(502)
            return _error_response(inbound_protocol, 502, error_text)
        prompt_tokens, completion_tokens = extract_usage(data_obj, upstream_protocol)
        if inbound_protocol == "openai" and upstream_protocol == "anthropic":
            out_obj = anthropic_to_openai_response(data_obj, requested_model=model)
        elif inbound_protocol == "anthropic" and upstream_protocol == "openai":
            out_obj = openai_to_anthropic_response(data_obj, requested_model=model)
        else:
            out_obj = data_obj
        out_bytes = json.dumps(out_obj, ensure_ascii=False).encode("utf-8")
        cache_state = "miss" if cacheable else "bypass"
        out_headers = {"x-cache": cache_state, "x-cache-key": cache_key}
        if cacheable:
            out_headers["x-cache-ttl"] = str(ttl)
            cache.store(
                key=cache_key,
                protocol=inbound_protocol,
                model=model,
                status=200,
                content_type="application/json",
                body=out_bytes,
                ttl=ttl,
                headers={
                    "x-usage-prompt": str(prompt_tokens),
                    "x-usage-completion": str(completion_tokens),
                },
            )
        finish_log(200)
        return Response(content=out_bytes, media_type="application/json", headers=out_headers)

    if response.status_code != 200:
        try:
            raw = await response.aread()
        finally:
            await response.aclose()
        upstream_ms = (time.perf_counter() - upstream_started) * 1000.0
        error_payload = _parse_error_payload(raw)
        translated = translate_error(
            upstream_protocol=upstream_protocol,
            inbound_protocol=inbound_protocol,
            status_code=response.status_code,
            payload=error_payload,
        )
        error_text = str(error_payload)[:MAX_ERROR_CHARS]
        finish_log(response.status_code)
        return JSONResponse(translated, status_code=response.status_code)

    stream_options = body.get("stream_options") or {}
    include_usage = bool(isinstance(stream_options, dict) and stream_options.get("include_usage"))

    async def relay() -> AsyncIterator[bytes]:
        nonlocal upstream_ms, prompt_tokens, completion_tokens, cache_state, error_text
        parser = SSEParser()
        translator = make_translator(
            inbound_protocol=inbound_protocol,
            upstream_protocol=upstream_protocol,
            model=model,
            include_usage=include_usage,
        )
        buffered = bytearray()
        failure: str | None = None

        def emit(frame: Frame) -> list[bytes]:
            nonlocal prompt_tokens, completion_tokens
            event, data = frame
            event_prompt, event_completion = usage_from_event(upstream_protocol, event, data)
            if event_prompt:
                prompt_tokens = max(prompt_tokens, event_prompt)
            if event_completion:
                completion_tokens = max(completion_tokens, event_completion)
            frames = translator.feed(event, data) if translator is not None else [frame]
            rendered: list[bytes] = []
            for item in frames:
                item_bytes = render_frame(item)
                if cacheable:
                    buffered.extend(item_bytes)
                rendered.append(item_bytes)
            return rendered

        try:
            async for chunk in response.aiter_bytes():
                for frame in parser.feed(chunk):
                    for data in emit(frame):
                        yield data
            for frame in parser.flush():
                for data in emit(frame):
                    yield data
            if translator is not None:
                for frame in translator.finish():
                    payload_bytes = render_frame(frame)
                    if cacheable:
                        buffered.extend(payload_bytes)
                    yield payload_bytes
                translated_prompt, translated_completion = translator.usage
                prompt_tokens = max(prompt_tokens, translated_prompt)
                completion_tokens = max(completion_tokens, translated_completion)
        except (httpx.HTTPError, UpstreamError) as exc:
            failure = f"обрыв потока апстрима: {exc}"
            log.warning("обрыв потока: %s", failure)
            for frame in error_frames(inbound_protocol, failure, 502):
                yield render_frame(frame)
        finally:
            with suppress(Exception):
                await response.aclose()
            upstream_ms = (time.perf_counter() - upstream_started) * 1000.0
            if failure is not None:
                error_text = failure
            if cacheable and buffered and failure is None:
                cache_state = "miss"
                cache.store(
                    key=cache_key,
                    protocol=inbound_protocol,
                    model=model,
                    status=200,
                    content_type="text/event-stream",
                    body=bytes(buffered),
                    ttl=ttl,
                    headers={
                        "x-usage-prompt": str(prompt_tokens),
                        "x-usage-completion": str(completion_tokens),
                    },
                )
            finish_log(200 if failure is None else 502)

    stream_headers = {
        "x-cache": "miss" if cacheable else "bypass",
        "x-cache-key": cache_key,
        "cache-control": "no-cache",
        "x-accel-buffering": "no",
    }
    if cacheable:
        stream_headers["x-cache-ttl"] = str(ttl)
    return StreamingResponse(relay(), media_type="text/event-stream", headers=stream_headers)


def _is_secure_request(request: Request) -> bool:
    forwarded = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    if forwarded:
        return forwarded == "https"
    return request.url.scheme == "https"


def create_app(env: EnvSettings | None = None) -> FastAPI:
    env = env or EnvSettings.from_env()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        data_dir = _resolve_data_dir(env.data_dir)
        store = Store(data_dir / "llmproxy.sqlite3")
        settings = SettingsService(store)
        settings.bootstrap(env)
        generated = ensure_admin_password(store, env.admin_password)
        if generated:
            log.warning("=" * 64)
            log.warning("Сгенерирован пароль администратора: %s", generated)
            log.warning("Войдите на /admin и смените его в разделе «Доступ».")
            log.warning("=" * 64)
        app.state.store = store
        app.state.settings = settings
        app.state.cache = CacheManager(store, settings)
        app.state.throttle = LoginThrottle()
        app.state.env = env
        app.state.http = httpx.AsyncClient(follow_redirects=True)
        app.state.started_at = time.time()
        prune_task = asyncio.create_task(_prune_loop(app))
        try:
            yield
        finally:
            prune_task.cancel()
            with suppress(asyncio.CancelledError):
                await prune_task
            with suppress(Exception):
                await app.state.http.aclose()
            store.close()
            log.info("LLMProxy остановлен")

    app = FastAPI(
        title="LLMProxy",
        version=__version__,
        description="Прокси с двойным Gateway-интерфейсом для Claude Gateway",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url="/openapi.json",
    )

    @app.get("/healthz", include_in_schema=False)
    async def healthz() -> dict[str, Any]:
        return {
            "status": "ok",
            "version": __version__,
            "uptime_seconds": round(time.time() - app.state.started_at, 1),
        }

    @app.post("/v1/messages")
    async def anthropic_messages(request: Request) -> Response:
        """Входящий Anthropic Messages API."""
        return await _handle_proxy(request, "anthropic")

    @app.post("/v1/chat/completions")
    async def openai_chat_completions(request: Request) -> Response:
        """Входящий OpenAI Chat Completions API."""
        return await _handle_proxy(request, "openai")

    @app.get("/v1/models")
    async def list_models(request: Request) -> Response:
        settings = request.app.state.settings.all()
        if settings.get("require_client_api_key"):
            key = extract_client_key(request.headers)
            if not client_key_allowed(key, settings.get("client_api_keys") or []):
                return _error_response("openai", 401, "неверный или отсутствующий ключ клиента")
        names: list[str] = []
        for name in list(settings.get("models") or []) + list((settings.get("model_map") or {}).keys()):
            if name and name not in names:
                names.append(str(name))
        created = int(request.app.state.started_at)
        created_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(created))
        data = [
            {
                "id": name,
                "object": "model",
                "type": "model",
                "display_name": name,
                "created": created,
                "created_at": created_at,
                "owned_by": "llmproxy",
            }
            for name in names
        ]
        return JSONResponse(
            {
                "object": "list",
                "data": data,
                "has_more": False,
                "first_id": names[0] if names else None,
                "last_id": names[-1] if names else None,
            }
        )

    @app.post("/admin/api/login")
    async def admin_login(request: Request, payload: dict[str, Any]) -> JSONResponse:
        throttle: LoginThrottle = request.app.state.throttle
        store: Store = request.app.state.store
        ip = _client_ip(request) or "unknown"
        throttle.check(ip)
        password = str(payload.get("password") or "")
        if not verify_password(password, store.get_meta("admin_password_hash")):
            throttle.fail(ip)
            return JSONResponse({"ok": False, "error": "неверный пароль"}, status_code=401)
        throttle.reset(ip)
        ttl_seconds = int(float(request.app.state.settings.get("admin_session_hours") or 12) * 3600)
        token, expires_at = create_session(store, ttl_seconds, ip)
        response = JSONResponse({"ok": True, "expires_at": expires_at})
        response.set_cookie(
            COOKIE_NAME,
            token,
            max_age=ttl_seconds,
            httponly=True,
            samesite="lax",
            secure=_is_secure_request(request),
            path="/",
        )
        return response

    @app.post("/admin/api/logout")
    async def admin_logout(request: Request) -> JSONResponse:
        destroy_session(request.app.state.store, request.cookies.get(COOKIE_NAME))
        response = JSONResponse({"ok": True})
        response.delete_cookie(COOKIE_NAME, path="/")
        return response

    @app.get("/admin/api/session")
    async def admin_session(request: Request) -> JSONResponse:
        store: Store = request.app.state.store
        authenticated = verify_session(store, request.cookies.get(COOKIE_NAME))
        return JSONResponse(
            {
                "authenticated": authenticated,
                "version": __version__,
                "password_updated_at": _float_or_none(store.get_meta("admin_password_updated_at")),
            }
        )

    guard = [Depends(require_admin)]

    @app.get("/admin/api/settings", dependencies=guard)
    async def admin_get_settings(request: Request) -> JSONResponse:
        return JSONResponse(request.app.state.settings.public())

    @app.put("/admin/api/settings", dependencies=guard)
    async def admin_update_settings(request: Request, payload: dict[str, Any]) -> JSONResponse:
        service: SettingsService = request.app.state.settings
        try:
            updated = service.update(payload)
        except SettingsError as exc:
            return JSONResponse(
                {"ok": False, "error": exc.message, "field": exc.name}, status_code=400
            )
        return JSONResponse({"ok": True, **updated})

    @app.post("/admin/api/password", dependencies=guard)
    async def admin_change_password(request: Request, payload: dict[str, Any]) -> JSONResponse:
        store: Store = request.app.state.store
        try:
            change_admin_password(
                store, str(payload.get("current") or ""), str(payload.get("new") or "")
            )
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        ttl_seconds = int(float(request.app.state.settings.get("admin_session_hours") or 12) * 3600)
        token, expires_at = create_session(store, ttl_seconds, _client_ip(request))
        response = JSONResponse({"ok": True, "expires_at": expires_at})
        response.set_cookie(
            COOKIE_NAME,
            token,
            max_age=ttl_seconds,
            httponly=True,
            samesite="lax",
            secure=_is_secure_request(request),
            path="/",
        )
        return response

    @app.get("/admin/api/stats", dependencies=guard)
    async def admin_stats(request: Request, hours: int = 24) -> JSONResponse:
        store: Store = request.app.state.store
        hours = max(1, min(int(hours), 24 * 365))
        since = time.time() - hours * 3600
        return JSONResponse(
            {
                "range_hours": hours,
                "summary": store.stats_summary(since),
                "total": store.stats_summary(),
                "series": store.stats_series(since),
                "breakdown": {
                    "protocol": store.stats_breakdown(since, "protocol"),
                    "model": store.stats_breakdown(since, "model"),
                    "cache": store.stats_breakdown(since, "cache"),
                    "upstream_protocol": store.stats_breakdown(since, "upstream_protocol"),
                },
                "cache": store.cache_summary(),
                "generated_at": time.time(),
            }
        )

    @app.get("/admin/api/overview", dependencies=guard)
    async def admin_overview(request: Request) -> JSONResponse:
        store: Store = request.app.state.store
        settings = request.app.state.settings.all()
        return JSONResponse(
            {
                "version": __version__,
                "uptime_seconds": round(time.time() - request.app.state.started_at, 1),
                "inbound_protocols": ["anthropic", "openai"],
                "upstream": {
                    "base_url": settings.get("upstream_base_url"),
                    "protocol": settings.get("upstream_protocol"),
                    "api_key_set": bool(settings.get("upstream_api_key")),
                    "anthropic_version": settings.get("upstream_anthropic_version"),
                },
                "cache": store.cache_summary(),
                "stats": store.stats_summary(),
                "db_path": store.path,
            }
        )

    @app.get("/admin/api/cache", dependencies=guard)
    async def admin_cache(request: Request, limit: int = 50, offset: int = 0) -> JSONResponse:
        store: Store = request.app.state.store
        entries, total = store.cache_entries(limit=limit, offset=offset)
        return JSONResponse({"entries": entries, "total": total, "summary": store.cache_summary()})

    @app.delete("/admin/api/cache/{key}", dependencies=guard)
    async def admin_cache_delete(key: str, request: Request) -> JSONResponse:
        removed = request.app.state.store.cache_delete(key)
        return JSONResponse({"ok": bool(removed), "removed": int(bool(removed))})

    @app.post("/admin/api/cache/purge", dependencies=guard)
    async def admin_cache_purge(request: Request, payload: dict[str, Any] | None = None) -> JSONResponse:
        model = str((payload or {}).get("model") or "").strip() or None
        removed = request.app.state.store.cache_purge(model)
        return JSONResponse({"ok": True, "removed": int(removed)})

    @app.get("/admin/api/requests", dependencies=guard)
    async def admin_requests(request: Request, limit: int = 100) -> JSONResponse:
        return JSONResponse({"requests": request.app.state.store.recent_requests(limit)})

    @app.delete("/admin/api/requests", dependencies=guard)
    async def admin_requests_purge(request: Request, days: int | None = None) -> JSONResponse:
        cutoff = None if days is None else time.time() - max(0, int(days)) * 86400
        removed = request.app.state.store.purge_requests(cutoff)
        return JSONResponse({"ok": True, "removed": int(removed)})

    if STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    @app.get("/", include_in_schema=False)
    async def index_page() -> Response:
        index_file = STATIC_DIR / "index.html"
        if index_file.is_file():
            return FileResponse(index_file)
        return JSONResponse({"detail": "веб-интерфейс не найден"}, status_code=404)

    @app.get("/admin", include_in_schema=False)
    async def admin_page() -> Response:
        return RedirectResponse(url="/")

    @app.get("/favicon.ico", include_in_schema=False)
    async def favicon() -> Response:
        icon = STATIC_DIR / "favicon.svg"
        if icon.is_file():
            return FileResponse(icon)
        return Response(status_code=204)

    return app


def _float_or_none(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


app = create_app()
