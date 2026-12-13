"""MCP tools for price triggers: list, create, update and delete.

The tools edit the same store as the nestfeather Alert Settings page
(``backend.price_triggers``), so a trigger made here shows up there and vice
versa. ``user`` is the alert identity the UI uses (the signed-in email, or the
deployment's demo identity when auth is off), *not* a portfolio owner slug.

``user`` is supplied by the caller: this server has no per-caller identity, so
anyone who can reach it can act on any user's triggers, the same trusted-caller
footing as ``get_portfolio(owner)``. Like every tool they are on by default and
can be switched off one by one in the admin config (see ``tool_switches``);
``delete`` also needs ``confirm=true``.
"""

from __future__ import annotations

import functools
from typing import Any, Callable, Dict, List, Optional, TypeVar

from mcp.server.mcpserver.exceptions import ToolError

from backend import price_triggers

_F = TypeVar("_F", bound=Callable[..., Any])


def _tool_errors(func: _F) -> _F:
    """Re-raise a rejected request as a ``ToolError`` so its message reaches the client.

    Under mcp 2.x only a ``ToolError``'s message is shown to the client; any other
    exception is reduced to a generic "Error executing tool". The trigger errors
    ("condition must be one of ...", "not found", the per-user limit) are written
    to be shown.
    """

    @functools.wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return func(*args, **kwargs)
        except price_triggers.TriggerError as exc:
            raise ToolError(f"{func.__name__} failed: {exc}") from exc

    return wrapper  # type: ignore[return-value]


@_tool_errors
def list_price_triggers(user: str, ticker: Optional[str] = None) -> List[Dict[str, Any]]:
    """List a user's price alerts, oldest first, optionally for one ticker; the source of ``trigger_id``.

    Call it before update_price_trigger or delete_price_trigger. ``user`` is
    the alert identity used on the Alert Settings page (the signed-in email),
    not a portfolio owner slug; ask the user if unknown. Returns a list of
    ``{id, ticker, condition, price, mode, enabled, armed, note, created_at,
    last_triggered_at, last_triggered_price, trigger_count}``; ``price`` is GBP.
    """

    return price_triggers.list_triggers(user, ticker=ticker)


@_tool_errors
def create_price_trigger(
    user: str,
    ticker: str,
    condition: str,
    price: float,
    mode: str = "once",
    note: Optional[str] = None,
) -> Dict[str, Any]:
    """Create a new price alert that fires when ``ticker`` crosses ``price``; saved for ``user``.

    To change an existing alert use update_price_trigger rather than adding a
    second one. ``user`` as in list_price_triggers. ``condition`` is
    ``above`` (rises to or above ``price``) or ``below`` (falls to or below).
    ``price`` is in GBP. ``mode`` is ``once`` (fires once, then disables
    itself) or ``continuous`` (fires on each fresh crossing, re-arming once
    the price moves back). ``note`` is optional, cut to 200 characters.
    Checked whenever prices refresh, held or not. At most 100 per user.
    Returns the created trigger (fields as in list_price_triggers).
    """

    return price_triggers.create_trigger(user, ticker=ticker, condition=condition, price=price, mode=mode, note=note)


@_tool_errors
def update_price_trigger(
    user: str,
    trigger_id: str,
    ticker: Optional[str] = None,
    condition: Optional[str] = None,
    price: Optional[float] = None,
    mode: Optional[str] = None,
    enabled: Optional[bool] = None,
    note: Optional[str] = None,
) -> Dict[str, Any]:
    """Change an existing price alert in place; only the fields you pass are saved.

    Get ``trigger_id`` from list_price_triggers for the same ``user``. To
    pause an alert pass ``enabled=false`` rather than deleting it. A ``once``
    alert that has fired is disabled; pass ``enabled=true`` to make it fire again.
    Changing ``ticker``/``condition``/``price``/``mode`` or passing
    ``enabled`` re-arms it. Pass ``note=""`` to clear the note. Returns the
    updated trigger.
    """

    changes = {
        key: value
        for key, value in {
            "ticker": ticker,
            "condition": condition,
            "price": price,
            "mode": mode,
            "enabled": enabled,
            "note": note,
        }.items()
        if value is not None
    }
    return price_triggers.update_trigger(user, trigger_id, **changes)


@_tool_errors
def delete_price_trigger(user: str, trigger_id: str, confirm: bool = False) -> Dict[str, Any]:
    """Permanently delete a price alert; requires ``confirm=true``, otherwise nothing is deleted.

    To pause an alert without losing it use update_price_trigger with
    ``enabled=false`` instead. Get ``trigger_id`` from list_price_triggers.
    Returns ``{status: "deleted", trigger}``.
    """

    if confirm is not True:
        raise price_triggers.TriggerError("requires confirm=true; never silently delete.")
    return {"status": "deleted", "trigger": price_triggers.delete_trigger(user, trigger_id)}


def register_price_trigger_tools(server: Any) -> None:
    """Register the four price trigger tools on ``server``."""

    for tool in (list_price_triggers, create_price_trigger, update_price_trigger, delete_price_trigger):
        server.tool()(tool)
