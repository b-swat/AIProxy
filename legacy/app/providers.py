"""Реестр шлюзов-провайдеров и маршрутизация моделей.

Провайдер — это законченное описание апстрима: протокол, базовый URL, ключ,
дополнительные заголовки, список моделей и карта переименования моделей.
Провайдеров может быть несколько; активный выбирается в админке, но его можно
переопределить на конкретном запросе заголовком ``X-Provider`` или префиксом
модели ``<provider>/<model>``.
"""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

from .store import Store

PROTOCOLS = ("anthropic", "openai")
MAX_PROVIDERS = 32
MAX_MODELS = 200
MAX_MAPPINGS = 500
ACTIVE_META_KEY = "active_provider"

_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,31}$")
_MODEL_SPLIT_RE = re.compile(r"[\s,]+")


class ProviderError(ValueError):
    """Ошибка валидации или работы с провайдерами."""

    def __init__(self, message: str, field: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.field = field or ""


def _as_bool(value: Any, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on", "да", "вкл"}:
        return True
    if text in {"0", "false", "no", "off", "нет", "выкл", ""}:
        return False
    return default


def _dedupe(items: Iterable[str]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for item in items:
        value = str(item).strip()
        if value and value not in seen:
            seen.add(value)
            result.append(value)
    return result


@dataclass(frozen=True)
class Provider:
    """Описание одного апстрима."""

    name: str
    base_url: str
    protocol: str = "anthropic"
    label: str = ""
    api_key: str = ""
    anthropic_version: str = "2023-06-01"
    extra_headers: Mapping[str, str] = field(default_factory=dict)
    models: tuple[str, ...] = ()
    model_map: Mapping[str, str] = field(default_factory=dict)
    enabled: bool = True
    priority: int = 100

    # --- свойства -------------------------------------------------------------
    @property
    def title(self) -> str:
        return self.label or self.name

    @property
    def is_anthropic(self) -> bool:
        return self.protocol == "anthropic"

    def upstream_model(self, model: str) -> str:
        """Имя модели, которое будет отправлено апстриму."""
        return str(self.model_map.get(model) or model)

    def declares(self, model: str) -> bool:
        """Провайдер явно заявляет поддержку модели (список или карта)."""
        if model in self.model_map:
            return True
        return bool(self.models) and model in self.models

    def accepts(self, model: str) -> bool:
        """Провайдер может обслужить модель (пустой список моделей — любые)."""
        if not self.models and not self.model_map:
            return True
        return self.declares(model)

    def public_model_ids(self) -> list[str]:
        """Модели, которые провайдер отдаёт клиентам через /v1/models."""
        return _dedupe([*self.models, *self.model_map.keys()])

    # --- сериализация ---------------------------------------------------------
    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> "Provider":
        return cls(
            name=str(row.get("name") or ""),
            base_url=str(row.get("base_url") or "").rstrip("/"),
            protocol=str(row.get("protocol") or "anthropic").lower(),
            label=str(row.get("label") or ""),
            api_key=str(row.get("api_key") or ""),
            anthropic_version=str(row.get("anthropic_version") or "2023-06-01"),
            extra_headers={
                str(key): str(value)
                for key, value in dict(row.get("extra_headers") or {}).items()
            },
            models=tuple(_dedupe(row.get("models") or ())),
            model_map={
                str(key): str(value)
                for key, value in dict(row.get("model_map") or {}).items()
            },
            enabled=bool(row.get("enabled", True)),
            priority=int(row.get("priority") or 100),
        )

    def storage_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "label": self.label,
            "protocol": self.protocol,
            "base_url": self.base_url,
            "api_key": self.api_key,
            "anthropic_version": self.anthropic_version,
            "extra_headers": dict(self.extra_headers),
            "models": list(self.models),
            "model_map": dict(self.model_map),
            "enabled": self.enabled,
            "priority": self.priority,
        }

    def public(self, active: bool = False) -> dict[str, Any]:
        """Представление для админки: ключ наружу не отдаётся."""
        key = self.api_key
        return {
            "name": self.name,
            "label": self.label,
            "protocol": self.protocol,
            "base_url": self.base_url,
            "anthropic_version": self.anthropic_version,
            "extra_headers": dict(self.extra_headers),
            "models": list(self.models),
            "model_map": dict(self.model_map),
            "enabled": self.enabled,
            "priority": self.priority,
            "active": active,
            "api_key_set": bool(key),
            "api_key_preview": ("…" + key[-4:]) if len(key) > 8 else ("…" if key else ""),
        }

def _normalize_base_url(value: Any) -> str:
    url = str(value or "").strip().rstrip("/")
    if not url:
        raise ProviderError("Base URL обязателен", "base_url")
    if not (url.startswith("http://") or url.startswith("https://")):
        raise ProviderError("Base URL должен начинаться с http:// или https://", "base_url")
    if any(ch.isspace() for ch in url):
        raise ProviderError("Base URL не должен содержать пробелов", "base_url")
    return url


def _normalize_models(value: Any, fallback: Iterable[str]) -> list[str]:
    if value is None:
        raw: list[Any] = list(fallback)
    elif isinstance(value, str):
        raw = _MODEL_SPLIT_RE.split(value)
    elif isinstance(value, (list, tuple, set)):
        raw = list(value)
    else:
        raise ProviderError("models: ожидается список или строка", "models")
    models = _dedupe(str(item) for item in raw)
    if len(models) > MAX_MODELS:
        raise ProviderError(f"models: не больше {MAX_MODELS} моделей", "models")
    return models


def _normalize_map(value: Any, fallback: Mapping[str, Any]) -> dict[str, str]:
    if value is None:
        source: Mapping[str, Any] = dict(fallback)
    elif isinstance(value, Mapping):
        source = value
    else:
        raise ProviderError("model_map: ожидается объект {модель: модель}", "model_map")
    result: dict[str, str] = {}
    for key, item in source.items():
        name = str(key).strip()
        target = str(item).strip()
        if name and target:
            result[name] = target
    if len(result) > MAX_MAPPINGS:
        raise ProviderError(f"model_map: не больше {MAX_MAPPINGS} записей", "model_map")
    return result


def _normalize_headers(value: Any, fallback: Mapping[str, Any]) -> dict[str, str]:
    if value is None:
        source: Mapping[str, Any] = dict(fallback)
    elif isinstance(value, Mapping):
        source = value
    else:
        raise ProviderError("extra_headers: ожидается объект", "extra_headers")
    result: dict[str, str] = {}
    for key, item in source.items():
        name = str(key).strip()
        if not name:
            continue
        if not re.fullmatch(r"[A-Za-z0-9!#$%&'*+.^_|~-]+", name):
            raise ProviderError(f"extra_headers: недопустимое имя заголовка {name!r}", "extra_headers")
        result[name] = str(item).strip()
    return result

def validate_payload(
    payload: Mapping[str, Any],
    existing: Provider | None = None,
) -> dict[str, Any]:
    """Проверить и нормализовать данные провайдера, пришедшие из админки."""
    if not isinstance(payload, Mapping):
        raise ProviderError("ожидается объект провайдера")

    name = str(payload.get("name") or (existing.name if existing else "")).strip().lower()
    if not _NAME_RE.match(name):
        raise ProviderError(
            "имя: строчные латинские буквы, цифры и . _ - (до 32 символов)", "name"
        )
    if existing is not None and name != existing.name:
        raise ProviderError("имя провайдера нельзя менять", "name")

    protocol = str(
        payload.get("protocol") or (existing.protocol if existing else "anthropic")
    ).strip().lower()
    if protocol not in PROTOCOLS:
        raise ProviderError("протокол: anthropic или openai", "protocol")

    base_url = _normalize_base_url(
        payload.get("base_url")
        if payload.get("base_url") is not None
        else (existing.base_url if existing else "")
    )

    if _as_bool(payload.get("clear_api_key"), False):
        api_key = ""
    elif payload.get("api_key") in (None, ""):
        api_key = existing.api_key if existing else ""
    else:
        api_key = str(payload["api_key"]).strip()
        if any(ch.isspace() for ch in api_key):
            raise ProviderError("API-ключ не должен содержать пробелов", "api_key")

    anthropic_version = (
        str(
            payload.get("anthropic_version")
            or (existing.anthropic_version if existing else "2023-06-01")
        ).strip()
        or "2023-06-01"
    )

    label = str(
        payload.get("label")
        if payload.get("label") is not None
        else (existing.label if existing else "")
    ).strip()[:64]

    enabled = _as_bool(payload.get("enabled"), existing.enabled if existing else True)

    priority_raw = payload.get("priority")
    if priority_raw in (None, ""):
        priority = existing.priority if existing else 100
    else:
        try:
            priority = int(priority_raw)
        except (TypeError, ValueError) as exc:
            raise ProviderError("priority: ожидается целое число", "priority") from exc
        priority = max(1, min(priority, 9999))

    return {
        "name": name,
        "label": label,
        "protocol": protocol,
        "base_url": base_url,
        "api_key": api_key,
        "anthropic_version": anthropic_version,
        "extra_headers": _normalize_headers(
            payload.get("extra_headers"), existing.extra_headers if existing else {}
        ),
        "models": _normalize_models(payload.get("models"), existing.models if existing else ()),
        "model_map": _normalize_map(
            payload.get("model_map"), existing.model_map if existing else {}
        ),
        "enabled": enabled,
        "priority": priority,
    }

@dataclass(frozen=True)
class Route:
    """Кандидат на обслуживание запроса."""

    provider: Provider
    model: str        # модель в терминах клиента (без префикса провайдера)
    upstream: str     # модель, отправляемая апстриму
    via: str          # active | explicit | model | fallback

    @property
    def name(self) -> str:
        return self.provider.name

    @property
    def protocol(self) -> str:
        return self.provider.protocol


class ProviderService:
    """Кэширующий реестр провайдеров поверх SQLite."""

    def __init__(self, store: Store) -> None:
        self._store = store
        self._lock = threading.Lock()
        self._snapshot: list[Provider] | None = None

    # --- чтение ---------------------------------------------------------------
    def invalidate(self) -> None:
        with self._lock:
            self._snapshot = None

    def all(self) -> list[Provider]:
        with self._lock:
            if self._snapshot is None:
                self._snapshot = [
                    Provider.from_row(row) for row in self._store.providers_all()
                ]
            return list(self._snapshot)

    def enabled(self) -> list[Provider]:
        return [p for p in self.all() if p.enabled and p.base_url]

    def get(self, name: str | None) -> Provider | None:
        wanted = str(name or "").strip().lower()
        if not wanted:
            return None
        for provider in self.all():
            if provider.name == wanted:
                return provider
        return None

    def active_name(self) -> str:
        return str(self._store.get_meta(ACTIVE_META_KEY) or "")

    def active(self) -> Provider | None:
        provider = self.get(self.active_name())
        if provider is not None and provider.enabled and provider.base_url:
            return provider
        candidates = self.enabled()
        return candidates[0] if candidates else None

    def public_list(self) -> dict[str, Any]:
        active = self.active()
        active_name = active.name if active else ""
        return {
            "providers": [p.public(active=p.name == active_name) for p in self.all()],
            "active": active_name,
            "protocols": list(PROTOCOLS),
        }

    def known_models(self) -> list[str]:
        models: list[str] = []
        for provider in self.enabled():
            models.extend(provider.public_model_ids())
        return _dedupe(models)

    # --- запись ---------------------------------------------------------------
    def save(self, payload: Mapping[str, Any], name: str | None = None) -> Provider:
        existing = self.get(name) if name else None
        if name and existing is None:
            raise ProviderError("провайдер не найден", "name")
        data = validate_payload(payload, existing)
        if existing is None:
            if len(self.all()) >= MAX_PROVIDERS:
                raise ProviderError(f"не больше {MAX_PROVIDERS} провайдеров")
            if self.get(data["name"]) is not None:
                raise ProviderError("провайдер с таким именем уже есть", "name")
        row = self._store.provider_upsert(data)
        self.invalidate()
        provider = Provider.from_row(row)
        if not self.active_name():
            self._store.set_meta(ACTIVE_META_KEY, provider.name)
        return provider

    def delete(self, name: str) -> bool:
        provider = self.get(name)
        if provider is None:
            raise ProviderError("провайдер не найден", "name")
        removed = self._store.provider_delete(provider.name)
        self.invalidate()
        if self.active_name() == provider.name:
            candidates = self.enabled()
            self._store.set_meta(
                ACTIVE_META_KEY, candidates[0].name if candidates else ""
            )
        return removed

    def set_active(self, name: str) -> Provider:
        provider = self.get(name)
        if provider is None:
            raise ProviderError("провайдер не найден", "name")
        if not provider.enabled:
            raise ProviderError("провайдер отключён", "enabled")
        if not provider.base_url:
            raise ProviderError("у провайдера не задан Base URL", "base_url")
        self._store.set_meta(ACTIVE_META_KEY, provider.name)
        return provider

    def bootstrap(self, legacy: Mapping[str, Any] | None = None) -> None:
        """Первый запуск: перенести конфигурацию из старых настроек/env."""
        if self.all():
            if not self.active_name():
                candidates = self.enabled()
                if candidates:
                    self._store.set_meta(ACTIVE_META_KEY, candidates[0].name)
            return
        data = dict(legacy or {})
        if not str(data.get("upstream_base_url") or "").strip():
            return
        payload = {
            "name": str(data.get("provider_name") or "default"),
            "label": str(data.get("provider_label") or "Основной шлюз"),
            "protocol": str(data.get("upstream_protocol") or "anthropic"),
            "base_url": data.get("upstream_base_url"),
            "api_key": str(data.get("upstream_api_key") or ""),
            "anthropic_version": str(
                data.get("upstream_anthropic_version") or "2023-06-01"
            ),
            "extra_headers": data.get("upstream_extra_headers") or {},
            "models": data.get("models") or [],
            "model_map": data.get("model_map") or {},
            "enabled": True,
            "priority": 100,
        }
        try:
            provider = self.save(payload)
        except ProviderError:
            return
        self._store.set_meta(ACTIVE_META_KEY, provider.name)

    # --- маршрутизация --------------------------------------------------------
    @staticmethod
    def _by_name(name: str | None, candidates: list[Provider]) -> Provider | None:
        wanted = str(name or "").strip().lower()
        if not wanted:
            return None
        for provider in candidates:
            if provider.name == wanted:
                return provider
        return None

    def _fallbacks(
        self,
        exclude: Provider,
        candidates: list[Provider],
        model: str,
    ) -> list[Route]:
        declared = [p for p in candidates if p.name != exclude.name and p.declares(model)]
        wildcard = [
            p for p in candidates if p.name != exclude.name and not p.models and not p.model_map
        ]
        ordered = sorted(declared, key=lambda p: (p.priority, p.name))
        ordered.extend(sorted(wildcard, key=lambda p: (p.priority, p.name)))
        routes: list[Route] = []
        seen: set[str] = set()
        for provider in ordered:
            if provider.name in seen or provider.name == exclude.name:
                continue
            seen.add(provider.name)
            routes.append(
                Route(
                    provider=provider,
                    model=model,
                    upstream=provider.upstream_model(model),
                    via="fallback",
                )
            )
        return routes

    def resolve(
        self,
        model: str,
        *,
        header_provider: str | None = None,
        fallback: bool = True,
        route_by_model: bool = True,
        prefix_routing: bool = True,
    ) -> list[Route]:
        """Построить упорядоченный список провайдеров под запрос."""
        candidates = self.enabled()
        if not candidates:
            return []
        requested = str(model or "").strip()
        name = requested

        explicit = self._by_name(header_provider, candidates)
        if explicit is None and prefix_routing and "/" in requested:
            prefix, rest = requested.split("/", 1)
            found = self._by_name(prefix, candidates)
            if found is not None and rest.strip():
                explicit, name = found, rest.strip()

        if explicit is not None:
            primary = Route(explicit, name, explicit.upstream_model(name), "explicit")
        else:
            active = self.active()
            if active is not None and (active.accepts(name) or not route_by_model):
                primary = Route(active, name, active.upstream_model(name), "active")
            else:
                declared = sorted(
                    (p for p in candidates if p.declares(name)),
                    key=lambda p: (p.priority, p.name),
                )
                if route_by_model and declared:
                    chosen = declared[0]
                    primary = Route(chosen, name, chosen.upstream_model(name), "model")
                elif active is not None:
                    primary = Route(active, name, active.upstream_model(name), "active")
                else:
                    chosen = candidates[0]
                    primary = Route(chosen, name, chosen.upstream_model(name), "active")

        routes = [primary]
        if fallback:
            routes.extend(self._fallbacks(primary.provider, candidates, name))
        return routes
