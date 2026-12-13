"""Anthropic Messages API, spoken in OpenAI chat-completions shapes.

Every AI feature in the app builds OpenAI-shaped ``messages`` and ``tools`` and
reads back an OpenAI-shaped assistant message. This module converts those to and
from ``POST {base_url}/messages`` so Claude plugs into the same loops as Ollama,
DeepSeek and OpenAI. Plain ``httpx``, so no new dependency.
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional, Tuple

import httpx

ANTHROPIC_BASE_URL = "https://api.anthropic.com/v1"
ANTHROPIC_VERSION = "2023-06-01"
# The Messages API requires max_tokens; used when the caller sets no limit.
DEFAULT_MAX_TOKENS = 8192


def headers(api_key: Optional[str]) -> Dict[str, str]:
    result = {"anthropic-version": ANTHROPIC_VERSION}
    if api_key:
        result["x-api-key"] = api_key
    return result


def _arguments(raw: Any) -> Dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    return json.loads(raw) if raw else {}


def _assistant_blocks(message: Dict[str, Any]) -> List[Dict[str, Any]]:
    blocks: List[Dict[str, Any]] = []
    if message.get("content"):
        blocks.append({"type": "text", "text": message["content"]})
    for call in message.get("tool_calls") or []:
        function = call["function"]
        blocks.append(
            {
                "type": "tool_use",
                "id": call["id"],
                "name": function["name"],
                "input": _arguments(function.get("arguments")),
            }
        )
    # An empty text block is rejected by the API.
    return blocks or [{"type": "text", "text": "(no text)"}]


def _user_block(message: Dict[str, Any]) -> Dict[str, Any]:
    if message["role"] == "tool":
        block = {"type": "tool_result", "tool_use_id": message["tool_call_id"], "content": message["content"]}
        if message.get("is_error"):
            block["is_error"] = True
        return block
    return {"type": "text", "text": message["content"] or "(no text)"}


def to_request(
    model: str,
    messages: List[Dict[str, Any]],
    tools: List[Dict[str, Any]],
    max_tokens: Optional[int] = None,
) -> Dict[str, Any]:
    """An OpenAI-shaped conversation as a Messages API request body.

    Tool results and any user text straight after them share one user message,
    because the API needs strict user/assistant alternation.
    """

    system: List[str] = []
    converted: List[Dict[str, Any]] = []
    for message in messages:
        role = message["role"]
        if role == "system":
            system.append(message["content"])
        elif role == "assistant":
            converted.append({"role": "assistant", "content": _assistant_blocks(message)})
        else:
            block = _user_block(message)
            if converted and converted[-1]["role"] == "user":
                converted[-1]["content"].append(block)
            else:
                converted.append({"role": "user", "content": [block]})
    body: Dict[str, Any] = {"model": model, "messages": converted, "max_tokens": max_tokens or DEFAULT_MAX_TOKENS}
    if system:
        body["system"] = "\n\n".join(system)
    if tools:
        body["tools"] = [
            {
                "name": tool["function"]["name"],
                "description": tool["function"].get("description") or tool["function"]["name"],
                "input_schema": tool["function"].get("parameters") or {"type": "object", "properties": {}},
            }
            for tool in tools
        ]
    return body


def from_response(body: Dict[str, Any]) -> Tuple[Dict[str, Any], int, int]:
    """``(assistant message, input tokens, output tokens)`` from a Messages API reply."""

    blocks = body.get("content") or []
    calls = [
        {
            "id": block["id"],
            "type": "function",
            "function": {"name": block["name"], "arguments": json.dumps(block.get("input") or {})},
        }
        for block in blocks
        if block.get("type") == "tool_use"
    ]
    message: Dict[str, Any] = {
        "content": "\n".join(block["text"] for block in blocks if block.get("type") == "text"),
    }
    if calls:
        message["tool_calls"] = calls
    usage = body.get("usage") or {}
    return message, int(usage.get("input_tokens") or 0), int(usage.get("output_tokens") or 0)


async def complete(
    client: httpx.AsyncClient,
    *,
    base_url: str,
    model: str,
    messages: List[Dict[str, Any]],
    tools: List[Dict[str, Any]],
    max_tokens: Optional[int] = None,
) -> Tuple[Dict[str, Any], int, int]:
    """One completion; ``client`` must already carry :func:`headers`."""

    response = await client.post(
        f"{base_url.rstrip('/')}/messages", json=to_request(model, messages, tools, max_tokens)
    )
    response.raise_for_status()
    return from_response(response.json())


def complete_sync(
    *,
    base_url: str,
    api_key: Optional[str],
    model: str,
    messages: List[Dict[str, Any]],
    tools: List[Dict[str, Any]],
    timeout: float = 180.0,
) -> Dict[str, Any]:
    """Blocking variant returning just the assistant message (fund upkeep runs in a worker thread)."""

    response = httpx.post(
        f"{base_url.rstrip('/')}/messages",
        json=to_request(model, messages, tools),
        headers=headers(api_key),
        timeout=timeout,
    )
    response.raise_for_status()
    return from_response(response.json())[0]
