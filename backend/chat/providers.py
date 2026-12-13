"""Pick the LLM behind POST /chat from config and run one turn through it."""

from __future__ import annotations

import os
from dataclasses import dataclass, replace
from typing import Any, Dict, List, Optional, Tuple

from backend.chat import openai_compat_agent
from backend.chat.anthropic_messages import ANTHROPIC_BASE_URL
from backend.chat.local_tools import LocalTools
from backend.chat.tool_switches import ToolPolicy
from backend.chat.turn_limits import TurnLimits
from backend.config import Config

# (base_url, model) used when nothing else sets them.
OPENAI_COMPAT_DEFAULTS: Dict[str, Tuple[str, str]] = {
    "ollama": ("http://localhost:11434/v1", "qwen3.5:9b"),
    "deepseek": ("https://api.deepseek.com/v1", "deepseek-chat"),
    "openai": ("https://api.openai.com/v1", "gpt-5"),
}

# Providers that speak the Anthropic Messages API instead (see anthropic_messages.py).
ANTHROPIC_DEFAULTS: Dict[str, Tuple[str, str]] = {
    "anthropic": (ANTHROPIC_BASE_URL, "claude-sonnet-5-5"),
}

# The environment variable holding each hosted provider's key (bring your own key).
API_KEY_ENV: Dict[str, str] = {
    "deepseek": "DEEPSEEK_API_KEY",
    "openai": "OPENAI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
}


class AiUnavailable(RuntimeError):
    """No AI can be used: a hosted provider has no API key set (bring your own key).

    A ``RuntimeError`` so callers that already degrade on one keep working; those
    that can tell the user what to do catch this one instead.
    """


def api_key_for(provider: str) -> Optional[str]:
    """The API key for ``provider``; ``None`` for providers that need none or when unset."""

    name = API_KEY_ENV.get(provider)
    return (os.getenv(name) or None) if name else None


def require_api_key(provider: str) -> Optional[str]:
    """:func:`api_key_for`, raising :class:`AiUnavailable` when a hosted provider has no key set."""

    key = api_key_for(provider)
    if provider in API_KEY_ENV and not key:
        raise AiUnavailable(f"CHAT_PROVIDER={provider} requires {API_KEY_ENV[provider]}")
    return key


@dataclass(frozen=True)
class AiChoice:
    """The provider, model and (OpenAI-compatible providers only) base URL to call."""

    provider: str
    model: str
    base_url: Optional[str] = None


def environment_provider(cfg: Config) -> str:
    """The provider when none is picked in the app: CHAT_PROVIDER, else ``ollama``."""

    if cfg.chat_provider:
        return cfg.chat_provider
    return "ollama"


def ai_for_provider(cfg: Config, provider: str) -> AiChoice:
    """``provider`` with its environment model and URL.

    CHAT_MODEL and CHAT_BASE_URL belong to the environment's provider, so they
    are not applied to any other one.
    """

    own = provider == environment_provider(cfg)
    default_base_url, default_model = {**OPENAI_COMPAT_DEFAULTS, **ANTHROPIC_DEFAULTS}[provider]
    return AiChoice(
        provider,
        model=(cfg.chat_model if own else None) or default_model,
        base_url=(cfg.chat_base_url if own else None) or default_base_url,
    )


def resolve_ai(cfg: Config) -> AiChoice:
    """The AI every feature uses: the one picked in the app, else the environment's."""

    # getattr: callers may pass a partial stand-in for Config.
    picked = getattr(cfg, "ai_provider", None)
    if not picked:
        return ai_for_provider(cfg, environment_provider(cfg))
    choice = ai_for_provider(cfg, picked)
    model = getattr(cfg, "ai_model", None)
    return replace(choice, model=model) if model else choice


def resolve_chat_provider(cfg: Config) -> str:
    """Just the provider of :func:`resolve_ai`."""

    return getattr(cfg, "ai_provider", None) or environment_provider(cfg)


async def run_configured_chat_turn(
    message: str,
    history: List[Dict[str, str]],
    *,
    cfg: Config,
    mcp_server_url: str,
    local_tools: Optional[LocalTools] = None,
    system_prompt: Optional[str] = None,
    tool_policy: Optional[ToolPolicy] = None,
    limits: Optional[TurnLimits] = None,
) -> str:
    choice = resolve_ai(cfg)
    provider = choice.provider
    # Only passed when set, so the interactive chat's call is unchanged.
    extra: Dict[str, Any] = {"limits": limits} if limits is not None else {}
    if tool_policy is not None:
        extra["tool_policy"] = tool_policy
    api_key = require_api_key(provider)
    if provider in ("anthropic", "openai"):
        extra["api_style"] = provider
    return await openai_compat_agent.run_chat_turn(
        message,
        history,
        mcp_server_url=mcp_server_url,
        base_url=choice.base_url or "",
        model=choice.model,
        api_key=api_key,
        local_tools=local_tools,
        system_prompt=system_prompt,
        **extra,
    )
