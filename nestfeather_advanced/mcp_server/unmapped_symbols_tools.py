"""``list_unmapped_symbols``: symbols with no canonical ticker/instrument match (#220).

A statement symbol that does not map to a canonical ticker leaves a holding
priced wrongly or dropped. This lists every symbol seen in holdings or
transactions that the backend cannot resolve, so they need not be found by
reading the files by hand.

Resolution is the backend's own ``resolve_instrument_ticker`` (with
``create_missing=False``, so metadata only, never a live lookup), the same call
(and arguments) the portfolio build makes when it looks up a holding's instrument
metadata (``backend/common/prices.py`` ``_resolve_instrument_type`` and
``portfolio_utils._meta_from_file``) and the data-quality ``WRONG_EXCHANGE``/
``UNRESOLVED_TICKER`` checks make. A symbol
is mapped when that resolves to the symbol's own canonical ``SYMBOL.EXCHANGE``
form. Nothing here re-implements the mapping, and nothing is fetched or written.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from backend.common.cash_tickers import is_cash_ticker
from backend.common.instruments import resolve_instrument_ticker
from backend.common.portfolio_loader import list_portfolios
from backend.common.ticker_utils import canonical_ticker
from backend.routes.transactions import load_all_transactions
from mcp.server.mcpserver.exceptions import ToolError

# symbol -> (owner, account) -> {"holdings": n, "transactions": n}
_Seen = Dict[str, Dict[Tuple[str, str], Dict[str, int]]]


def _record(seen: _Seen, raw: Any, owner: str, account: str, kind: str) -> None:
    if not isinstance(raw, str) or not raw.strip() or is_cash_ticker(raw):
        return
    symbol = raw.strip().upper()
    counts = seen.setdefault(symbol, {}).setdefault((owner, account), {"holdings": 0, "transactions": 0})
    counts[kind] += 1


def _owner_key(value: Any) -> str:
    """The one form an owner takes everywhere here: the filter, the existence check and ``seen_in``.

    A missing (``None``) or blank owner is ``""`` rather than an error.
    """
    return str(value or "").strip().lower()


def _collect(owner: Optional[str]) -> _Seen:
    wanted = _owner_key(owner) or None
    portfolios = list_portfolios()
    # list_owners is list_portfolios, so that is the authoritative owner list: an owner is
    # known by being listed there, not by happening to have rows that match the filter.
    if wanted and wanted not in {_owner_key(p.get("owner")) for p in portfolios}:
        raise ToolError(f"list_unmapped_symbols: unknown owner {owner!r}; owner slugs come from list_owners.")
    seen: _Seen = {}
    for portfolio in portfolios:
        name = _owner_key(portfolio.get("owner"))
        if wanted and name != wanted:
            continue
        for account in portfolio.get("accounts") or []:
            if not isinstance(account, dict):
                continue
            account_name = str(account.get("account_type") or "")
            for holding in account.get("holdings") or []:
                if isinstance(holding, dict):
                    _record(seen, holding.get("ticker"), name, account_name, "holdings")
    for tx in load_all_transactions():
        tx_owner = _owner_key(tx.owner)
        if wanted and tx_owner != wanted:
            continue
        _record(seen, tx.ticker, tx_owner, tx.account, "transactions")
    return seen


def _resolve(symbol: str) -> Tuple[bool, Optional[str], Optional[str]]:
    """``(mapped, resolved, error)``: mapped when the backend resolves ``symbol`` to its own canonical ticker.

    The resolver rejects a malformed symbol (e.g. ``"A B.L"``) with ``ValueError``; that symbol is
    unmapped by definition, so it is reported with the ``error`` rather than aborting the scan.
    """
    try:
        resolved = resolve_instrument_ticker(symbol, create_missing=False)
    except ValueError as exc:
        return False, None, str(exc)
    # ``symbol`` is the raw (stripped, upper-cased) statement symbol from ``_record``, and
    # ``canonical_ticker`` is deliberately applied to it, not to ``resolved``: "mapped" means the
    # backend resolves the symbol to its own canonical form. A bare ``VOD`` that resolves to
    # ``VOD.L`` is therefore unmapped, as is ``MSFT.L`` resolving to ``MSFT.N``.
    return resolved is not None and resolved.upper() == canonical_ticker(symbol), resolved, None


def list_unmapped_symbols(owner: Optional[str] = None) -> Dict[str, Any]:
    """Symbols in holdings or transactions that map to no canonical ticker/instrument.

    Use it to find ticker mismatches (a statement symbol that is not the
    canonical ticker), which leave a holding priced wrongly or dropped. For the
    wider data-quality picture use get_data_quality_report. Read-only: it uses
    the backend's own symbol-to-ticker resolution against stored instrument
    metadata and never fetches or writes.

    ``owner`` (from list_owners, matched ignoring case and padding) limits it to
    that owner; omit it for everyone. An owner not in list_owners is an error.
    Cash is ignored. A symbol is mapped when it resolves to its own
    ``SYMBOL.EXCHANGE`` instrument; one that only resolves to a different
    ticker is unmapped, and that ticker is its candidate (e.g. ``VOD`` ->
    ``VOD.L``, ``MSFT.L`` -> ``MSFT.N``).

    Returns ``{count, symbols}``, empty when everything maps. Each symbol is
    ``{symbol, occurrences, seen_in, candidates}``: ``occurrences`` counts its
    holdings and transactions rows, ``seen_in`` lists ``{owner, account,
    holdings, transactions}`` per account (``owner`` is lower-cased, and empty
    for a row with no owner), and ``candidates`` holds the ticker the symbol
    resolves to, or is empty if it resolves to none; a symbol the resolver
    rejects as malformed also carries ``error``. Sorted
    by occurrences, most first.
    """

    try:
        seen = _collect(owner)
        symbols: List[Dict[str, Any]] = []
        for symbol, accounts in seen.items():
            mapped, resolved, error = _resolve(symbol)
            if mapped:
                continue
            symbols.append(
                {
                    "symbol": symbol,
                    "occurrences": sum(c["holdings"] + c["transactions"] for c in accounts.values()),
                    "seen_in": [{"owner": o, "account": a, **counts} for (o, a), counts in sorted(accounts.items())],
                    "candidates": [resolved.upper()] if resolved else [],
                    **({"error": error} if error else {}),
                }
            )
    # Loading accounts or reading instrument metadata failed: under mcp 2.x only
    # a ToolError's message reaches the client.
    except (FileNotFoundError, ValueError, RuntimeError) as exc:
        raise ToolError(f"list_unmapped_symbols failed: {exc}") from exc
    symbols.sort(key=lambda s: (-s["occurrences"], s["symbol"]))
    return {"count": len(symbols), "symbols": symbols}


def register_unmapped_symbols_tools(server: Any) -> None:
    """Register ``list_unmapped_symbols`` on ``server``."""

    server.tool()(list_unmapped_symbols)
