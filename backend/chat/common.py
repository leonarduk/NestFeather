"""Helpers shared by the tool-calling chat loops (``openai_compat_agent`` and the agents built on it)."""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from mcp.types import CallToolResult

from backend.chat.turn_limits import TurnLimits

# Caps how many tool-call round trips one chat turn can make before giving up,
# so a model stuck re-calling tools can't run away.
MAX_TOOL_ITERATIONS = 5

# Bounds on the tool output put into the reply when a turn hits the cap (#7623),
# so one oversized result can't flood the chat window.
CAP_REPLY_MAX_RESULTS = 5
CAP_REPLY_MAX_CHARS_PER_RESULT = 1000


def tool_result_to_content(result: CallToolResult) -> List[Dict[str, Any]]:
    """Convert an MCP ``CallToolResult`` into ``[{"text": ...}]`` content blocks.

    nestfeather-advanced's MCP tools only ever return text content today, but a
    non-text block (e.g. ``ImageContent``/``EmbeddedResource``) is rendered
    as its JSON representation rather than silently dropped -- the model
    still sees *something* instead of a misleading "(no output)" for a tool
    call that actually succeeded.
    """

    parts = []
    for block in result.content:
        if hasattr(block, "text"):
            parts.append(block.text)
        elif hasattr(block, "model_dump_json"):
            parts.append(block.model_dump_json())
        else:
            parts.append(str(block))
    return [{"text": "\n".join(parts) or "(no output)"}]


def iteration_cap_reply(
    max_iterations: int, results: List[Tuple[str, str]], limits: Optional[TurnLimits] = None
) -> str:
    """Reply for a turn that used up its tool-call cap without a final answer.

    ``results`` is ``[(tool name, result text), ...]`` from the last round of
    tool calls. They are shown, bounded, instead of raising, so the work
    already done reaches the user rather than a bare 500 (#7623). Still
    raises ``RuntimeError`` when ``limits.raise_at_cap`` is set. Shared by
    the provider loops.
    """

    if limits is not None and limits.raise_at_cap:
        raise RuntimeError(f"Tool-calling loop did not converge after {max_iterations} iterations")
    lines = [
        f"I reached the tool-call limit for this turn ({max_iterations} steps) before finishing my answer. "
        "Here are the latest tool results; try asking again or narrowing the question."
    ]
    for name, text in results[:CAP_REPLY_MAX_RESULTS]:
        if len(text) > CAP_REPLY_MAX_CHARS_PER_RESULT:
            text = text[:CAP_REPLY_MAX_CHARS_PER_RESULT] + " ... (truncated)"
        lines.append(f"{name}:\n{text}")
    if len(results) > CAP_REPLY_MAX_RESULTS:
        lines.append(f"(and {len(results) - CAP_REPLY_MAX_RESULTS} more tool results not shown)")
    return "\n\n".join(lines)


def validate_message_alternation(messages: List[Dict[str, Any]]) -> None:
    """Raise ``ValueError`` unless the messages start with ``user`` and alternate roles.

    Chat APIs require the conversation to open with a user turn and to
    alternate user/assistant strictly. This check surfaces a violation as a
    clean, catchable error where the conversation is assembled instead of an
    HTTP 400 from the provider (#7617).
    """

    if messages and messages[0]["role"] != "user":
        raise ValueError(f"Chat history must start with a 'user' message; got '{messages[0]['role']}'")
    for previous, current in zip(messages, messages[1:]):
        if previous["role"] == current["role"]:
            raise ValueError(
                "Chat history must alternate user/assistant roles; got consecutive " f"'{current['role']}' messages"
            )
