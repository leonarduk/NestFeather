"""One model call at a time for the data steward, on the chat assistant's provider layer.

The chat loop (``backend.chat.providers.run_configured_chat_turn``) runs a whole
turn and returns only the final text. The steward needs more control: a per-issue
tool budget, every tool call and result recorded as evidence, and token totals. So
it drives the loop itself (``backend.data_steward.runner``) and only asks these
adapters for one completion. They reuse the chat layer's provider choice and defaults.

Messages use one neutral shape, converted per provider:

* ``{"role": "system" | "user", "content": str}``
* ``{"role": "assistant", "content": str, "tool_calls": [ToolCall, ...]}``
* ``{"role": "tool", "tool_call_id": str, "content": str, "is_error": bool}``
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Protocol, Tuple

import httpx

from backend.chat import anthropic_messages
from backend.chat.openai_compat_agent import REQUEST_TIMEOUT_SECONDS, _parse_tool_arguments
from backend.chat.providers import require_api_key, resolve_ai
from backend.config import Config
from backend.logging_setup import sanitise_log_value

logger = logging.getLogger(__name__)


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: Dict[str, Any]


@dataclass
class LLMReply:
    content: str
    tool_calls: List[ToolCall] = field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0


class StewardLLM(Protocol):
    async def complete(self, messages: List[Dict[str, Any]], tools: List[Dict[str, Any]]) -> LLMReply:
        """One completion. ``tools`` are ``{name, description, input_schema}`` dicts."""


class OpenAICompatLLM:
    """Ollama / DeepSeek / OpenAI, via ``POST {base_url}/chat/completions``."""

    def __init__(self, client: httpx.AsyncClient, *, base_url: str, model: str) -> None:
        self._client = client
        self._base_url = base_url
        self._url = f"{base_url.rstrip('/')}/chat/completions"
        self._model = model

    @staticmethod
    def _message(message: Dict[str, Any]) -> Dict[str, Any]:
        if message["role"] == "tool":
            return {"role": "tool", "tool_call_id": message["tool_call_id"], "content": message["content"]}
        if message["role"] == "assistant" and message.get("tool_calls"):
            return {
                "role": "assistant",
                "content": message.get("content") or "",
                "tool_calls": [
                    {
                        "id": call.id,
                        "type": "function",
                        "function": {"name": call.name, "arguments": json.dumps(call.arguments)},
                    }
                    for call in message["tool_calls"]
                ],
            }
        return {"role": message["role"], "content": message.get("content") or ""}

    async def complete(self, messages: List[Dict[str, Any]], tools: List[Dict[str, Any]]) -> LLMReply:
        body: Dict[str, Any] = {"model": self._model, "messages": [self._message(m) for m in messages]}
        if tools:
            body["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": tool["name"],
                        "description": tool.get("description") or tool["name"],
                        "parameters": tool.get("input_schema") or {"type": "object", "properties": {}},
                    },
                }
                for tool in tools
            ]
        response = await self._client.post(self._url, json=body)
        response.raise_for_status()
        payload = response.json()
        output = payload["choices"][0]["message"]
        usage = payload.get("usage") or {}
        return LLMReply(
            content=output.get("content") or "",
            tool_calls=[
                ToolCall(
                    id=call.get("id") or f"call_{index}",
                    name=call["function"]["name"],
                    arguments=_parse_tool_arguments(call["function"].get("arguments")),
                )
                for index, call in enumerate(output.get("tool_calls") or [])
            ],
            input_tokens=int(usage.get("prompt_tokens") or 0),
            output_tokens=int(usage.get("completion_tokens") or 0),
        )


class AnthropicLLM(OpenAICompatLLM):
    """Claude, via the Anthropic Messages API (``POST {base_url}/messages``)."""

    async def complete(self, messages: List[Dict[str, Any]], tools: List[Dict[str, Any]]) -> LLMReply:
        specs = [
            {
                "type": "function",
                "function": {
                    "name": tool["name"],
                    "description": tool.get("description") or tool["name"],
                    "parameters": tool.get("input_schema") or {"type": "object", "properties": {}},
                },
            }
            for tool in tools
        ]
        converted = []
        for message in messages:
            item = self._message(message)
            if message["role"] == "tool" and message.get("is_error"):
                item["is_error"] = True
            converted.append(item)
        output, input_tokens, output_tokens = await anthropic_messages.complete(
            self._client, base_url=self._base_url, model=self._model, messages=converted, tools=specs
        )
        return LLMReply(
            content=output.get("content") or "",
            tool_calls=[
                ToolCall(
                    id=call["id"],
                    name=call["function"]["name"],
                    arguments=_parse_tool_arguments(call["function"].get("arguments")),
                )
                for call in output.get("tool_calls") or []
            ],
            input_tokens=input_tokens,
            output_tokens=output_tokens,
        )


@dataclass
class ProviderChoice:
    provider: str
    model: str
    base_url: Optional[str] = None
    api_key: Optional[str] = None


def resolve_provider(cfg: Config) -> ProviderChoice:
    """The chat assistant's provider and model (see ``backend.chat.providers.resolve_ai``)."""

    choice = resolve_ai(cfg)
    api_key = require_api_key(choice.provider)
    return ProviderChoice(provider=choice.provider, model=choice.model, base_url=choice.base_url, api_key=api_key)


def new_http_client(choice: ProviderChoice) -> httpx.AsyncClient:
    if choice.provider == "anthropic":
        headers = anthropic_messages.headers(choice.api_key)
    else:
        headers = {"Authorization": f"Bearer {choice.api_key}"} if choice.api_key else {}
    return httpx.AsyncClient(headers=headers, timeout=REQUEST_TIMEOUT_SECONDS)


# USD per million (input, output) tokens. Ollama runs locally at no cost; a model
# missing here records cost_usd as null rather than a guess. DATA_STEWARD_COST_PER_MTOK
# ("<input>,<output>") overrides it for any provider.
_PRICES_PER_MTOK: Dict[str, Tuple[float, float]] = {
    "deepseek-chat": (0.27, 1.10),
    "deepseek-reasoner": (0.55, 2.19),
}


def _override_rates() -> Optional[Tuple[float, float]]:
    """``DATA_STEWARD_COST_PER_MTOK`` as (input, output) rates; None when unset or malformed.

    A malformed value is logged and ignored rather than raised: it runs after the
    investigations, so raising would throw away a finished run's items and totals.
    """

    override = os.getenv("DATA_STEWARD_COST_PER_MTOK", "").strip()
    if not override:
        return None
    rate_in, _, rate_out = override.partition(",")
    try:
        return float(rate_in), float(rate_out or rate_in)
    except ValueError:
        logger.warning(
            "Ignoring malformed DATA_STEWARD_COST_PER_MTOK %s (expected '<input>,<output>' USD per million tokens)",
            sanitise_log_value(override),
        )
        return None


def estimate_cost_usd(provider: str, model: str, input_tokens: int, output_tokens: int) -> Optional[float]:
    rates = _override_rates()
    if rates is None and provider == "ollama":
        return 0.0
    if rates is None:
        rates = _PRICES_PER_MTOK.get(model)
    if rates is None:
        return None
    return round((input_tokens * rates[0] + output_tokens * rates[1]) / 1_000_000, 6)
