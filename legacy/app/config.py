"""Настройки, читаемые из переменных окружения при старте контейнера."""
from __future__ import annotations

import os
from dataclasses import dataclass

DEFAULT_PORT = 8080
DEFAULT_DATA_DIR = "/data"
DEFAULT_MAX_BODY_MB = 25


def _env(name: str, default: str = "") -> str:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip() or default


def _env_raw(name: str, default: str = "") -> str:
    """Значение без strip — пароли и ключи могут содержать пробелы."""
    raw = os.environ.get(name)
    return default if raw is None else raw


@dataclass(frozen=True)
class EnvSettings:
    """Переменные окружения. Используются как начальные значения настроек."""

    port: int = DEFAULT_PORT
    data_dir: str = DEFAULT_DATA_DIR
    admin_password: str = ""
    upstream_base_url: str = ""
    upstream_api_key: str = ""
    upstream_protocol: str = ""
    log_level: str = "info"
    max_body_bytes: int = DEFAULT_MAX_BODY_MB * 1024 * 1024

    @classmethod
    def from_env(cls) -> "EnvSettings":
        port_raw = _env("LLMPROXY_PORT", _env("PORT", str(DEFAULT_PORT)))
        try:
            port = int(port_raw)
        except ValueError as exc:
            raise ValueError(f"некорректный LLMPROXY_PORT: {port_raw!r}") from exc
        if not 1 <= port <= 65535:
            raise ValueError(f"LLMPROXY_PORT вне диапазона: {port}")

        size_raw = _env("LLMPROXY_MAX_BODY_MB", str(DEFAULT_MAX_BODY_MB))
        try:
            max_body_bytes = int(float(size_raw) * 1024 * 1024)
        except ValueError as exc:
            raise ValueError(f"некорректный LLMPROXY_MAX_BODY_MB: {size_raw!r}") from exc
        if max_body_bytes <= 0:
            raise ValueError("LLMPROXY_MAX_BODY_MB должен быть больше нуля")

        protocol = _env("UPSTREAM_PROTOCOL").lower()
        if protocol and protocol not in {"anthropic", "openai"}:
            raise ValueError("UPSTREAM_PROTOCOL должен быть anthropic или openai")

        return cls(
            port=port,
            data_dir=_env("DATA_DIR", DEFAULT_DATA_DIR),
            admin_password=_env_raw("ADMIN_PASSWORD"),
            upstream_base_url=_env("UPSTREAM_BASE_URL"),
            upstream_api_key=_env_raw("UPSTREAM_API_KEY"),
            upstream_protocol=protocol,
            log_level=_env("LOG_LEVEL", "info").lower(),
            max_body_bytes=max_body_bytes,
        )
