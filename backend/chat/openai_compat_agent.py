"""OpenAI-compatible chat-completions tool-calling loop against the nestfeather-advanced MCP server.

Covers any provider exposing ``POST {base_url}/chat/completions`` with
OpenAI-style ``tools``/``tool_calls`` -- in practice a local Ollama
(``http://localhost:11434/v1``), the DeepSeek API or OpenAI. Called over plain
``httpx`` rather than the ``openai`` SDK so there is no extra dependency.
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any, Dict, List, Optional, Tuple

import httpx
from mcp.types import Tool

from backend.chat import anthropic_messages
from backend.chat.common import (
    MAX_TOOL_ITERATIONS,
    iteration_cap_reply,
    tool_result_to_content,
    validate_message_alternation,
)
from backend.chat.local_tools import LocalTools, merge_tool_lists
from backend.chat.mcp_tools_client import log_tool_call, mcp_session
from backend.chat.plan_guard import PlanGuard
from backend.chat.tool_switches import ToolPolicy, call_refusal
from backend.chat.turn_limits import TurnLimits, not_allowed_message
from backend.logging_setup import sanitise_log_value

logger = logging.getLogger(__name__)

# Local models on consumer hardware can take tens of seconds per completion,
# especially on the first call while Ollama loads the model into memory.
REQUEST_TIMEOUT_SECONDS = 180.0


def _tool_to_openai_spec(tool: Tool) -> Dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": tool.name,
            "description": tool.description or tool.name,
            "parameters": tool.input_schema,
        },
    }


def _parse_tool_arguments(raw: Any) -> Dict[str, Any]:
    """Return a tool call's arguments as a dict.

    The OpenAI schema sends ``arguments`` as a JSON string, but some
    compatible servers send an already-decoded object; an empty or ``null``
    value means "no arguments".
    """

    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    return json.loads(raw)


async def _complete(
    client: httpx.AsyncClient,
    *,
    base_url: str,
    model: str,
    messages: List[Dict[str, Any]],
    tools: List[Dict[str, Any]],
    limits: Optional[TurnLimits] = None,
    api_style: str = "compat",
) -> Dict[str, Any]:
    if api_style == "anthropic":
        message, input_tokens, output_tokens = await anthropic_messages.complete(
            client,
            base_url=base_url,
            model=model,
            messages=messages,
            tools=tools,
            max_tokens=limits.max_tokens if limits is not None else None,
        )
        if limits is not None:
            limits.add_usage(input_tokens, output_tokens)
        return message
    payload: Dict[str, Any] = {"model": model, "messages": messages, "tools": tools}
    if limits is not None and limits.max_tokens:
        # OpenAI's current models reject the older max_tokens name.
        payload["max_completion_tokens" if api_style == "openai" else "max_tokens"] = limits.max_tokens
    response = await client.post(f"{base_url.rstrip('/')}/chat/completions", json=payload)
    response.raise_for_status()
    body = response.json()
    if limits is not None:
        usage = body.get("usage") or {}
        limits.add_usage(usage.get("prompt_tokens"), usage.get("completion_tokens"))
    return body["choices"][0]["message"]


async def run_chat_turn(
    message: str,
    history: List[Dict[str, str]],
    *,
    mcp_server_url: str,
    base_url: str,
    model: str,
    api_key: Optional[str] = None,
    local_tools: Optional[LocalTools] = None,
    system_prompt: Optional[str] = None,
    tool_policy: Optional[ToolPolicy] = None,
    limits: Optional[TurnLimits] = None,
    api_style: str = "compat",
) -> str:
    """Run one user turn through an OpenAI-compatible tool-calling loop and return the reply.

    ``history`` is ``[{"role": "user"|"assistant", "content": "..."}, ...]``, resent
    in full each turn. ``tool_policy`` narrows the tools offered, caps the calls
    and records them (see ``backend.chat.tool_switches.ToolPolicy``).
    ``limits`` optionally restricts the tools and records each call (see
    :mod:`backend.chat.turn_limits`). ``api_style="openai"`` sends
    ``max_completion_tokens``; ``"anthropic"`` talks to
    the Anthropic Messages API instead (see :mod:`backend.chat.anthropic_messages`).
    """

    messages: List[Dict[str, Any]] = [{"role": item["role"], "content": item["content"]} for item in history]
    messages.append({"role": "user", "content": message})
    validate_message_alternation(messages)
    if system_prompt:
        messages.insert(0, {"role": "system", "content": system_prompt})

    if api_style == "anthropic":
        headers = anthropic_messages.headers(api_key)
    else:
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}

    async with (
        mcp_session(mcp_server_url) as session,
        httpx.AsyncClient(headers=headers, timeout=REQUEST_TIMEOUT_SECONDS) as client,
    ):
        tools_result = await session.list_tools()
        offered = merge_tool_lists(tools_result.tools, local_tools, tool_policy)
        if limits is not None:
            offered = [tool for tool in offered if limits.allows(tool.name)]
        tools = [_tool_to_openai_spec(tool) for tool in offered]
        max_iterations = (limits.max_iterations if limits else None) or MAX_TOOL_ITERATIONS
        plan_guard = PlanGuard(message, (tool.name for tool in offered))
        # Set before the loop so the cap reply below can always read it.
        last_results: List[Tuple[str, str]] = []

        for iteration in range(max_iterations):
            output_message = await _complete(
                client,
                base_url=base_url,
                model=model,
                messages=messages,
                tools=tools,
                limits=limits,
                api_style=api_style,
            )
            tool_calls = output_message.get("tool_calls") or []
            messages.append(
                {"role": "assistant", "content": output_message.get("content") or "", "tool_calls": tool_calls}
                if tool_calls
                else {"role": "assistant", "content": output_message.get("content") or ""}
            )
            if not tool_calls:
                reminder = plan_guard.reminder(max_iterations - iteration - 1)
                if reminder is None:
                    return output_message.get("content") or ""
                messages.append({"role": "user", "content": reminder})
                continue

            last_results = []
            for tool_call in tool_calls:
                name = tool_call["function"]["name"]
                plan_guard.saw_call(name)
                started = time.perf_counter()
                raw_arguments: Any = tool_call["function"].get("arguments")
                refusal = call_refusal(name, tool_policy)
                if refusal is None and limits is not None and not limits.allows(name):
                    refusal = not_allowed_message(name)
                if refusal is not None:
                    # Logged in the turn limits; not recorded in the policy, so it does not use up its cap.
                    content = f"Tool call failed: {refusal}"
                    if limits is not None:
                        limits.record_call(name, raw_arguments, content, True)
                    log_tool_call(name, "refused", started)
                    last_results.append((name, content))
                    messages.append({"role": "tool", "tool_call_id": tool_call["id"], "content": content})
                    continue
                arguments: Any = raw_arguments
                parsed: Dict[str, Any] = {}
                failed = True
                try:
                    arguments = parsed = _parse_tool_arguments(raw_arguments)
                    if local_tools is not None and local_tools.handles(name):
                        content, is_error = local_tools.call(name, arguments)
                        # OpenAI tool messages have no status field, so flag a
                        # rejected call the same way as a failed MCP call below.
                        if is_error:
                            content = f"Tool call failed: {content}"
                        failed = is_error
                    else:
                        result = await session.call_tool(name, arguments)
                        content = tool_result_to_content(result)[0]["text"]
                        failed = bool(getattr(result, "is_error", False))
                        # Flagged like the local-tool case: unflagged, an MCP error
                        # (e.g. get_investment_plan failing) reads like an ordinary
                        # answer, and the model reported "no plan recorded" (#10613).
                        if failed:
                            content = f"Tool call failed: {content}"
                except Exception as exc:  # noqa: BLE001 - surfaced to the model, not swallowed
                    logger.warning(
                        "MCP tool call %s failed: %s",
                        sanitise_log_value(name),
                        sanitise_log_value(exc),
                    )
                    content = f"Tool call failed: {exc}"
                log_tool_call(name, "error" if failed else "ok", started)
                if tool_policy is not None:
                    tool_policy.record(name, parsed, content, failed)
                if limits is not None:
                    limits.record_call(name, arguments, content, failed)
                last_results.append((name, content))
                messages.append({"role": "tool", "tool_call_id": tool_call["id"], "content": content})

    # Only reachable after a tool round: a text-only reply on the last iteration returns above.
    return iteration_cap_reply(max_iterations, last_results, limits)
