"""MCP tools for the watchlist: list, add a ticker and remove a ticker.

The tools edit the same store as the nestfeather Watchlist tab
(``backend.common.watchlists``), so a symbol added here shows up there and vice
versa. ``user`` is the signed-in email the UI keys the store by, *not* a
portfolio owner slug. The store holds several named lists; ``add_to_watchlist``
and ``remove_from_watchlist`` act on the list named by ``watchlist`` (a name or
id), or the active list the tab is showing when it is omitted.

``user`` is supplied by the caller: this server has no per-caller identity, so
anyone who can reach it can read or edit any user's watchlist, the same
trusted-caller footing as the price trigger tools. Like every tool they are on
by default and can be switched off one by one in the admin config, or together
as the ``watchlists`` toolset (see ``tool_switches``); ``remove`` also needs
``confirm=true``. ``add`` refuses a ticker with no instrument metadata.
"""

from __future__ import annotations

import functools
from typing import Any, Callable, Dict, List, Optional, TypeVar

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import ValidationError

from backend.common import watchlists
from backend.common.instruments import get_instrument_meta
from backend.config import config

_F = TypeVar("_F", bound=Callable[..., Any])

DEFAULT_LIST_ID = "default"
DEFAULT_LIST_NAME = "My watchlist"  # frontend DEFAULT_WATCHLIST_NAME
_SAVE_ATTEMPTS = 3


def _tool_errors(func: _F) -> _F:
    """Re-raise a store failure as a ``ToolError`` so its message reaches the client."""

    @functools.wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return func(*args, **kwargs)
        except watchlists.WatchlistsUnavailable as exc:
            raise ToolError(f"{func.__name__} failed: watchlist storage is unavailable ({exc}).") from exc
        except watchlists.WatchlistsConflict as exc:
            raise ToolError(f"{func.__name__} failed: the watchlist was changed elsewhere; try again.") from exc
        except (ValidationError, ValueError) as exc:
            raise ToolError(f"{func.__name__} failed: {exc}") from exc

    return wrapper  # type: ignore[return-value]


def _clean_user(user: str) -> str:
    cleaned = str(user or "").strip()
    if not cleaned:
        raise ValueError("user is required")
    return cleaned


def _clean_ticker(ticker: str) -> str:
    cleaned = str(ticker or "").strip().upper()
    if not cleaned:
        raise ValueError("ticker is required")
    return cleaned


def _require_enabled() -> None:
    # The UI stores nothing while the tab is off, so a write would never show up there.
    if not bool(getattr(config.tabs, "watchlist", True)):
        raise ValueError("the watchlist feature is switched off (tabs.watchlist), so nothing is stored.")


def _view(revision: int, state: Optional[watchlists.WatchlistsState]) -> Dict[str, Any]:
    if state is None:
        return {"revision": revision, "active_id": None, "lists": []}
    return {"revision": revision, "active_id": state.activeId, "lists": [w.model_dump() for w in state.lists]}


def _load(user: str) -> tuple[int, Optional[watchlists.WatchlistsState]]:
    loaded = watchlists.load_watchlists(user)
    state = loaded["state"]
    return loaded["revision"], watchlists.WatchlistsState.model_validate(state) if state else None


def _target(state: watchlists.WatchlistsState, watchlist: Optional[str]) -> watchlists.NamedWatchlist:
    wanted = (watchlist or "").strip()
    if not wanted:
        # WatchlistsState's validator guarantees activeId names a list
        # (backend/common/watchlists.py, "activeId must name one of the lists"); pinned by
        # test_store_rejects_a_stale_active_id. Fail as a tool error, not StopIteration, regardless.
        wanted_id = state.activeId
        found = next((w for w in state.lists if w.id == wanted_id), None)
        if found is None:
            raise ValueError(f"active watchlist {wanted_id!r} not found.")
        return found
    for entry in state.lists:
        if entry.id == wanted or entry.name.lower() == wanted.lower():
            return entry
    names = ", ".join(repr(w.name) for w in state.lists)
    raise ValueError(f"no watchlist {wanted!r}; this user's lists are {names}.")


def _edit(user: str, watchlist: Optional[str], change: Callable[[watchlists.NamedWatchlist], str]) -> Dict[str, Any]:
    """Apply ``change`` to the target list and save it, retrying when a save races another editor.

    ``change`` mutates the list's symbols in place and returns the status to report; a status
    of ``unchanged`` skips the save and reports the list as it was before ``change`` ran, so
    a mutation made before returning ``unchanged`` can never leak into the response.
    """

    for attempt in range(_SAVE_ATTEMPTS):
        revision, state = _load(user)
        if state is None:
            if watchlist and watchlist.strip().lower() not in (DEFAULT_LIST_ID, DEFAULT_LIST_NAME.lower()):
                raise ValueError(f"no watchlist {watchlist.strip()!r}; this user has not saved any yet.")
            state = watchlists.WatchlistsState(
                activeId=DEFAULT_LIST_ID,
                lists=[watchlists.NamedWatchlist(id=DEFAULT_LIST_ID, name=DEFAULT_LIST_NAME, symbols=[])],
            )
        target = _target(state, watchlist)
        before = target.model_dump()
        status = change(target)
        if status == "unchanged":
            return {"status": status, "watchlist": before, "revision": revision}
        state = watchlists.WatchlistsState.model_validate(state.model_dump())  # re-run the store's limits
        try:
            new_revision = watchlists.save_watchlists(user, state, revision)
        except watchlists.WatchlistsConflict:
            if attempt == _SAVE_ATTEMPTS - 1:
                raise
            continue
        saved = _target(state, target.id)
        return {"status": status, "watchlist": saved.model_dump(), "revision": new_revision}
    raise AssertionError("unreachable")  # pragma: no cover


@_tool_errors
def list_watchlist(user: str) -> Dict[str, Any]:
    """List a user's saved watchlists (read-only): every named list with its symbols and which is active.

    Call it before add_to_watchlist or remove_from_watchlist. ``user`` is the
    signed-in email the Watchlist tab is keyed by, not a portfolio owner slug;
    ask the user if unknown. Returns ``{revision, active_id, lists: [{id, name,
    symbols}]}``; ``lists`` is empty until the user has saved one.
    """

    return _view(*_load(_clean_user(user)))


@_tool_errors
def add_to_watchlist(user: str, ticker: str, watchlist: Optional[str] = None) -> Dict[str, Any]:
    """Add ``ticker`` to a user's watchlist, saved to the same store as the Watchlist tab.

    ``user`` as in list_watchlist. ``ticker`` is an instrument ticker such as
    ``VOD.L``; it must have instrument metadata (see get_instrument, or
    add_instrument to create it) and is stored upper-cased. ``watchlist`` is a
    list name or id from list_watchlist; omit it for the active list (one is
    created if the user has none). Adding a symbol already on the list changes
    nothing. At most 1000 symbols per list. Returns ``{status: "added" |
    "unchanged", watchlist, revision}``.
    """

    user = _clean_user(user)
    symbol = _clean_ticker(ticker)
    _require_enabled()
    if not get_instrument_meta(symbol):
        raise ValueError(
            f"unknown ticker {symbol!r}: no instrument metadata is stored for it "
            "(use add_instrument to create it first)."
        )

    def change(target: watchlists.NamedWatchlist) -> str:
        if symbol in (s.upper() for s in target.symbols):
            return "unchanged"
        target.symbols.append(symbol)
        return "added"

    return _edit(user, watchlist, change)


@_tool_errors
def remove_from_watchlist(
    user: str, ticker: str, confirm: bool = False, watchlist: Optional[str] = None
) -> Dict[str, Any]:
    """Remove ``ticker`` from a user's watchlist; requires ``confirm=true``, otherwise nothing changes.

    ``user`` and ``watchlist`` as in add_to_watchlist. ``ticker`` is matched
    ignoring case and need not have instrument metadata, so a delisted symbol
    can still be removed. An error if it is not on the list. Returns
    ``{status: "removed", watchlist, revision}``.
    """

    if confirm is not True:
        raise ValueError("requires confirm=true; never silently remove.")
    user = _clean_user(user)
    symbol = _clean_ticker(ticker)
    _require_enabled()

    def change(target: watchlists.NamedWatchlist) -> str:
        kept: List[str] = [s for s in target.symbols if s.upper() != symbol]
        if len(kept) == len(target.symbols):
            raise ValueError(f"{symbol!r} is not on watchlist {target.name!r}.")
        target.symbols[:] = kept
        return "removed"

    return _edit(user, watchlist, change)


def register_watchlist_tools(server: Any) -> None:
    """Register the three watchlist tools on ``server``."""

    for tool in (list_watchlist, add_to_watchlist, remove_from_watchlist):
        server.tool()(tool)
