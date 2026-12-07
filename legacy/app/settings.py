"""Схема настроек, валидация и доступ к ним."""
from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Any, Mapping

from .store import Store

GROUP_TITLES = {
    "upstream": "Gateway: исходящий интерфейс",
    "cache": "Кэширование",
    "access": "Доступ и безопасность",
    "stats": "Статистика и журнал",
}


@dataclass(frozen=True)
class FieldSpec:
    type: str
    default: Any
    group: str
    label: str
    description: str = ""
    minimum: float | None = None
    maximum: float | None = None
    choices: tuple[str, ...] = ()
    secret: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "type": self.type,
            "group": self.group,
            "label": self.label,
            "description": self.description,
            "default": self.default,
            "minimum": self.minimum,
            "maximum": self.maximum,
            "choices": list(self.choices),
            "secret": self.secret,
        }

    name: str = field(default="", compare=False)


SPECS: list[FieldSpec] = [
    FieldSpec(
        "enum",
        "anthropic",
        "upstream",
        "Протокол исходящего Gateway",
        "Формат API, который ожидает Claude Gateway: Anthropic Messages или OpenAI Chat Completions.",
        choices=("anthropic", "openai"),
        name="upstream_protocol",
    ),
    FieldSpec(
        "str",
        "https://api.anthropic.com",
        "upstream",
        "Base URL исходящего Gateway",
        "Например https://gateway.example.com — без суффикса /v1.",
        name="upstream_base_url",
    ),
    FieldSpec(
        "str",
        "",
        "upstream",
        "API-ключ исходящего Gateway",
        "Передаётся апстриму в x-api-key (Anthropic) или Authorization: Bearer (OpenAI).",
        secret=True,
        name="upstream_api_key",
    ),
    FieldSpec(
        "str",
        "2023-06-01",
        "upstream",
        "anthropic-version",
        "Заголовок anthropic-version для Anthropic-совместимого апстрима.",
        name="upstream_anthropic_version",
    ),
    FieldSpec(
        "dict_str_str",
        {},
        "upstream",
        "Доп. заголовки апстрима",
        "Строки вида Header-Name = value. Применяются последними и переопределяют стандартные.",
        name="upstream_extra_headers",
    ),
    FieldSpec(
        "float",
        120.0,
        "upstream",
        "Таймаут чтения ответа, сек",
        "Максимальное время ожидания данных от апстрима.",
        minimum=5,
        maximum=1800,
        name="upstream_timeout",
    ),
    FieldSpec(
        "int",
        2,
        "upstream",
        "Повторы при ошибках",
        "Повтор запроса при 408/425/429/5xx и сетевых ошибках.",
        minimum=0,
        maximum=5,
        name="upstream_max_retries",
    ),
    FieldSpec(
        "enum",
        "max_tokens",
        "upstream",
        "Поле лимита токенов для OpenAI",
        "Какое поле использовать при трансляции Anthropic → OpenAI.",
        choices=("max_tokens", "max_completion_tokens"),
        name="openai_max_tokens_field",
    ),
    FieldSpec(
        "int",
        4096,
        "upstream",
        "max_tokens по умолчанию",
        "Подставляется, если клиент не передал лимит.",
        minimum=1,
        maximum=32000,
        name="max_tokens_default",
    ),
    FieldSpec(
        "dict_str_str",
        {},
        "upstream",
        "Карта моделей",
        "Строки вида клиентская-модель = модель-апстрима.",
        name="model_map",
    ),
    FieldSpec(
        "list_str",
        ["claude-sonnet-4-5"],
        "upstream",
        "Список моделей",
        "Отдаётся в GET /v1/models, по одной в строке.",
        name="models",
    ),
    FieldSpec(
        "bool",
        False,
        "upstream",
        "Ограничить модели списком",
        "Если включено, разрешены только модели из списка и ключи карты моделей.",
        name="enforce_model_allowlist",
    ),
    FieldSpec(
        "bool",
        True,
        "cache",
        "Включить кэширование",
        "Кэш работает только для ответов 200 OK.",
        name="cache_enabled",
    ),
    FieldSpec(
        "int",
        300,
        "cache",
        "TTL по умолчанию, сек",
        "0 — не кэшировать запросы без явного X-Cache-TTL.",
        minimum=0,
        maximum=604800,
        name="cache_ttl_default",
    ),
    FieldSpec(
        "int",
        86400,
        "cache",
        "Максимальный TTL, сек",
        "Верхняя граница для TTL из настроек и заголовков клиента.",
        minimum=0,
        maximum=2592000,
        name="cache_ttl_max",
    ),
    FieldSpec(
        "dict_str_int",
        {},
        "cache",
        "TTL по моделям",
        "Строки вида модель = секунды; перекрывает TTL по умолчанию.",
        name="cache_ttl_by_model",
    ),
    FieldSpec(
        "int",
        5000,
        "cache",
        "Максимум записей в кэше",
        "Старые записи вытесняются по времени последнего использования.",
        minimum=0,
        maximum=1000000,
        name="cache_max_entries",
    ),
    FieldSpec(
        "bool",
        True,
        "cache",
        "Кэшировать стриминговые ответы",
        "Поток буферизуется и сохраняется после успешного завершения.",
        name="cache_stream",
    ),
    FieldSpec(
        "bool",
        False,
        "access",
        "Требовать ключ клиента",
        "Проверять x-api-key или Authorization: Bearer у входящих запросов.",
        name="require_client_api_key",
    ),
    FieldSpec(
        "list_str",
        [],
        "access",
        "Ключи клиентов",
        "По одному в строке. Пустой список при включённой проверке блокирует всех.",
        secret=True,
        name="client_api_keys",
    ),
    FieldSpec(
        "int",
        12,
        "access",
        "Время жизни сессии админки, ч",
        "После истечения требуется повторный вход.",
        minimum=1,
        maximum=720,
        name="admin_session_hours",
    ),
    FieldSpec(
        "bool",
        True,
        "stats",
        "Вести журнал запросов",
        "Отключает запись статистики и журнала.",
        name="stats_enabled",
    ),
    FieldSpec(
        "int",
        14,
        "stats",
        "Хранить журнал, дней",
        "0 — хранить бессрочно.",
        minimum=0,
        maximum=3650,
        name="request_log_retention_days",
    ),
]

SETTINGS_SPEC: dict[str, FieldSpec] = {spec.name: spec for spec in SPECS}


class SettingsError(ValueError):
    """Ошибка валидации значения настройки."""

    def __init__(self, name: str | None, message: str) -> None:
        super().__init__(message)
        self.name = name
        self.message = message


def _validate_url(value: str) -> str:
    value = value.strip()
    if not value:
        return ""
    if not (value.startswith("http://") or value.startswith("https://")):
        raise ValueError("должен начинаться с http:// или https://")
    if any(ch in value for ch in (" ", "\t", "\n")):
        raise ValueError("не должен содержать пробелов")
    return value.rstrip("/")


def _coerce(name: str, spec: FieldSpec, raw: Any) -> Any:
    if spec.type == "bool":
        if isinstance(raw, bool):
            return raw
        if isinstance(raw, (int, float)) and raw in (0, 1):
            return bool(raw)
        if isinstance(raw, str) and raw.strip().lower() in ("true", "false", "1", "0", "yes", "no"):
            return raw.strip().lower() in ("true", "1", "yes")
        raise ValueError("ожидается true/false")

    if spec.type == "int":
        if isinstance(raw, bool):
            raise ValueError("ожидается целое число")
        try:
            number = int(str(raw).strip() if isinstance(raw, str) else raw)
        except (TypeError, ValueError) as exc:
            raise ValueError("ожидается целое число") from exc
        _check_range(spec, number)
        return number

    if spec.type == "float":
        if isinstance(raw, bool):
            raise ValueError("ожидается число")
        try:
            number = float(str(raw).strip() if isinstance(raw, str) else raw)
        except (TypeError, ValueError) as exc:
            raise ValueError("ожидается число") from exc
        _check_range(spec, number)
        return number

    if spec.type == "enum":
        value = str(raw).strip()
        if value not in spec.choices:
            raise ValueError(f"допустимые значения: {', '.join(spec.choices)}")
        return value

    if spec.type == "str":
        if not isinstance(raw, str):
            raise ValueError("ожидается строка")
        value = raw.strip() if not spec.secret else raw.strip()
        if name == "upstream_base_url":
            return _validate_url(value)
        return value

    if spec.type == "list_str":
        if isinstance(raw, str):
            items = raw.replace(",", "\n").splitlines()
        elif isinstance(raw, (list, tuple)):
            items = [str(item) for item in raw]
        else:
            raise ValueError("ожидается список строк")
        result: list[str] = []
        for item in items:
            item = item.strip()
            if item and item not in result:
                result.append(item)
        return result

    if spec.type == "dict_str_str":
        if not isinstance(raw, Mapping):
            raise ValueError("ожидается объект key: value")
        result: dict[str, str] = {}
        for key, value in raw.items():
            key = str(key).strip()
            value = str(value).strip()
            if not key:
                continue
            result[key] = value
        return result

    if spec.type == "dict_str_int":
        if not isinstance(raw, Mapping):
            raise ValueError("ожидается объект key: число")
        result_int: dict[str, int] = {}
        for key, value in raw.items():
            key = str(key).strip()
            if not key:
                continue
            try:
                number = int(str(value).strip())
            except (TypeError, ValueError) as exc:
                raise ValueError(f"значение для {key} должно быть целым числом") from exc
            if number < 0:
                raise ValueError(f"значение для {key} не может быть отрицательным")
            result_int[key] = number
        return result_int

    raise ValueError(f"неизвестный тип настройки: {spec.type}")


def _check_range(spec: FieldSpec, value: float) -> None:
    if spec.minimum is not None and value < spec.minimum:
        raise ValueError(f"минимум {spec.minimum}")
    if spec.maximum is not None and value > spec.maximum:
        raise ValueError(f"максимум {spec.maximum}")


class SettingsService:
    """Кэшируемый доступ к настройкам и их атомарное обновление."""

    def __init__(self, store: Store) -> None:
        self._store = store
        self._snapshot: dict[str, Any] | None = None
        self._lock = threading.Lock()

    def invalidate(self) -> None:
        with self._lock:
            self._snapshot = None

    def all(self) -> dict[str, Any]:
        with self._lock:
            if self._snapshot is None:
                self._snapshot = self._build()
            return {key: value for key, value in self._snapshot.items()}

    def get(self, name: str) -> Any:
        return self.all()[name]

    def _build(self) -> dict[str, Any]:
        stored = self._store.settings_map()
        values: dict[str, Any] = {}
        for name, spec in SETTINGS_SPEC.items():
            default = spec.default
            if name not in stored:
                values[name] = list(default) if isinstance(default, list) else dict(default) if isinstance(default, dict) else default
                continue
            try:
                values[name] = _coerce(name, spec, stored[name])
            except (ValueError, TypeError):
                values[name] = list(default) if isinstance(default, list) else dict(default) if isinstance(default, dict) else default
        return values

    def bootstrap(self, env) -> None:
        """Начальные значения из переменных окружения (только первый запуск)."""
        if self._store.settings_map():
            return
        seed: dict[str, Any] = {}
        if env.upstream_base_url:
            seed["upstream_base_url"] = _coerce("upstream_base_url", SETTINGS_SPEC["upstream_base_url"], env.upstream_base_url)
        if env.upstream_api_key:
            seed["upstream_api_key"] = env.upstream_api_key.strip()
        if env.upstream_protocol:
            seed["upstream_protocol"] = env.upstream_protocol
        if seed:
            self._store.set_settings(seed)
            self.invalidate()

    def update(self, patch: Mapping[str, Any]) -> dict[str, Any]:
        if not isinstance(patch, Mapping):
            raise SettingsError(None, "ожидается объект настроек")
        unknown = [key for key in patch if key not in SETTINGS_SPEC]
        if unknown:
            raise SettingsError(str(unknown[0]), "неизвестный параметр")
        current = self.all()
        changes: dict[str, Any] = {}
        for name, raw in patch.items():
            spec = SETTINGS_SPEC[name]
            if spec.secret and (raw is None or raw == "" or raw == []):
                continue
            try:
                changes[name] = _coerce(name, spec, raw)
            except SettingsError:
                raise
            except (ValueError, TypeError) as exc:
                raise SettingsError(name, str(exc)) from exc
        merged = {**current, **changes}
        if merged["cache_ttl_max"] and merged["cache_ttl_default"] > merged["cache_ttl_max"]:
            raise SettingsError("cache_ttl_default", "не может превышать максимальный TTL")
        if merged["require_client_api_key"] and not merged["client_api_keys"]:
            raise SettingsError("client_api_keys", "добавьте хотя бы один ключ или отключите проверку")
        if changes:
            self._store.set_settings(changes)
            self.invalidate()
        return self.public()

    def public(self) -> dict[str, Any]:
        values = self.all()
        out: dict[str, Any] = {}
        secrets: dict[str, dict[str, Any]] = {}
        for name, spec in SETTINGS_SPEC.items():
            value = values[name]
            if not spec.secret:
                out[name] = value
                continue
            if isinstance(value, list):
                out[name] = []
                secrets[name] = {"is_set": bool(value), "preview": f"{len(value)} шт." if value else ""}
            else:
                text = str(value or "")
                out[name] = ""
                secrets[name] = {
                    "is_set": bool(text),
                    "preview": ("…" + text[-4:]) if len(text) >= 4 else ("…" if text else ""),
                }
        return {
            "values": out,
            "secrets": secrets,
            "schema": [spec.as_dict() for spec in SPECS],
            "groups": GROUP_TITLES,
        }
