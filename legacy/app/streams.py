"""SSE-парсер и потоковые трансляторы между Anthropic и OpenAI."""
from __future__ import annotations

import json
import time
import uuid
from typing import Any

from .translate import ANTHROPIC_STOP_TO_OPENAI, OPENAI_FINISH_TO_ANTHROPIC, text_from_content

Frame = tuple[str | None, str]
DONE = "[DONE]"


def render_frame(frame: Frame) -> bytes:
    event, data = frame
    if event:
        return f"event: {event}\ndata: {data}\n\n".encode("utf-8")
    return f"data: {data}\n\n".encode("utf-8")


class SSEParser:
    """Инкрементальный разбор SSE: отдаёт (event, data) по мере поступления байтов."""

    def __init__(self) -> None:
        self._buffer = b""

    def feed(self, chunk: bytes) -> list[Frame]:
        self._buffer += chunk
        events: list[Frame] = []
        while True:
            raw = self._next_event()
            if raw is None:
                break
            parsed = self._parse(raw)
            if parsed:
                events.append(parsed)
        return events

    def flush(self) -> list[Frame]:
        raw, self._buffer = self._buffer, b""
        parsed = self._parse(raw)
        return [parsed] if parsed else []

    def _next_event(self) -> bytes | None:
        i1 = self._buffer.find(b"\n\n")
        i2 = self._buffer.find(b"\r\n\r\n")
        if i2 >= 0 and (i1 < 0 or i2 < i1):
            raw, self._buffer = self._buffer[:i2], self._buffer[i2 + 4 :]
            return raw
        if i1 >= 0:
            raw, self._buffer = self._buffer[:i1], self._buffer[i1 + 2 :]
            return raw
        return None

    @staticmethod
    def _parse(raw: bytes) -> Frame | None:
        event: str | None = None
        data_lines: list[str] = []
        for line in raw.decode("utf-8", "replace").split("\n"):
            line = line.rstrip("\r")
            if not line or line.startswith(":"):
                continue
            if line.startswith("event:"):
                event = line[6:].strip() or None
            elif line.startswith("data:"):
                data_lines.append(line[5:].lstrip())
        if not data_lines:
            return None
        return event, "\n".join(data_lines)


def usage_from_event(protocol: str, event: str | None, data: str) -> tuple[int, int]:
    """Извлекает (prompt_tokens, completion_tokens) из SSE-события."""
    try:
        payload = json.loads(data)
    except (json.JSONDecodeError, TypeError):
        return 0, 0
    if not isinstance(payload, dict):
        return 0, 0
    if protocol == "anthropic":
        event_type = payload.get("type") or event
        if event_type == "message_start":
            usage = (payload.get("message") or {}).get("usage") or {}
        elif event_type == "message_delta":
            usage = payload.get("usage") or {}
        else:
            return 0, 0
        return int(usage.get("input_tokens") or 0), int(usage.get("output_tokens") or 0)
    usage = payload.get("usage") or {}
    if not isinstance(usage, dict):
        return 0, 0
    return int(usage.get("prompt_tokens") or 0), int(usage.get("completion_tokens") or 0)


class AnthropicToOpenAIStream:
    """Anthropic SSE → OpenAI chat.completion.chunk."""

    def __init__(self, model: str, include_usage: bool = False) -> None:
        self.model = model
        self.include_usage = include_usage
        self.id = f"chatcmpl-{uuid.uuid4().hex[:24]}"
        self.created = int(time.time())
        self._tool_indices: dict[int, int] = {}
        self._next_tool_index = 0
        self._finish_reason = "stop"
        self._prompt_tokens = 0
        self._completion_tokens = 0
        self._role_sent = False
        self._done = False

    @property
    def usage(self) -> tuple[int, int]:
        return self._prompt_tokens, self._completion_tokens

    @property
    def done(self) -> bool:
        return self._done

    def _chunk(self, delta: dict[str, Any], finish_reason: str | None = None) -> Frame:
        payload: dict[str, Any] = {
            "id": self.id,
            "object": "chat.completion.chunk",
            "created": self.created,
            "model": self.model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason, "logprobs": None}],
        }
        if self.include_usage:
            payload["usage"] = None
        return None, json.dumps(payload, ensure_ascii=False)

    def feed(self, event: str | None, data: str) -> list[Frame]:
        frames: list[Frame] = []
        try:
            payload = json.loads(data)
        except (json.JSONDecodeError, TypeError):
            return frames
        if not isinstance(payload, dict):
            return frames
        event_type = payload.get("type") or event
        if event_type == "message_start":
            usage = (payload.get("message") or {}).get("usage") or {}
            self._prompt_tokens = int(usage.get("input_tokens") or 0)
            if not self._role_sent:
                frames.append(self._chunk({"role": "assistant", "content": ""}))
                self._role_sent = True
        elif event_type == "content_block_start":
            block = payload.get("content_block") or {}
            if block.get("type") == "tool_use":
                index = self._next_tool_index
                self._next_tool_index += 1
                self._tool_indices[int(payload.get("index") or 0)] = index
                frames.append(
                    self._chunk(
                        {
                            "tool_calls": [
                                {
                                    "index": index,
                                    "id": block.get("id") or f"call_{uuid.uuid4().hex[:24]}",
                                    "type": "function",
                                    "function": {"name": block.get("name") or "tool", "arguments": ""},
                                }
                            ]
                        }
                    )
                )
            elif block.get("type") == "text" and block.get("text"):
                frames.append(self._chunk({"content": str(block["text"])}))
        elif event_type == "content_block_delta":
            delta = payload.get("delta") or {}
            delta_type = delta.get("type")
            if delta_type == "text_delta":
                frames.append(self._chunk({"content": str(delta.get("text") or "")}))
            elif delta_type == "input_json_delta":
                index = self._tool_indices.get(int(payload.get("index") or 0))
                if index is not None:
                    frames.append(
                        self._chunk(
                            {
                                "tool_calls": [
                                    {"index": index, "function": {"arguments": str(delta.get("partial_json") or "")}}
                                ]
                            }
                        )
                    )
        elif event_type == "message_delta":
            stop_reason = (payload.get("delta") or {}).get("stop_reason")
            if stop_reason:
                self._finish_reason = ANTHROPIC_STOP_TO_OPENAI.get(stop_reason, "stop")
            usage = payload.get("usage") or {}
            if usage.get("output_tokens") is not None:
                self._completion_tokens = int(usage["output_tokens"] or 0)
            if usage.get("input_tokens") is not None:
                self._prompt_tokens = int(usage["input_tokens"] or 0)
        elif event_type == "message_stop":
            frames.extend(self._finalize())
        elif event_type == "error":
            error = payload.get("error") or {}
            frames.append(
                (
                    None,
                    json.dumps(
                        {
                            "error": {
                                "message": error.get("message") or "ошибка апстрима",
                                "type": error.get("type") or "api_error",
                                "param": None,
                                "code": error.get("type"),
                            }
                        },
                        ensure_ascii=False,
                    ),
                )
            )
            self._done = True
        return frames

    def finish(self) -> list[Frame]:
        if self._done:
            return []
        return self._finalize()

    def _finalize(self) -> list[Frame]:
        frames: list[Frame] = []
        if not self._role_sent:
            frames.append(self._chunk({"role": "assistant", "content": ""}))
            self._role_sent = True
        frames.append(self._chunk({}, self._finish_reason))
        if self.include_usage:
            total = self._prompt_tokens + self._completion_tokens
            usage_chunk = {
                "id": self.id,
                "object": "chat.completion.chunk",
                "created": self.created,
                "model": self.model,
                "choices": [],
                "usage": {
                    "prompt_tokens": self._prompt_tokens,
                    "completion_tokens": self._completion_tokens,
                    "total_tokens": total,
                },
            }
            frames.append((None, json.dumps(usage_chunk, ensure_ascii=False)))
        frames.append((None, DONE))
        self._done = True
        return frames


class OpenAIToAnthropicStream:
    """OpenAI chat.completion.chunk → Anthropic Messages SSE."""

    def __init__(self, model: str) -> None:
        self.model = model
        self.id = f"msg_{uuid.uuid4().hex[:24]}"
        self._started = False
        self._finished = False
        self._block_index = -1
        self._text_open = False
        self._tools: dict[int, int] = {}
        self._stop_reason = "end_turn"
        self._prompt_tokens = 0
        self._completion_tokens = 0

    @property
    def usage(self) -> tuple[int, int]:
        return self._prompt_tokens, self._completion_tokens

    @property
    def done(self) -> bool:
        return self._finished

    @staticmethod
    def _frame(event: str, payload: dict[str, Any]) -> Frame:
        return event, json.dumps(payload, ensure_ascii=False)

    def _start(self) -> list[Frame]:
        if self._started:
            return []
        self._started = True
        message = {
            "id": self.id,
            "type": "message",
            "role": "assistant",
            "model": self.model,
            "content": [],
            "stop_reason": None,
            "stop_sequence": None,
            "usage": {"input_tokens": self._prompt_tokens, "output_tokens": 0},
        }
        return [
            self._frame("message_start", {"type": "message_start", "message": message}),
            self._frame("ping", {"type": "ping"}),
        ]

    def feed(self, event: str | None, data: str) -> list[Frame]:
        if self._finished:
            return []
        if data.strip() == DONE:
            return self._finalize()
        try:
            payload = json.loads(data)
        except (json.JSONDecodeError, TypeError):
            return []
        if not isinstance(payload, dict):
            return []
        frames: list[Frame] = []
        if payload.get("error"):
            error = payload["error"] if isinstance(payload["error"], dict) else {"message": str(payload["error"])}
            frames.append(
                self._frame(
                    "error",
                    {
                        "type": "error",
                        "error": {"type": error.get("type") or "api_error", "message": error.get("message") or "ошибка"},
                    },
                )
            )
            self._finished = True
            return frames
        frames.extend(self._start())
        usage = payload.get("usage") or {}
        if isinstance(usage, dict) and usage:
            self._prompt_tokens = int(usage.get("prompt_tokens") or self._prompt_tokens)
            self._completion_tokens = int(usage.get("completion_tokens") or self._completion_tokens)
        for choice in payload.get("choices") or []:
            if not isinstance(choice, dict):
                continue
            delta = choice.get("delta") or {}
            content = delta.get("content")
            if isinstance(content, list):
                content = text_from_content(content)
            if isinstance(content, str) and content:
                if not self._text_open:
                    self._block_index += 1
                    self._text_open = True
                    frames.append(
                        self._frame(
                            "content_block_start",
                            {
                                "type": "content_block_start",
                                "index": self._block_index,
                                "content_block": {"type": "text", "text": ""},
                            },
                        )
                    )
                frames.append(
                    self._frame(
                        "content_block_delta",
                        {
                            "type": "content_block_delta",
                            "index": self._block_index,
                            "delta": {"type": "text_delta", "text": content},
                        },
                    )
                )
            for tool_call in delta.get("tool_calls") or []:
                if not isinstance(tool_call, dict):
                    continue
                openai_index = int(tool_call.get("index") or 0)
                function = tool_call.get("function") or {}
                if openai_index not in self._tools:
                    if self._text_open:
                        frames.append(
                            self._frame("content_block_stop", {"type": "content_block_stop", "index": self._block_index})
                        )
                        self._text_open = False
                    self._block_index += 1
                    self._tools[openai_index] = self._block_index
                    frames.append(
                        self._frame(
                            "content_block_start",
                            {
                                "type": "content_block_start",
                                "index": self._block_index,
                                "content_block": {
                                    "type": "tool_use",
                                    "id": tool_call.get("id") or f"toolu_{uuid.uuid4().hex[:24]}",
                                    "name": function.get("name") or "tool",
                                    "input": {},
                                },
                            },
                        )
                    )
                arguments = function.get("arguments")
                if arguments:
                    frames.append(
                        self._frame(
                            "content_block_delta",
                            {
                                "type": "content_block_delta",
                                "index": self._tools[openai_index],
                                "delta": {"type": "input_json_delta", "partial_json": str(arguments)},
                            },
                        )
                    )
            finish_reason = choice.get("finish_reason")
            if finish_reason:
                self._stop_reason = OPENAI_FINISH_TO_ANTHROPIC.get(finish_reason, "end_turn")
        return frames

    def finish(self) -> list[Frame]:
        if self._finished:
            return []
        return self._finalize()

    def _finalize(self) -> list[Frame]:
        frames: list[Frame] = list(self._start())
        if self._block_index == -1:
            frames.append(
                self._frame(
                    "content_block_start",
                    {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
                )
            )
            frames.append(self._frame("content_block_stop", {"type": "content_block_stop", "index": 0}))
        else:
            if self._text_open:
                frames.append(self._frame("content_block_stop", {"type": "content_block_stop", "index": self._block_index}))
                self._text_open = False
            for index in sorted(self._tools.values()):
                frames.append(self._frame("content_block_stop", {"type": "content_block_stop", "index": index}))
            self._tools.clear()
        frames.append(
            self._frame(
                "message_delta",
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": self._stop_reason, "stop_sequence": None},
                    "usage": {"input_tokens": self._prompt_tokens, "output_tokens": self._completion_tokens},
                },
            )
        )
        frames.append(self._frame("message_stop", {"type": "message_stop"}))
        self._finished = True
        return frames


def make_translator(
    *, inbound_protocol: str, upstream_protocol: str, model: str, include_usage: bool = False
) -> AnthropicToOpenAIStream | OpenAIToAnthropicStream | None:
    """Создаёт транслятор, если протоколы входа и апстрима различаются."""
    if inbound_protocol == upstream_protocol:
        return None
    if inbound_protocol == "openai":
        return AnthropicToOpenAIStream(model=model, include_usage=include_usage)
    return OpenAIToAnthropicStream(model=model)


def error_frames(inbound_protocol: str, message: str, status_code: int = 502) -> list[Frame]:
    """Финальные SSE-кадры для ошибки, возникшей до/во время стриминга."""
    if inbound_protocol == "openai":
        payload = {
            "error": {
                "message": message,
                "type": "api_error",
                "param": None,
                "code": f"http_{status_code}",
            }
        }
        return [(None, json.dumps(payload, ensure_ascii=False)), (None, DONE)]
    payload = {"type": "error", "error": {"type": "api_error", "message": message}}
    return [("error", json.dumps(payload, ensure_ascii=False))]
