"""Пароли администратора, сессии и проверка ключей клиентов."""
from __future__ import annotations

import hashlib
import hmac
import secrets
import threading
import time
from typing import Iterable

from fastapi import HTTPException, Request

from .store import Store

COOKIE_NAME = "llmproxy_admin"
_SCRYPT_N = 2 ** 14
_SCRYPT_R = 8
_SCRYPT_P = 1
_DKLEN = 32


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(
        password.encode("utf-8"), salt=salt, n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P, dklen=_DKLEN
    )
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str | None) -> bool:
    if not stored or not password:
        return False
    try:
        scheme, n, r, p, salt_hex, hash_hex = stored.split("$")
        if scheme != "scrypt":
            return False
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(hash_hex)
        digest = hashlib.scrypt(
            password.encode("utf-8"), salt=salt, n=int(n), r=int(r), p=int(p), dklen=len(expected)
        )
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(digest, expected)


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def create_session(store: Store, ttl_seconds: int, ip: str | None = None) -> tuple[str, float]:
    token = secrets.token_urlsafe(32)
    now = time.time()
    expires_at = now + max(60, int(ttl_seconds))
    store.create_session(_token_hash(token), now, expires_at, ip)
    return token, expires_at


def verify_session(store: Store, token: str | None) -> bool:
    if not token:
        return False
    return store.session_valid(_token_hash(token), time.time())


def destroy_session(store: Store, token: str | None) -> None:
    if token:
        store.delete_session(_token_hash(token))


def ensure_admin_password(store: Store, env_password: str) -> str | None:
    """Создаёт хэш пароля при первом старте.

    Возвращает сгенерированный пароль (чтобы вызвать его в лог), либо None.
    """
    if store.get_meta("admin_password_hash"):
        return None
    password = (env_password or "").strip()
    generated = not password
    if generated:
        password = secrets.token_urlsafe(12)
    store.set_meta("admin_password_hash", hash_password(password))
    store.set_meta("admin_password_updated_at", str(time.time()))
    return password if generated else None


def change_admin_password(store: Store, current: str, new: str) -> None:
    stored = store.get_meta("admin_password_hash")
    if not verify_password(current, stored):
        raise ValueError("текущий пароль неверен")
    if len(new or "") < 8:
        raise ValueError("новый пароль должен содержать минимум 8 символов")
    if hmac.compare_digest(current, new):
        raise ValueError("новый пароль должен отличаться от текущего")
    store.set_meta("admin_password_hash", hash_password(new))
    store.set_meta("admin_password_updated_at", str(time.time()))
    store.purge_sessions()


def require_admin(request: Request) -> None:
    store: Store = request.app.state.store
    if not verify_session(store, request.cookies.get(COOKIE_NAME)):
        raise HTTPException(status_code=401, detail="требуется авторизация администратора")


def extract_client_key(headers) -> str:
    auth = (headers.get("authorization") or "").strip()
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return (headers.get("x-api-key") or "").strip()


def client_key_allowed(key: str, allowed: Iterable[str]) -> bool:
    if not key:
        return False
    return any(item and hmac.compare_digest(key, str(item)) for item in allowed)


class LoginThrottle:
    """Простейшее ограничение перебора пароля админки."""

    def __init__(self, limit: int = 10, window: float = 900.0) -> None:
        self.limit = limit
        self.window = window
        self._failures: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def _recent(self, ip: str) -> list[float]:
        now = time.time()
        items = [ts for ts in self._failures.get(ip, []) if now - ts < self.window]
        if items:
            self._failures[ip] = items
        else:
            self._failures.pop(ip, None)
        return items

    def check(self, ip: str) -> None:
        with self._lock:
            if len(self._recent(ip)) >= self.limit:
                raise HTTPException(
                    status_code=429,
                    detail="слишком много неудачных попыток входа, повторите позже",
                )

    def fail(self, ip: str) -> None:
        with self._lock:
            self._failures.setdefault(ip, []).append(time.time())

    def reset(self, ip: str) -> None:
        with self._lock:
            self._failures.pop(ip, None)
