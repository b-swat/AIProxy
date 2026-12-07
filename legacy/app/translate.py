"""Трансляция запросов и ответов между Anthropic Messages и OpenAI Chat Completions."""
from __future__ import annotations

import json
import time
import uuid
from typing import Any

ANTHROPIC_STOP_TO_OPENAI = {
    "end_turn": "stop",
    "max_tokens": "length",
    "stop_sequence": "stop",
    "tool_use": "tool_calls",
    "refusal": "content_filter",
    "pause_turn": "stop",
}

OPENAI_FINISH_TO_ANTHROPIC = {
    "stop": "end_turn",
    "length": "max_tokens",
    "tool_calls": "tool_use",
    "function_call": "tool_use",
    "content_filter": "refusal",
}


def _json_object(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def text_from_content(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict):
                if part.get("type") in ("text", "input_text", "output_text"):
                    parts.append(str(part.get("text") or ""))
                elif "text" in part and isinstance(part["text"], str):
                    parts.append(part["text"])
        return "".join(parts)
    return str(content)


def _openai_image_to_anthropic(image_url: Any) -> dict[str, Any] | None:
    if isinstance(image_url, dict):
        url = image_url.get("url") or ""
    else:
        url = str(image_url or "")
    if not url:
        return None
    if url.startswith("data:"):
        header, _, data = url.partition(",")
        media_type = "image/png"
        if ";" in header:
            media_type = header[5:].split(";", 1)[0] or media_type
        return {"type": "image", "source": {"type": "base64", "media_type": media_type, "data": data}}
    return {"type": "image", "source": {"type": "url", "url": url}}


def openai_content_to_anthropic(content: Any) -> list[dict[str, Any]]:
    """Контент сообщения OpenAI → массив блоков Anthropic."""
    if content is None:
        return []
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content else []
    blocks: list[dict[str, Any]] = []
    part_list = content if isinstance(content, list) else [content]
    for part in part_list:
        if isinstance(part, str):
            if part:
                blocks.append({"type": "text", "text": part})
            continue
        if not isinstance(part, dict):
            continue
        ptype = part.get("type")
        if ptype in ("text", "input_text", "output_text"):
            text = str(part.get("text") or "")
            if text:
                blocks.append({"type": "text", "text": text})
        elif ptype in ("image_url", "input_image"):
            block = _openai_image_to_anthropic(part.get("image_url") or part.get("image") or part.get("url"))
            if block:
                blocks.append(block)
    return blocks


def anthropic_content_to_openai(content: Any) -> str | list[dict[str, Any]]:
    """Контент сообщения Anthropic → строка или массив частей OpenAI."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    parts: list[dict[str, Any]] = []
    for block in content if isinstance(content, list) else [content]:
        if isinstance(block, str):
            parts.append({"type": "text", "text": block})
            continue
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text":
            parts.append({"type": "text", "text": str(block.get("text") or "")})
        elif btype == "image":
            source = block.get("source") or {}
            if source.get("type") == "base64":
                media_type = source.get("media_type") or "image/png"
                url = f"data:{media_type};base64,{source.get('data') or ''}"
            else:
                url = str(source.get("url") or "")
            if url:
                parts.append({"type": "image_url", "image_url": {"url": url}})
        elif btype == "document":
            source = block.get("source") or {}
            text = text_from_content(source.get("data"))
            if text:
                parts.append({"type": "text", "text": text})
    if parts and all(part["type"] == "text" for part in parts):
        return "".join(part["text"] for part in parts)
    if not parts:
        return ""
    return parts


def _openai_tools_to_anthropic(tools: Any) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for tool in tools or []:
        if not isinstance(tool, dict):
            continue
        if tool.get("type") not in (None, "function"):
            continue
        function = tool.get("function") or {}
        name = function.get("name")
        if not name:
            continue
        item: dict[str, Any] = {
            "name": name,
            "input_schema": function.get("parameters") or {"type": "object", "properties": {}},
        }
        if function.get("description"):
            item["description"] = function["description"]
        result.append(item)
    return result


def _openai_tool_choice_to_anthropic(choice: Any) -> dict[str, Any] | None:
    if isinstance(choice, str):
        return {"auto": {"type": "auto"}, "required": {"type": "any"}, "none": {"type": "none"}}.get(choice)
    if isinstance(choice, dict):
        function = choice.get("function") or {}
        if function.get("name"):
            return {"type": "tool", "name": function["name"]}
    return None


def _anthropic_tools_to_openai(tools: Any) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for tool in tools or []:
        if not isinstance(tool, dict) or not tool.get("name"):
            continue
        function: dict[str, Any] = {
            "name": tool["name"],
            "parameters": tool.get("input_schema") or {"type": "object", "properties": {}},
        }
        if tool.get("description"):
            function["description"] = tool["description"]
        result.append({"type": "function", "function": function})
    return result


def _anthropic_tool_choice_to_openai(choice: Any) -> Any:
    if not isinstance(choice, dict):
        return None
    choice_type = choice.get("type")
    if choice_type == "auto":
        return "auto"
    if choice_type == "any":
        return "required"
    if choice_type == "none":
        return "none"
    if choice_type == "tool" and choice.get("name"):
        return {"type": "function", "function": {"name": choice["name"]}}
    return None


def openai_to_anthropic_request(body: dict[str, Any], default_max_tokens: int = 4096) -> dict[str, Any]:
    system_parts: list[str] = []
    messages: list[dict[str, Any]] = []

    def push(role: str, blocks: list[dict[str, Any]]) -> None:
        if not blocks:
            return
        if messages and messages[-1]["role"] == role:
            messages[-1]["content"].extend(blocks)
        else:
            messages.append({"role": role, "content": list(blocks)})

    for message in body.get("messages") or []:
        if not isinstance(message, dict):
            continue
        role = str(message.get("role") or "user").lower()
        if role in ("system", "developer"):
            text = text_from_content(message.get("content"))
            if text:
                system_parts.append(text)
            continue
        if role == "assistant":
            blocks: list[dict[str, Any]] = []
            text = text_from_content(message.get("content"))
            if text:
                blocks.append({"type": "text", "text": text})
            for call in message.get("tool_calls") or []:
                if not isinstance(call, dict):
                    continue
                function = call.get("function") or {}
                blocks.append(
                    {
                        "type": "tool_use",
                        "id": call.get("id") or f"toolu_{uuid.uuid4().hex[:24]}",
                        "name": function.get("name") or "tool",
                        "input": _json_object(function.get("arguments")),
                    }
                )
            push("assistant", blocks)
            continue
        if role in ("tool", "function"):
            tool_use_id = str(message.get("tool_call_id") or message.get("name") or "")
            push(
                "user",
                [
                    {
                        "type": "tool_result",
                        "tool_use_id": tool_use_id,
                        "content": text_from_content(message.get("content")),
                    }
                ],
            )
            continue
        push("user", openai_content_to_anthropic(message.get("content")))

    if not messages:
        messages = [{"role": "user", "content": [{"type": "text", "text": ""}]}]
    if messages[0]["role"] != "user":
        messages.insert(0, {"role": "user", "content": [{"type": "text", "text": ""}]})

    max_tokens = body.get("max_tokens") or body.get("max_completion_tokens") or default_max_tokens
    request: dict[str, Any] = {
        "model": body.get("model") or "",
        "max_tokens": int(max_tokens),
        "messages": messages,
    }
    if system_parts:
        request["system"] = "\n\n".join(system_parts)
    if body.get("temperature") is not None:
        request["temperature"] = float(body["temperature"])
    if body.get("top_p") is not None:
        request["top_p"] = float(body["top_p"])
    stop = body.get("stop")
    if isinstance(stop, str) and stop:
        request["stop_sequences"] = [stop]
    elif isinstance(stop, list):
        sequences = [str(item) for item in stop if str(item)]
        if sequences:
            request["stop_sequences"] = sequences[:4]
    tools = _openai_tools_to_anthropic(body.get("tools"))
    if tools:
        request["tools"] = tools
        tool_choice = _openai_tool_choice_to_anthropic(body.get("tool_choice"))
        if tool_choice:
            request["tool_choice"] = tool_choice
    if body.get("stream"):
        request["stream"] = True
    return request


def anthropic_to_openai_request(body: dict[str, Any], *, max_tokens_field: str = "max_tokens") -> dict[str, Any]:
    messages: list[dict[str, Any]] = []
    system = text_from_content(body.get("system"))
    if system:
        messages.append({"role": "system", "content": system})
    for message in body.get("messages") or []:
        if not isinstance(message, dict):
            continue
        role = message.get("role")
        content = message.get("content")
        if isinstance(content, str):
            blocks: list[Any] = [{"type": "text", "text": content}]
        elif isinstance(content, list):
            blocks = content
        else:
            blocks = []
        if role == "assistant":
            texts: list[str] = []
            tool_calls: list[dict[str, Any]] = []
            for block in blocks:
                if not isinstance(block, dict):
                    continue
                block_type = block.get("type")
                if block_type == "text":
                    texts.append(str(block.get("text") or ""))
                elif block_type == "tool_use":
                    tool_calls.append(
                        {
                            "id": block.get("id") or f"call_{uuid.uuid4().hex[:24]}",
                            "type": "function",
                            "function": {
                                "name": block.get("name") or "tool",
                                "arguments": json.dumps(block.get("input") or {}, ensure_ascii=False),
                            },
                        }
                    )
            item: dict[str, Any] = {
                "role": "assistant",
                "content": "".join(texts) if texts else (None if tool_calls else ""),
            }
            if tool_calls:
                item["tool_calls"] = tool_calls
            messages.append(item)
            continue
        tool_results: list[dict[str, Any]] = []
        other_blocks: list[Any] = []
        for block in blocks:
            if isinstance(block, dict) and block.get("type") == "tool_result":
                tool_results.append(
                    {
                        "role": "tool",
                        "tool_call_id": str(block.get("tool_use_id") or ""),
                        "content": text_from_content(block.get("content")),
                    }
                )
            elif isinstance(block, (dict, str)):
                other_blocks.append(block)
        messages.extend(tool_results)
        if other_blocks:
            messages.append({"role": "user", "content": anthropic_content_to_openai(other_blocks)})

    if not messages:
        messages = [{"role": "user", "content": ""}]

    max_tokens = int(body.get("max_tokens") or 4096)
    request: dict[str, Any] = {"model": body.get("model") or "", "messages": messages}
    if max_tokens_field == "max_completion_tokens":
        request["max_completion_tokens"] = max_tokens
    else:
        request["max_tokens"] = max_tokens
    if body.get("temperature") is not None:
        request["temperature"] = float(body["temperature"])
    if body.get("top_p") is not None:
        request["top_p"] = float(body["top_p"])
    stop_sequences = body.get("stop_sequences")
    if isinstance(stop_sequences, list) and stop_sequences:
        request["stop"] = [str(item) for item in stop_sequences]
    tools = _anthropic_tools_to_openai(body.get("tools"))
    if tools:
        request["tools"] = tools
        tool_choice = _anthropic_tool_choice_to_openai(body.get("tool_choice"))
        if tool_choice is not None:
            request["tool_choice"] = tool_choice
    if body.get("stream"):
        request["stream"] = True
        request["stream_options"] = {"include_usage": True}
    return request


def anthropic_to_openai_response(data: dict[str, Any], requested_model: str | None = None) -> dict[str, Any]:
    content = data.get("content") or []
    texts: list[str] = []
    tool_calls: list[dict[str, Any]] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text":
            texts.append(str(block.get("text") or ""))
        elif block.get("type") == "tool_use":
            tool_calls.append(
                {
                    "id": block.get("id") or f"call_{uuid.uuid4().hex[:24]}",
                    "type": "function",
                    "function": {
                        "name": block.get("name") or "tool",
                        "arguments": json.dumps(block.get("input") or {}, ensure_ascii=False),
                    },
                }
            )
    message: dict[str, Any] = {
        "role": "assistant",
        "content": "".join(texts) if texts else (None if tool_calls else ""),
    }
    if tool_calls:
        message["tool_calls"] = tool_calls
    usage = data.get("usage") or {}
    prompt_tokens = int(usage.get("input_tokens") or 0)
    completion_tokens = int(usage.get("output_tokens") or 0)
    return {
        "id": f"chatcmpl-{uuid.uuid4().hex[:24]}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": requested_model or data.get("model") or "",
        "choices": [
            {
                "index": 0,
                "message": message,
                "finish_reason": ANTHROPIC_STOP_TO_OPENAI.get(data.get("stop_reason"), "stop"),
                "logprobs": None,
            }
        ],
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        },
    }


def openai_to_anthropic_response(data: dict[str, Any], requested_model: str | None = None) -> dict[str, Any]:
    choices = data.get("choices") or []
    choice = choices[0] if choices and isinstance(choices[0], dict) else {}
    message = choice.get("message") or {}
    content: list[dict[str, Any]] = []
    text = message.get("content")
    if isinstance(text, list):
        text = text_from_content(text)
    if isinstance(text, str) and text:
        content.append({"type": "text", "text": text})
    for call in message.get("tool_calls") or []:
        if not isinstance(call, dict):
            continue
        function = call.get("function") or {}
        content.append(
            {
                "type": "tool_use",
                "id": call.get("id") or f"toolu_{uuid.uuid4().hex[:24]}",
                "name": function.get("name") or "tool",
                "input": _json_object(function.get("arguments")),
            }
        )
    if not content:
        content = [{"type": "text", "text": ""}]
    usage = data.get("usage") or {}
    return {
        "id": f"msg_{uuid.uuid4().hex[:24]}",
        "type": "message",
        "role": "assistant",
        "model": requested_model or data.get("model") or "",
        "content": content,
        "stop_reason": OPENAI_FINISH_TO_ANTHROPIC.get(choice.get("finish_reason") or "stop", "end_turn"),
        "stop_sequence": None,
        "usage": {
            "input_tokens": int(usage.get("prompt_tokens") or 0),
            "output_tokens": int(usage.get("completion_tokens") or 0),
        },
    }


def extract_usage(data: dict[str, Any], protocol: str) -> tuple[int, int]:
    if not isinstance(data, dict):
        return 0, 0
    usage = data.get("usage") or {}
    if not isinstance(usage, dict):
        return 0, 0
    if protocol == "anthropic":
        return int(usage.get("input_tokens") or 0), int(usage.get("output_tokens") or 0)
    return int(usage.get("prompt_tokens") or 0), int(usage.get("completion_tokens") or 0)


def _error_details(payload: Any, status_code: int) -> tuple[str, str]:
    if isinstance(payload, dict):
        error = payload.get("error")
        if isinstance(error, dict):
            message = str(error.get("message") or "").strip()
            code = str(error.get("type") or error.get("code") or "").strip()
            if message:
                return message, code
        if isinstance(error, str) and error.strip():
            return error.strip(), ""
        message = payload.get("message") or payload.get("detail")
        if isinstance(message, str) and message.strip():
            return message.strip(), str(payload.get("type") or "")
    text = str(payload).strip()
    return (text[:500] if text else f"ошибка апстрима (HTTP {status_code})"), ""


def _anthropic_error_type(status_code: int, code: str) -> str:
    code = code.lower()
    if "auth" in code or "api_key" in code or status_code in (401, 403):
        return "authentication_error"
    if "permission" in code:
        return "permission_error"
    if "rate" in code and "limit" in code:
        return "rate_limit_error"
    if "overload" in code or status_code == 529:
        return "overloaded_error"
    if "not_found" in code or status_code == 404:
        return "not_found_error"
    if 400 <= status_code < 500:
        return "invalid_request_error"
    return "api_error"


def translate_error(
    *, upstream_protocol: str, inbound_protocol: str, status_code: int, payload: Any
) -> dict[str, Any]:
    if upstream_protocol == inbound_protocol and isinstance(payload, dict) and "error" in payload:
        return payload
    message, code = _error_details(payload, status_code)
    if inbound_protocol == "openai":
        return {
            "error": {
                "message": message,
                "type": "invalid_request_error" if 400 <= status_code < 500 else "api_error",
                "param": None,
                "code": code or f"http_{status_code}",
            }
        }
    return {"type": "error", "error": {"type": _anthropic_error_type(status_code, code), "message": message}}
