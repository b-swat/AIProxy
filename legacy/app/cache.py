"""Кэш ответов с настраиваемым TTL."""
from __future__ import annotations

import hashlib
import json
import time
from typing import Any, Mapping

KEY_VERSION = "v1"
VARY_HEADERS = ("anthropic-beta", "anthropic-version", "openai-beta")
_IGNORED_BODY_FIELDS = ("metadata", "user", "stream_options")


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def make_cache_key(
    *,
    inbound_protocol: str,
    upstream_protocol: str,
    upstream_base_url: str,
    path: str,
    model: str,
    body: Mapping[str, Any],
    headers: Mapping[str, str] | None = None,
    provider: str = "",
) -> str:
    payload = {
        "v": KEY_VERSION,
        "inbound": inbound_protocol,
        "upstream": upstream_protocol,
        "provider": provider or "",
        "upstream_base_url": (upstream_base_url or "").rstrip("/"),
        "path": path,
        "model": model,
        "headers": {name: str(headers[name]) for name in VARY_HEADERS if headers and headers.get(name)},
        "body": {key: value for key, value in body.items() if key not in _IGNORED_BODY_FIELDS},
    }
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def _truthy(value: str | None) -> bool:
    return bool(value) and str(value).strip().lower() in {"1", "true", "yes", "on"}


class CacheManager:
    def __init__(self, store, settings) -> None:
        self._store = store
        self._settings = settings

    def resolve_ttl(self, *, headers: Mapping[str, str], model: str) -> int:
        cfg = self._settings.all()
        if not cfg.get("cache_enabled"):
            return 0
        if _truthy(headers.get("x-cache-bypass")) or _truthy(headers.get("x-cache-disable")):
            return 0
        cache_control = (headers.get("cache-control") or "").lower()
        if "no-store" in cache_control or "no-cache" in cache_control:
            return 0
        ttl = int(cfg.get("cache_ttl_default") or 0)
        by_model = cfg.get("cache_ttl_by_model") or {}
        if isinstance(by_model, dict) and model in by_model:
            try:
                ttl = int(by_model[model])
            except (TypeError, ValueError):
                pass
        raw = headers.get("x-cache-ttl")
        if raw is not None and str(raw).strip() != "":
            try:
                ttl = int(str(raw).strip())
            except ValueError:
                ttl = 0
        if ttl <= 0:
            return 0
        ttl_max = int(cfg.get("cache_ttl_max") or 0)
        return min(ttl, ttl_max) if ttl_max > 0 else ttl

    def lookup(self, key: str) -> dict[str, Any] | None:
        return self._store.cache_lookup(key, now=time.time())

    def store(
        self,
        *,
        key: str,
        protocol: str,
        model: str | None,
        status: int,
        content_type: str,
        body: bytes,
        ttl: int,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        if ttl <= 0 or not body:
            return
        cfg = self._settings.all()
        self._store.cache_store(
            key=key,
            protocol=protocol,
            model=model,
            status=status,
            content_type=content_type,
            headers=dict(headers or {}),
            body=body,
            ttl=ttl,
            max_entries=int(cfg.get("cache_max_entries") or 0),
        )
