"""SQLite-хранилище: настройки, кэш ответов, журнал запросов, сессии."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Mapping

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS cache (
    key TEXT PRIMARY KEY,
    protocol TEXT NOT NULL,
    model TEXT,
    status INTEGER NOT NULL,
    content_type TEXT NOT NULL,
    headers TEXT NOT NULL,
    body BLOB NOT NULL,
    size INTEGER NOT NULL,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    last_used_at REAL NOT NULL,
    hits INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_cache_expires ON cache(expires_at);
CREATE INDEX IF NOT EXISTS idx_cache_last_used ON cache(last_used_at);
CREATE TABLE IF NOT EXISTS requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    protocol TEXT NOT NULL,
    endpoint TEXT NOT NULL,
    model TEXT,
    upstream_model TEXT,
    upstream_protocol TEXT,
    stream INTEGER NOT NULL DEFAULT 0,
    cache TEXT NOT NULL DEFAULT 'bypass',
    status INTEGER NOT NULL,
    latency_ms REAL NOT NULL DEFAULT 0,
    upstream_ms REAL,
    prompt_tokens INTEGER DEFAULT 0,
    completion_tokens INTEGER DEFAULT 0,
    total_tokens INTEGER DEFAULT 0,
    client_ip TEXT,
    error TEXT
);
CREATE INDEX IF NOT EXISTS idx_requests_ts ON requests(ts);
CREATE TABLE IF NOT EXISTS admin_sessions (
    token_hash TEXT PRIMARY KEY,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    ip TEXT
);
CREATE TABLE IF NOT EXISTS providers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    label TEXT NOT NULL DEFAULT '',
    protocol TEXT NOT NULL DEFAULT 'anthropic',
    base_url TEXT NOT NULL DEFAULT '',
    api_key TEXT NOT NULL DEFAULT '',
    anthropic_version TEXT NOT NULL DEFAULT '2023-06-01',
    extra_headers TEXT NOT NULL DEFAULT '{}',
    models TEXT NOT NULL DEFAULT '[]',
    model_map TEXT NOT NULL DEFAULT '{}',
    enabled INTEGER NOT NULL DEFAULT 1,
    priority INTEGER NOT NULL DEFAULT 100,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
"""

_STATS_AGG = """
SELECT COUNT(*) AS requests,
       COALESCE(SUM(cache = 'hit'), 0) AS cache_hits,
       COALESCE(SUM(cache = 'miss'), 0) AS cache_misses,
       COALESCE(SUM(cache = 'bypass'), 0) AS cache_bypass,
       COALESCE(SUM(status >= 400), 0) AS errors,
       COALESCE(AVG(latency_ms), 0) AS avg_latency_ms,
       COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,
       COALESCE(SUM(completion_tokens), 0) AS completion_tokens,
       COALESCE(SUM(total_tokens), 0) AS total_tokens,
       COUNT(DISTINCT model) AS models
FROM requests
"""

_BREAKDOWN_COLUMNS = {"protocol", "model", "cache", "upstream_protocol"}


class Store:
    """Тонкая обёртка над sqlite3 с единым соединением и блокировкой."""

    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False, timeout=30.0)
        self._conn.row_factory = sqlite3.Row
        with self._lock, self._conn:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.executescript(SCHEMA)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # --- настройки и метаданные -------------------------------------------------
    def get_setting(self, key: str) -> Any:
        row = self._query_one("SELECT value FROM settings WHERE key = ?", (key,))
        return json.loads(row["value"]) if row else None

    def settings_map(self) -> dict[str, Any]:
        with self._lock:
            rows = self._conn.execute("SELECT key, value FROM settings").fetchall()
        return {row["key"]: json.loads(row["value"]) for row in rows}

    def set_settings(self, values: dict[str, Any]) -> None:
        now = time.time()
        with self._lock, self._conn:
            self._conn.executemany(
                "INSERT INTO settings(key, value, updated_at) VALUES(?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                [(key, json.dumps(value, ensure_ascii=False), now) for key, value in values.items()],
            )

    def get_meta(self, key: str, default: Any = None) -> Any:
        row = self._query_one("SELECT value FROM meta WHERE key = ?", (key,))
        return row["value"] if row else default

    def set_meta(self, key: str, value: Any) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO meta(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, str(value)),
            )

    # --- кэш ----------------------------------------------------------------------
    def cache_lookup(self, key: str, now: float | None = None) -> dict[str, Any] | None:
        now = time.time() if now is None else now
        with self._lock:
            row = self._conn.execute("SELECT * FROM cache WHERE key = ?", (key,)).fetchone()
            if row is None:
                return None
            if row["expires_at"] <= now:
                with self._conn:
                    self._conn.execute("DELETE FROM cache WHERE key = ?", (key,))
                return None
            with self._conn:
                self._conn.execute(
                    "UPDATE cache SET hits = hits + 1, last_used_at = ? WHERE key = ?", (now, key)
                )
            data = dict(row)
            data["hits"] = int(data["hits"]) + 1
            return data

    def cache_store(
        self,
        *,
        key: str,
        protocol: str,
        model: str | None,
        status: int,
        content_type: str,
        headers: dict[str, str],
        body: bytes,
        ttl: int,
        max_entries: int = 0,
    ) -> None:
        now = time.time()
        expires_at = now + max(1, int(ttl))
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO cache(key, protocol, model, status, content_type, headers, body, size, "
                "created_at, expires_at, last_used_at, hits) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0) "
                "ON CONFLICT(key) DO UPDATE SET protocol = excluded.protocol, model = excluded.model, "
                "status = excluded.status, content_type = excluded.content_type, "
                "headers = excluded.headers, body = excluded.body, size = excluded.size, "
                "created_at = excluded.created_at, expires_at = excluded.expires_at, "
                "last_used_at = excluded.last_used_at, hits = 0",
                (
                    key,
                    protocol,
                    model,
                    int(status),
                    content_type,
                    json.dumps(headers or {}, ensure_ascii=False),
                    body,
                    len(body),
                    now,
                    expires_at,
                    now,
                ),
            )
            self._enforce_max_entries(max_entries)

    def _enforce_max_entries(self, max_entries: int) -> None:
        if not max_entries or max_entries <= 0:
            return
        count = self._conn.execute("SELECT COUNT(*) AS c FROM cache").fetchone()["c"]
        excess = int(count) - int(max_entries)
        if excess > 0:
            self._conn.execute(
                "DELETE FROM cache WHERE key IN "
                "(SELECT key FROM cache ORDER BY last_used_at ASC LIMIT ?)",
                (excess,),
            )

    def cache_delete(self, key: str) -> bool:
        with self._lock, self._conn:
            cur = self._conn.execute("DELETE FROM cache WHERE key = ?", (key,))
        return cur.rowcount > 0

    def cache_purge(self, model: str | None = None) -> int:
        with self._lock, self._conn:
            if model:
                cur = self._conn.execute("DELETE FROM cache WHERE model = ?", (model,))
            else:
                cur = self._conn.execute("DELETE FROM cache")
        return int(cur.rowcount or 0)

    def cache_entries(self, limit: int = 50, offset: int = 0) -> tuple[list[dict[str, Any]], int]:
        limit = max(1, min(int(limit), 500))
        offset = max(0, int(offset))
        with self._lock:
            total = int(self._conn.execute("SELECT COUNT(*) AS c FROM cache").fetchone()["c"])
            rows = self._conn.execute(
                "SELECT key, protocol, model, status, content_type, size, created_at, expires_at, "
                "last_used_at, hits FROM cache ORDER BY last_used_at DESC LIMIT ? OFFSET ?",
                (limit, offset),
            ).fetchall()
        return [dict(row) for row in rows], total

    def cache_summary(self) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS entries, COALESCE(SUM(size), 0) AS size_bytes, "
                "COALESCE(SUM(hits), 0) AS hits, "
                "COALESCE(SUM(CASE WHEN expires_at <= ? THEN 1 ELSE 0 END), 0) AS expired, "
                "MIN(created_at) AS oldest, MAX(created_at) AS newest FROM cache",
                (now,),
            ).fetchone()
        return {key: row[key] for key in row.keys()}

    def prune(
        self,
        *,
        now: float | None = None,
        max_entries: int = 0,
        request_retention_days: int = 0,
    ) -> dict[str, int]:
        now = time.time() if now is None else now
        with self._lock, self._conn:
            removed_cache = self._conn.execute("DELETE FROM cache WHERE expires_at <= ?", (now,)).rowcount
            self._enforce_max_entries(max_entries)
            removed_logs = 0
            if request_retention_days and request_retention_days > 0:
                cutoff = now - request_retention_days * 86400
                removed_logs = self._conn.execute("DELETE FROM requests WHERE ts < ?", (cutoff,)).rowcount
            self._conn.execute("DELETE FROM admin_sessions WHERE expires_at <= ?", (now,))
        return {"cache": int(removed_cache or 0), "requests": int(removed_logs or 0)}

    # --- журнал запросов ----------------------------------------------------------
    def log_request(
        self,
        *,
        ts: float,
        protocol: str,
        endpoint: str,
        model: str | None = None,
        upstream_model: str | None = None,
        upstream_protocol: str | None = None,
        stream: int = 0,
        cache: str = "bypass",
        status: int = 200,
        latency_ms: float = 0.0,
        upstream_ms: float | None = None,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        total_tokens: int = 0,
        client_ip: str | None = None,
        error: str | None = None,
    ) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO requests(ts, protocol, endpoint, model, upstream_model, upstream_protocol, "
                "stream, cache, status, latency_ms, upstream_ms, prompt_tokens, completion_tokens, "
                "total_tokens, client_ip, error) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    float(ts),
                    protocol,
                    endpoint,
                    model,
                    upstream_model,
                    upstream_protocol,
                    int(stream),
                    cache,
                    int(status),
                    float(latency_ms),
                    None if upstream_ms is None else float(upstream_ms),
                    int(prompt_tokens or 0),
                    int(completion_tokens or 0),
                    int(total_tokens or 0),
                    client_ip,
                    (error or None),
                ),
            )

    def stats_summary(self, since: float | None = None) -> dict[str, Any]:
        query = _STATS_AGG + (" WHERE ts >= ?" if since is not None else "")
        params = (float(since),) if since is not None else ()
        row = self._query_one(query, params)
        result = dict(row) if row else {}
        for key in ("requests", "cache_hits", "cache_misses", "cache_bypass", "errors", "models"):
            result[key] = int(result.get(key) or 0)
        for key in ("avg_latency_ms",):
            result[key] = float(result.get(key) or 0.0)
        for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
            result[key] = int(result.get(key) or 0)
        return result

    def stats_series(self, since: float) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT CAST(ts / 3600 AS INTEGER) AS bucket, COUNT(*) AS requests, "
                "COALESCE(SUM(cache = 'hit'), 0) AS cache_hits, "
                "COALESCE(SUM(status >= 400), 0) AS errors, "
                "COALESCE(SUM(total_tokens), 0) AS total_tokens, "
                "COALESCE(AVG(latency_ms), 0) AS avg_latency_ms "
                "FROM requests WHERE ts >= ? GROUP BY bucket ORDER BY bucket",
                (float(since),),
            ).fetchall()
        return [dict(row) for row in rows]

    def stats_breakdown(self, since: float, column: str) -> list[dict[str, Any]]:
        if column not in _BREAKDOWN_COLUMNS:
            raise ValueError(f"unsupported breakdown column: {column}")
        with self._lock:
            rows = self._conn.execute(
                f"SELECT COALESCE({column}, '(unknown)') AS name, COUNT(*) AS requests, "
                "COALESCE(SUM(cache = 'hit'), 0) AS cache_hits, "
                "COALESCE(SUM(status >= 400), 0) AS errors, "
                "COALESCE(AVG(latency_ms), 0) AS avg_latency_ms, "
                "COALESCE(SUM(total_tokens), 0) AS total_tokens "
                f"FROM requests WHERE ts >= ? GROUP BY {column} ORDER BY requests DESC LIMIT 20",
                (float(since),),
            ).fetchall()
        return [dict(row) for row in rows]

    def recent_requests(self, limit: int = 50) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 1000))
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM requests ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(row) for row in rows]

    def purge_requests(self, older_than: float | None = None) -> int:
        with self._lock, self._conn:
            if older_than is None:
                cur = self._conn.execute("DELETE FROM requests")
            else:
                cur = self._conn.execute("DELETE FROM requests WHERE ts < ?", (float(older_than),))
        return int(cur.rowcount or 0)

    # --- сессии админки ------------------------------------------------------------
    def create_session(self, token_hash: str, created_at: float, expires_at: float, ip: str | None) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO admin_sessions(token_hash, created_at, expires_at, ip) "
                "VALUES(?, ?, ?, ?)",
                (token_hash, float(created_at), float(expires_at), ip),
            )

    def session_valid(self, token_hash: str, now: float) -> bool:
        row = self._query_one(
            "SELECT expires_at FROM admin_sessions WHERE token_hash = ?", (token_hash,)
        )
        if not row:
            return False
        if float(row["expires_at"]) <= now:
            self.delete_session(token_hash)
            return False
        return True

    def delete_session(self, token_hash: str) -> None:
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM admin_sessions WHERE token_hash = ?", (token_hash,))

    def purge_sessions(self) -> None:
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM admin_sessions")

    # --- шлюзы-провайдеры ----------------------------------------------------------
    def providers_all(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM providers ORDER BY priority ASC, name ASC"
            ).fetchall()
        return [self._provider_row(row) for row in rows]

    def provider_get(self, name: str) -> dict[str, Any] | None:
        row = self._query_one("SELECT * FROM providers WHERE name = ?", (str(name),))
        return self._provider_row(row) if row else None

    def provider_upsert(self, data: Mapping[str, Any]) -> dict[str, Any]:
        name = str(data.get("name") or "").strip()
        if not name:
            raise ValueError("имя провайдера не задано")
        now = time.time()
        existing = self.provider_get(name)
        created_at = float(existing["created_at"]) if existing else now
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO providers(name, label, protocol, base_url, api_key, anthropic_version, "
                "extra_headers, models, model_map, enabled, priority, created_at, updated_at) "
                "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(name) DO UPDATE SET label = excluded.label, protocol = excluded.protocol, "
                "base_url = excluded.base_url, api_key = excluded.api_key, "
                "anthropic_version = excluded.anthropic_version, extra_headers = excluded.extra_headers, "
                "models = excluded.models, model_map = excluded.model_map, enabled = excluded.enabled, "
                "priority = excluded.priority, updated_at = excluded.updated_at",
                (
                    name,
                    str(data.get("label") or ""),
                    str(data.get("protocol") or "anthropic"),
                    str(data.get("base_url") or ""),
                    str(data.get("api_key") or ""),
                    str(data.get("anthropic_version") or "2023-06-01"),
                    json.dumps(data.get("extra_headers") or {}, ensure_ascii=False),
                    json.dumps(list(data.get("models") or []), ensure_ascii=False),
                    json.dumps(data.get("model_map") or {}, ensure_ascii=False),
                    1 if data.get("enabled", True) else 0,
                    int(data.get("priority") or 100),
                    created_at,
                    now,
                ),
            )
        row = self.provider_get(name)
        if row is None:  # pragma: no cover - защита от гонки
            raise RuntimeError("не удалось сохранить провайдера")
        return row

    def provider_delete(self, name: str) -> bool:
        with self._lock, self._conn:
            cur = self._conn.execute("DELETE FROM providers WHERE name = ?", (str(name),))
        return bool(cur.rowcount)

    @staticmethod
    def _provider_row(row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        data["extra_headers"] = _load_json_column(data.get("extra_headers"), {})
        data["models"] = _load_json_column(data.get("models"), [])
        data["model_map"] = _load_json_column(data.get("model_map"), {})
        data["enabled"] = bool(data.get("enabled"))
        return data

    # --- вспомогательное ------------------------------------------------------------
    def _query_one(self, query: str, params: tuple = ()) -> sqlite3.Row | None:
        with self._lock:
            return self._conn.execute(query, params).fetchone()


def _load_json_column(value: Any, default: Any) -> Any:
    if value is None or value == "":
        return default
    if isinstance(value, (dict, list)):
        return value
    try:
        parsed = json.loads(str(value))
    except (TypeError, ValueError):
        return default
    if isinstance(default, dict) and not isinstance(parsed, dict):
        return default
    if isinstance(default, list) and not isinstance(parsed, list):
        return default
    return parsed

