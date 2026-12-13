"""Which AI choices this server can use, for GET/PUT /config/ai.

"Available" means configured here: a DeepSeek, OpenAI or Anthropic key is set, or the Ollama
server answers. Only provider and model
names are reported, never keys or server URLs, which can carry credentials.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

import httpx

from backend.chat.providers import ai_for_provider, api_key_for, environment_provider, resolve_ai
from backend.config import CHAT_PROVIDERS, Config
from backend.logging_setup import sanitise_log_value

logger = logging.getLogger(__name__)

OLLAMA_PROBE_TIMEOUT_SECONDS = 2.0

# Every feature that calls the AI; they all follow the one choice. The names
# shown for them are frontend translations (support.ai.features.<id>).
AI_FEATURES = (
    "chat",
    "plan_brief",
    "statement_reconciliation",
    "data_steward",
    "trend_watch",
    "allowance_guardian",
    "retirement",
    "decision_journal",
    "fund_upkeep",
)


def _status(provider: str, models: List[str], reason: Optional[str] = None) -> Dict[str, Any]:
    return {"id": provider, "available": bool(models), "models": models, "reason": None if models else reason}


async def _ollama_status(cfg: Config) -> Dict[str, Any]:
    """The chat models installed on the Ollama server, if it answers."""
    base_url = (ai_for_provider(cfg, "ollama").base_url or "").rstrip("/")
    try:
        async with httpx.AsyncClient(timeout=OLLAMA_PROBE_TIMEOUT_SECONDS) as client:
            response = await client.get(f"{base_url}/models")
            response.raise_for_status()
            entries = response.json().get("data") or []
        names = sorted(str(entry["id"]) for entry in entries)
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, KeyError, TypeError, AttributeError) as exc:
        # The type only: the message can include the server URL.
        logger.info("Ollama is not available (%s)", sanitise_log_value(type(exc).__name__))
        return _status("ollama", [], "unreachable")
    return _status("ollama", [name for name in names if "embed" not in name.lower()], "no_models")


def _keyed_status(cfg: Config, provider: str) -> Dict[str, Any]:
    """A hosted provider is available when its key is set; its one model is the configured default."""
    models = [ai_for_provider(cfg, provider).model] if api_key_for(provider) else []
    return _status(provider, models, "no_api_key")


def is_available(state: Dict[str, Any], provider: Optional[str], model: Optional[str]) -> bool:
    for status in state["providers"]:
        if status["id"] != provider:
            continue
        # Ollama lists an untagged model as "<name>:latest".
        return model in status["models"] or f"{model}:latest" in status["models"]
    return False


async def describe_ai(cfg: Config) -> Dict[str, Any]:
    statuses = {
        "ollama": await _ollama_status(cfg),
        "deepseek": _keyed_status(cfg, "deepseek"),
        "openai": _keyed_status(cfg, "openai"),
        "anthropic": _keyed_status(cfg, "anthropic"),
    }
    default = ai_for_provider(cfg, environment_provider(cfg))
    state: Dict[str, Any] = {
        "providers": [statuses[name] for name in CHAT_PROVIDERS],
        "default": {"provider": default.provider, "model": default.model},
        "features": list(AI_FEATURES),
    }
    return with_current(state, cfg)


def with_current(state: Dict[str, Any], cfg: Config) -> Dict[str, Any]:
    """``state`` with the AI ``cfg`` selects now, without probing the providers again."""

    current = resolve_ai(cfg)
    choice = {
        "provider": current.provider,
        "model": current.model,
        "saved": cfg.ai_provider is not None,
        "available": is_available(state, current.provider, current.model),
    }
    return {**state, "current": choice}
