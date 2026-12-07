"""HTTP-клиент для исходящего Gateway-интерфейса."""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Mapping

import httpx

from . import __version__

log = logging.getLogger("llmproxy.upstream")

RETRY_STATUS = {408, 425, 429, 500, 502, 503, 504}
_NETWORK_ERRORS = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.ReadTimeout,
    httpx.WriteTimeout,
    httpx.PoolTimeout,
    httpx.RemoteProtocolError,
    httpx.ReadError,
)


class UpstreamError(Exception):
    def __init__(self, message: str, status_code: int = 502) -> None:
        super().__init__(message)
        self.status_code = status_code


def upstream_path(protocol: str) -> str:
    return "/v1/messages" if protocol == "anthropic" else "/v1/chat/completions"


def join_url(base_url: str, path: str) -> str:
    base = (base_url or "").strip().rstrip("/")
    if not base:
        raise ValueError("upstream_base_url не задан")
    if base.endswith("/v1") and path.startswith("/v1/"):
        base = base[: -len("/v1")]
    return base + path


def build_headers(
    *,
    protocol: str,
    api_key: str,
    stream: bool,
    extra: Mapping[str, Any] | None,
    anthropic_version: str,
    client_headers: Mapping[str, str] | None = None,
) -> dict[str, str]:
    headers: dict[str, str] = {
        "content-type": "application/json",
        "accept": "text/event-stream" if stream else "application/json",
        "user-agent": f"llmproxy/{__version__}",
    }
    key = (api_key or "").strip()
    if key:
        if protocol == "anthropic":
            headers["x-api-key"] = key
        else:
            headers["authorization"] = f"Bearer {key}"
    if protocol == "anthropic":
        headers["anthropic-version"] = (anthropic_version or "2023-06-01").strip()
        beta = (client_headers or {}).get("anthropic-beta")
        if beta:
            headers["anthropic-beta"] = str(beta)
    for name, value in (extra or {}).items():
        if name and value is not None:
            headers[str(name).strip().lower()] = str(value)
    return headers


def timeout_for(seconds: float) -> httpx.Timeout:
    return httpx.Timeout(connect=10.0, read=float(seconds), write=30.0, pool=10.0)


async def send_request(
    client: httpx.AsyncClient,
    *,
    url: str,
    body: bytes,
    headers: Mapping[str, str],
    timeout: float,
    max_retries: int,
    stream: bool = False,
) -> httpx.Response:
    attempts = max(0, int(max_retries)) + 1
    last_error: Exception | None = None
    for attempt in range(attempts):
        request = client.build_request(
            "POST", url, content=body, headers=dict(headers), timeout=timeout_for(timeout)
        )
        try:
            response = await client.send(request, stream=stream)
        except _NETWORK_ERRORS as exc:
            last_error = exc
            if attempt + 1 >= attempts:
                break
            await asyncio.sleep(min(2.0, 0.25 * (2 ** attempt)))
            continue
        except httpx.HTTPError as exc:
            raise UpstreamError(f"ошибка запроса к апстриму: {exc}") from exc

        if response.status_code in RETRY_STATUS and attempt + 1 < attempts:
            delay = min(2.0, 0.25 * (2 ** attempt))
            retry_after = response.headers.get("retry-after")
            if retry_after:
                try:
                    delay = min(2.0, max(0.0, float(retry_after)))
                except ValueError:
                    pass
            await response.aclose()
            log.warning(
                "апстрим вернул %s, повтор %s/%s через %.2f c",
                response.status_code,
                attempt + 1,
                attempts - 1,
                delay,
            )
            await asyncio.sleep(delay)
            continue
        return response
    raise UpstreamError(f"апстрим недоступен: {last_error}")
