#!/usr/bin/env python3
"""Локальная заглушка LLM-апстрима для проверки шлюза без реальных трат.

Отвечает и в Anthropic-формате (/v1/messages, /v1/messages/count_tokens),
и в OpenAI-формате (/v1/chat/completions), поддерживает стриминг.
Любой API-ключ принимается.

Запуск (на хосте, порт 8099):

    python3 tests/mock_upstream.py --port 8099

Подключение из LiteLLM (контейнер видит хост как host.docker.internal):

    GW1_PROTOCOL=anthropic
    GW1_BASE_URL=http://host.docker.internal:8099
    GW1_API_KEY=mock-key
    GW1_MODEL=claude-sonnet-4-5

Это инструмент разработки/тестирования, в проде не используется.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def anthropic_message(model: str, text: str) -> dict:
    return {
        "id": "msg_mock_0001",
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": [{"type": "text", "text": text}],
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": {"input_tokens": 12, "output_tokens": 2},
    }


def openai_completion(model: str, text: str) -> dict:
    return {
        "id": "chatcmpl-mock-0001",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": text},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 12, "completion_tokens": 2, "total_tokens": 14},
    }


ANTHROPIC_STREAM = [
    (
        "message_start",
        {
            "type": "message_start",
            "message": {
                "id": "msg_mock_0001",
                "type": "message",
                "role": "assistant",
                "model": "{model}",
                "content": [],
                "stop_reason": None,
                "stop_sequence": None,
                "usage": {"input_tokens": 12, "output_tokens": 1},
            },
        },
    ),
    (
        "content_block_start",
        {
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "text", "text": ""},
        },
    ),
    (
        "content_block_delta",
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "text_delta", "text": "pong"},
        },
    ),
    ("content_block_stop", {"type": "content_block_stop", "index": 0}),
    (
        "message_delta",
        {
            "type": "message_delta",
            "delta": {"stop_reason": "end_turn", "stop_sequence": None},
            "usage": {"output_tokens": 2},
        },
    ),
    ("message_stop", {"type": "message_stop"}),
]


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "mock-upstream/1.0"

    def log_message(self, fmt: str, *args) -> None:
        sys.stderr.write("[mock] " + fmt % args + "\n")

    # ---- helpers -------------------------------------------------
    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            return json.loads(raw or b"{}")
        except json.JSONDecodeError:
            return {}

    def _json(self, payload: dict, status: int = 200) -> None:
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _sse_start(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()

    def _sse(self, data: str, event: str | None = None) -> None:
        chunk = ""
        if event:
            chunk += f"event: {event}\n"
        chunk += f"data: {data}\n\n"
        self.wfile.write(chunk.encode())
        self.wfile.flush()

    # ---- routes --------------------------------------------------
    def do_GET(self) -> None:
        if self.path.startswith("/v1/models"):
            self._json(
                {
                    "object": "list",
                    "data": [{"id": "claude-sonnet-4-5", "object": "model"}],
                }
            )
        else:
            self._json({"status": "ok", "mock": True})

    def do_POST(self) -> None:
        path = self.path.split("?")[0]
        body = self._read_json()
        model = str(body.get("model") or "claude-sonnet-4-5")
        stream = bool(body.get("stream"))

        if path.endswith("/messages/count_tokens"):
            self._json({"input_tokens": 12})
            return

        if path.endswith("/messages"):
            if not stream:
                self._json(anthropic_message(model, "pong"))
                return
            self._sse_start()
            for event, payload in ANTHROPIC_STREAM:
                self._sse(json.dumps(payload).replace("{model}", model), event)
            return

        if path.endswith("/chat/completions") or path.endswith("/completions"):
            if not stream:
                self._json(openai_completion(model, "pong"))
                return
            self._sse_start()
            created = int(time.time())
            base = {
                "id": "chatcmpl-mock-0001",
                "object": "chat.completion.chunk",
                "created": created,
                "model": model,
            }
            self._sse(
                json.dumps(
                    {
                        **base,
                        "choices": [
                            {
                                "index": 0,
                                "delta": {"role": "assistant", "content": ""},
                                "finish_reason": None,
                            }
                        ],
                    }
                )
            )
            self._sse(
                json.dumps(
                    {
                        **base,
                        "choices": [
                            {
                                "index": 0,
                                "delta": {"content": "pong"},
                                "finish_reason": None,
                            }
                        ],
                    }
                )
            )
            self._sse(
                json.dumps(
                    {
                        **base,
                        "choices": [
                            {"index": 0, "delta": {}, "finish_reason": "stop"}
                        ],
                    }
                )
            )
            self._sse("[DONE]")
            return

        self._json(
            {"error": {"message": f"mock: unknown path {path}", "type": "not_found"}},
            404,
        )


def main() -> None:
    parser = argparse.ArgumentParser(description="Mock LLM upstream for LLMProxy tests")
    parser.add_argument("--port", type=int, default=8099)
    parser.add_argument("--host", default="0.0.0.0")
    args = parser.parse_args()

    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"[mock] listening on http://{args.host}:{args.port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
