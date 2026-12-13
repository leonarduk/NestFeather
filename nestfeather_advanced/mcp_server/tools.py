from __future__ import annotations

import copy
import datetime as dt
import functools
import inspect
from collections import Counter
from typing import Any, Callable, Dict, List, Optional, Set, Tuple, TypeVar, Union

from mcp.server.mcpserver.exceptions import ToolError

from backend.common import instrument_api
from backend.common.data_loader import load_account_record
from backend.common.group_portfolio import build_group_portfolio, list_groups
from backend.common.instrument_api import timeseries_for_ticker
from backend.common.instruments import get_instrument_meta
from backend.common.portfolio import build_owner_portfolio
from backend.common.portfolio_loader import list_portfolios, strip_account_stem
from backend.common.prices import get_price_snapshot
from backend.routes.transactions import load_all_transactions
from backend.timeseries.cache import cache_only

from nestfeather_advanced.mcp_server.account_lookup import resolve_account_name
from nestfeather_advanced.mcp_server.allocation_tools import register_allocation_tools
from nestfeather_advanced.mcp_server.backtest_tools import register_backtest_tools
from nestfeather_advanced.mcp_server.cost_basis_tools import register_cost_basis_tools
from nestfeather_advanced.mcp_server.coverage_tools import register_coverage_tools, stored_span
from nestfeather_advanced.mcp_server.credit_risk_tools import register_credit_risk_tools
from nestfeather_advanced.mcp_server.credit_spreads_tools import register_credit_spreads_tools
from nestfeather_advanced.mcp_server.admin_tools import register_admin_tools
from nestfeather_advanced.mcp_server.data_files import register_data_file_tools
from nestfeather_advanced.mcp_server.data_quality_tools import register_data_quality_tools
from nestfeather_advanced.mcp_server.freshness import (
    DEFAULT_MIN_AGE_DAYS,
    build_report,
    held_tickers_from_portfolios,
    scan_cache,
    validate_min_age_days,
)
from nestfeather_advanced.mcp_server.fund_facts_tools import register_fund_facts_tools
from nestfeather_advanced.mcp_server.fundamentals_tools import register_fundamentals_tools
from nestfeather_advanced.mcp_server.fx_tools import register_fx_tools
from nestfeather_advanced.mcp_server.github_issues import register_issue_tool
from nestfeather_advanced.mcp_server.ingest_tools import register_ingest_tools
from nestfeather_advanced.mcp_server.market_rates_tools import register_market_rates_tools
from nestfeather_advanced.mcp_server.pension_tools import register_pension_tools
from nestfeather_advanced.mcp_server.plan_tools import register_plan_tools
from nestfeather_advanced.mcp_server.position_tools import register_position_tools
from nestfeather_advanced.mcp_server.price_trigger_tools import register_price_trigger_tools
from nestfeather_advanced.mcp_server.run_log_tools import register_run_log_tools
from nestfeather_advanced.mcp_server.risk_return_tools import register_risk_return_tools
from nestfeather_advanced.mcp_server.timeseries_fields import add_fields, normalise_fields
from nestfeather_advanced.mcp_server.tool_switches import SwitchableMCPServer
from nestfeather_advanced.mcp_server.transaction_summary import register_transaction_summary_tool
from nestfeather_advanced.mcp_server.unmapped_symbols_tools import register_unmapped_symbols_tools
from nestfeather_advanced.mcp_server.watchlist_tools import register_watchlist_tools
from nestfeather_advanced.mcp_server.web_fetch import register_web_fetch_tool
from nestfeather_advanced.mcp_server.web_search import register_web_search_tool

# mcp 2.x renamed FastMCP to MCPServer and moved transport options such as
# stateless_http from the constructor to streamable_http_app() (see app.py).
# Every tool is on by default; SwitchableMCPServer hides and refuses any tool the
# admin config switches off (mcp.mcp_tools in config.yaml).
mcp = SwitchableMCPServer("nestfeather-data")

# Data-layer errors that mean "the request was bad or the data isn't there",
# as opposed to a genuine bug. InvalidPayload subclasses ValueError and
# ProviderUnavailable subclasses RuntimeError (backend/common/data_providers.py),
# so this tuple covers both without importing them directly.
_KNOWN_DATA_ERRORS = (FileNotFoundError, ValueError, RuntimeError)

_F = TypeVar("_F", bound=Callable[..., Any])


def _wrap_data_errors(func: _F) -> _F:
    """Wrap ``_KNOWN_DATA_ERRORS`` raised by ``func`` as a clean MCP tool error.

    Raises ``ToolError`` because mcp 2.x only forwards the message of that
    exception type to the client; anything else is reduced to a generic
    "Error executing tool <name>", which is what unexpected bugs should get.

    Applied *underneath* ``@mcp.tool()`` so it also catches errors raised
    while parsing a tool's own arguments (e.g. a malformed date string),
    not just errors from the backend call the tool delegates to.
    """

    sig = inspect.signature(func)

    @functools.wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return func(*args, **kwargs)
        except _KNOWN_DATA_ERRORS as exc:
            bound = sig.bind_partial(*args, **kwargs).arguments
            params = ", ".join(f"{name}={value!r}" for name, value in bound.items())
            raise ToolError(f"{func.__name__} failed ({params}): {exc}") from exc

    return wrapper  # type: ignore[return-value]


def _parse_optional_date(value: Optional[str]) -> Optional[dt.date]:
    return dt.date.fromisoformat(value) if value else None


def _without_account_stems(portfolio: Any) -> Any:
    """``portfolio`` with the loader-internal ``_account_stem`` dropped from each account (#646)."""
    if not isinstance(portfolio, dict) or not isinstance(portfolio.get("accounts"), list):
        return portfolio
    accounts = [strip_account_stem(a) if isinstance(a, dict) else a for a in portfolio["accounts"]]
    return {**portfolio, "accounts": accounts}


@mcp.tool()
@_wrap_data_errors
def list_owners(include_groups: bool = False) -> Union[List[Dict[str, Any]], Dict[str, List[Dict[str, Any]]]]:
    """List portfolio owners and their accounts; call it first to find the ``owner`` other tools take.

    Returns a list of ``{owner, person, accounts}``, each account as stored
    (``account_type``, ``currency``, ``last_updated``, unpriced ``holdings``).
    For values use get_portfolio. With ``include_groups=true`` returns
    ``{owners, groups}`` instead; each group is ``{slug, name, members}`` and
    its ``slug`` is what ``get_portfolio(group=...)`` takes.
    """

    # The default stays a bare list so existing callers of list_owners() see no
    # change; only the opt-in flag changes the shape.
    owners = [_without_account_stems(p) for p in list_portfolios()]
    if not include_groups:
        return owners
    return {"owners": owners, "groups": list_groups()}


@mcp.tool()
@_wrap_data_errors
def get_portfolio(
    owner: Optional[str] = None,
    # Keyword-only from here: the pre-#249 signature was (owner, as_of), so a
    # positional as_of must fail loudly rather than bind to group.
    *,
    group: Optional[str] = None,
    as_of: Optional[str] = None,
) -> Dict[str, Any]:
    """Priced holdings and GBP valuation for one owner (all accounts) or one group; use it for values and totals.

    For one account's stored, unpriced holdings use get_account instead. Pass
    exactly one of ``owner`` (from list_owners) or ``group`` (a slug from
    ``list_owners(include_groups=true)``). ``as_of`` is an optional pricing
    date (YYYY-MM-DD; default latest).

    Owner result: ``{owner, as_of, trades_this_month, trades_remaining,
    accounts, total_value_estimate_gbp}``. Group result: ``{slug, name,
    members, as_of, total_value_estimate_gbp, members_summary,
    subtotals_by_account_type, accounts}``. Each account carries
    ``value_estimate_gbp`` and priced ``holdings``.
    """

    # Raised as ToolError directly: only a ToolError's message reaches the MCP
    # client under mcp 2.x. Blank (or whitespace-only) strings count as omitted,
    # like the optional dates.
    owner = (owner or "").strip() or None
    group = (group or "").strip() or None
    if bool(owner) == bool(group):
        raise ToolError(
            f"get_portfolio needs exactly one of owner or group, got owner={owner!r}, group={group!r}. "
            "Owner slugs come from list_owners, group slugs from list_owners(include_groups=true)."
        )
    pricing_date = _parse_optional_date(as_of)
    if owner:
        return build_owner_portfolio(owner, pricing_date=pricing_date)
    return build_group_portfolio(group, pricing_date=pricing_date)


@mcp.tool()
@_wrap_data_errors
def get_account(owner: str, account: str) -> Dict[str, Any]:
    """One account exactly as stored: unpriced holdings (units, cost basis, dates), no valuation.

    Use get_portfolio for market values, get_transactions for the history
    behind the holdings. ``owner`` comes from list_owners. ``account`` is the
    account's file name without ``.json`` (see
    ``list_data_files("accounts/<owner>")``), usually the lower-cased
    ``account_type`` from list_owners, e.g. ``isa``; case does not matter.

    Returns ``{owner, account_type, account, currency, last_updated,
    holdings, approvals}`` plus any other stored fields.
    """

    try:
        record = load_account_record(owner, account)
    except FileNotFoundError as exc:
        # File names are case-sensitive on S3 and Linux; "ISA" (list_owners'
        # account_type) should still find isa.json (#258).
        try:
            name = _resolve_account_name(owner, account)
        except FileNotFoundError as unresolved:
            raise unresolved from exc
        record = load_account_record(owner, name)
    return record.model_dump(mode="json")


_resolve_account_name = resolve_account_name


@mcp.tool()
@_wrap_data_errors
def get_live_prices(tickers: List[str]) -> Dict[str, Dict[str, Any]]:
    """Current quote per ticker: latest GBP price, staleness and 7/30-day % change.

    Use it for "what is it worth now / how has it moved"; use get_instrument
    for price history or instrument details. ``tickers`` as they appear in
    holdings, e.g. ``VWRL.L``. Returns ``{ticker: {last_price,
    price_currency, change_7d_pct, change_30d_pct, last_price_date,
    last_price_time, is_stale}}``; values are null when there is no price.
    """

    return get_price_snapshot(tickers)


INSTRUMENT_PARTS = ("metadata", "timeseries")


def _normalise_include(include: Optional[List[str]]) -> List[str]:
    """The requested ``get_instrument`` parts, in canonical order; None means all of them.

    An empty list or an unknown entry raises ToolError rather than returning an
    empty result, so a typo cannot look like "this ticker has no data".
    """
    if include is None:
        return list(INSTRUMENT_PARTS)
    bad = [part for part in include if not isinstance(part, str) or part.strip().lower() not in INSTRUMENT_PARTS]
    if bad or not include:
        raise ToolError(f"include must be a non-empty list drawn from {list(INSTRUMENT_PARTS)}, got: {include!r}")
    wanted = {part.strip().lower() for part in include}
    return [part for part in INSTRUMENT_PARTS if part in wanted]


@mcp.tool()
@_wrap_data_errors
def get_instrument(
    ticker: str,
    # Keyword-only, so a get_instrument_timeseries-style positional date can't
    # bind to include.
    *,
    include: Optional[List[str]] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    fields: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Daily price history and/or static details (name, sector, region, currency, ...) for one ticker.

    For the current price and 7/30-day % change use get_live_prices instead.
    ``include`` is a list of ``"metadata"`` and/or ``"timeseries"`` (default
    both). ``start_date``/``end_date`` (YYYY-MM-DD) bound the timeseries
    (default the trailing 365 days) and are an error without ``"timeseries"``.

    Returns ``{ticker, metadata?, timeseries?}`` with only the requested
    parts. ``metadata`` is the stored instrument file as-is, including any
    ``proxy`` block (the series standing in before its own price history), and
    ``{}`` for an unknown ticker. ``timeseries`` is
    ``{prices: [{date, close, close_gbp}], mini: {"7", "30", "180"}}``, where
    ``mini`` holds the last 7/30/180 price rows (trading days, not calendar days).

    ``fields`` (needs ``"timeseries"``) adds per-row extras: ``"ohlcv"`` adds
    ``open``, ``high``, ``low`` (same units as ``close``: the listing currency
    given in ``timeseries.price_currency``, not GBP) and ``volume`` (units
    traded); ``"source"`` adds the provider each bar came from. Null where the
    cache lacks a value. For which dates a series covers use get_data_coverage.

    Read-only: only stored history is returned and nothing is fetched. When the
    stored series starts after the requested window (or nothing is stored),
    ``timeseries`` also has ``stored_from`` (ISO date, or null) and ``warnings``;
    likewise ``stored_to`` when the stored series ends more than a week before it.
    """

    parts = _normalise_include(include)
    if "timeseries" not in parts and (start_date or end_date):
        raise ToolError('start_date/end_date only apply to the timeseries; add "timeseries" to include.')
    extra_fields = normalise_fields(fields)
    if "timeseries" not in parts and extra_fields:
        raise ToolError('fields only apply to the timeseries; add "timeseries" to include.')
    # Parse both dates before any backend call so a malformed date fails fast.
    start = _parse_optional_date(start_date)
    end = _parse_optional_date(end_date)
    result: Dict[str, Any] = {"ticker": ticker}
    if "metadata" in parts:
        result["metadata"] = get_instrument_meta(ticker)
    if "timeseries" in parts:
        result["timeseries"] = _stored_timeseries(ticker, start, end, extra_fields)
    return result


# A stored series starting this soon after the requested start still covers it:
# a calendar week, so a start on a weekend or in a holiday run (Christmas to New
# Year) is not reported as short history.
_STORED_HISTORY_GRACE = dt.timedelta(days=7)
_EMPTY_TIMESERIES: Dict[str, Any] = {"prices": [], "mini": {"7": [], "30": [], "180": []}}


def _default_window() -> dt.timedelta:
    """``timeseries_for_ticker``'s own window when no start_date is given, read from its signature.

    Read at call time from the backend function itself, so the two can't drift
    and a changed signature fails this call with a clear error, not the import.
    """
    days = inspect.signature(instrument_api.timeseries_for_ticker).parameters.get("days")
    if days is None or not isinstance(days.default, int):
        raise RuntimeError("timeseries_for_ticker no longer has an integer `days` default")
    return dt.timedelta(days=days.default)


def _stored_timeseries(
    ticker: str, start: Optional[dt.date], end: Optional[dt.date], extra_fields: List[str]
) -> Dict[str, Any]:
    """The stored history only, never fetched, so a read can't rewrite the data root (#648).

    With nothing stored the backend is not called at all: even a cache-only
    read of a missing series queues a background refresh that would create it.
    """
    span = stored_span(ticker)
    if span is None:
        warning = f"No price history is stored for {ticker}; get_instrument never fetches."
        return {**copy.deepcopy(_EMPTY_TIMESERIES), "stored_from": None, "warnings": [warning]}
    with cache_only():
        timeseries = timeseries_for_ticker(ticker, start_date=start, end_date=end)
        if extra_fields:
            timeseries = add_fields(ticker, timeseries, extra_fields)
    return {**timeseries, **_short_history_notes(ticker, span, start, end)}


def _short_history_notes(
    ticker: str, span: Tuple[dt.date, dt.date], start: Optional[dt.date], end: Optional[dt.date]
) -> Dict[str, Any]:
    """``stored_from``/``stored_to`` and warnings where the stored series misses part of the window."""
    stored_from, stored_to = span
    wanted_from = start or dt.date.today() - _default_window()
    wanted_to = end or dt.date.today()
    notes: Dict[str, Any] = {}
    warnings: List[str] = []
    if stored_from > wanted_from + _STORED_HISTORY_GRACE:
        notes["stored_from"] = stored_from.isoformat()
        warnings.append(
            f"Stored history for {ticker} starts on {stored_from.isoformat()}, after the requested start "
            f"{wanted_from.isoformat()}; get_instrument never fetches, so nothing earlier is returned."
        )
    if stored_to < wanted_to - _STORED_HISTORY_GRACE:
        notes["stored_to"] = stored_to.isoformat()
        warnings.append(
            f"Stored history for {ticker} ends on {stored_to.isoformat()}, before the requested end "
            f"{wanted_to.isoformat()}; get_instrument never fetches, so nothing later is returned "
            "(get_live_prices gives the latest price; get_data_freshness lists stale series)."
        )
    if warnings:
        notes["warnings"] = warnings
    return notes


MAX_TRANSACTIONS = 200
# The counts_by_type bucket (and types filter value) for a row with no type.
UNKNOWN_TYPE = "UNKNOWN"


def _matches(value: Optional[str], wanted: Optional[str]) -> bool:
    return not wanted or (value or "").lower() == wanted.lower()


@mcp.tool()
@_wrap_data_errors
def get_transactions(
    owner: Optional[str] = None,
    account: Optional[str] = None,
    ticker: Optional[str] = None,
    tx_type: Optional[str] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    limit: int = 20,
    types: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Transaction history (trades, dividends, interest, deposits, fees), newest first.

    Use it for trading history, cost basis or income; for what is held now use
    get_portfolio or get_account. Optional, case-insensitive filters, all
    applied before ``limit``: ``owner`` (from list_owners), ``account`` (an
    ``account_type`` such as ``isa``), ``ticker``, ``tx_type`` (one type),
    ``types`` (a list, e.g. ``["BUY", "SELL"]``; blank entries are an error,
    ``[]`` means no filter) and an inclusive ``start_date``/``end_date``
    (YYYY-MM-DD). ``limit`` caps the rows returned (default 20, max 200; a
    value below 1 is treated as 1).

    The newest rows are mostly cash (INTEREST, DIVIDEND, DEPOSIT, FEES), so a
    default call often has no trades: for purchases, sales or cost basis pass
    ``types=["BUY", "SELL"]`` (plus TRANSFER_IN/TRANSFER_OUT if relevant)
    rather than concluding there are none.

    Returns ``{transactions, total_count, returned, truncated,
    counts_by_type}``. ``total_count`` and ``counts_by_type`` (upper-cased
    type -> count) cover ALL matching rows, not just those returned, and
    sum to ``total_count``; a row with no type is counted, and matched by
    ``types``, as ``UNKNOWN``;
    ``truncated`` is true when more matched than were returned (narrow the
    filters or raise ``limit``). SELL rows carry ``realised_gain_gbp`` where
    the cost is known; empty fields are omitted. A malformed date is an error.
    """

    # BREAKING (nestfeather-advanced 0.5.0): this used to return a bare list of rows;
    # the rows are now under "transactions" (see the README).
    # Undated rows sort after every dated one. A malformed filter date, or a
    # stored row whose date is present but unparseable, raises ValueError (made
    # a ToolError by _wrap_data_errors) rather than being treated as undated.
    # load_all_transactions is what GET /transactions uses. It is read-only,
    # unlike account_scaffold.load_transactions (which scaffolds missing owner
    # files), and it adds ids, realised gains and instrument names.
    start = _parse_optional_date(start_date)
    end = _parse_optional_date(end_date)
    wanted_types = _normalise_types(types)
    rows = []
    for tx in load_all_transactions():
        tx_date = _parse_tx_date(tx.date)
        if not (
            _matches(tx.owner, owner)
            and _matches(tx.account, account)
            and _matches(tx.ticker, ticker)
            and _matches(tx.type, tx_type)
            and (not wanted_types or _type_key(tx.type) in wanted_types)
            and (start is None or (tx_date is not None and tx_date >= start))
            and (end is None or (tx_date is not None and tx_date <= end))
        ):
            continue
        rows.append((tx_date or dt.date.min, tx.model_dump(mode="json", exclude_none=True)))
    rows.sort(key=lambda row: row[0], reverse=True)
    returned = [row for _, row in rows[: max(1, min(limit, MAX_TRANSACTIONS))]]
    return {
        "transactions": returned,
        "total_count": len(rows),
        "returned": len(returned),
        "truncated": len(rows) > len(returned),
        "counts_by_type": dict(Counter(_type_key(row.get("type")) for _, row in rows)),
    }


def _type_key(value: Optional[str]) -> str:
    """A row's type as ``counts_by_type`` and the ``types`` filter both see it."""
    return (value or UNKNOWN_TYPE).upper()


def _normalise_types(types: Optional[List[str]]) -> Set[str]:
    """Upper-cased type filter; an empty list means no filter.

    Non-string, empty or whitespace-only entries raise ValueError rather than
    being dropped, so ``types=[""]`` cannot silently turn into "no filter".
    """
    bad = [t for t in types or [] if not isinstance(t, str) or not t.strip()]
    if bad:
        raise ValueError(f"types entries must be non-empty strings, got: {bad!r}")
    return {t.strip().upper() for t in types or []}


def _parse_tx_date(value: Optional[str]) -> Optional[dt.date]:
    """A stored row's date; None when absent/empty (undated), ValueError when malformed."""
    return dt.date.fromisoformat(str(value)[:10]) if value else None


def _current_held_tickers() -> Tuple[Optional[List[str]], Optional[str]]:
    """Tickers of every current holding, read from the account files (no pricing).

    Returns ``(tickers, None)``, or ``(None, error)`` when the holdings can't be
    loaded so the freshness report still renders -- flagged ``held_known: False``
    with the reason in ``held_lookup_error`` -- rather than failing outright.
    """
    try:
        return sorted(held_tickers_from_portfolios(list_portfolios())), None
    # Broader than _KNOWN_DATA_ERRORS: a malformed account structure can raise
    # KeyError/TypeError/AttributeError, and holdings are only an annotation here --
    # the error is surfaced in held_lookup_error, not swallowed.
    except (*_KNOWN_DATA_ERRORS, KeyError, TypeError, AttributeError) as exc:
        return None, f"{type(exc).__name__}: {exc}"


@mcp.tool()
def get_data_freshness(min_age_days: int = DEFAULT_MIN_AGE_DAYS, as_of: Optional[str] = None) -> Dict[str, Any]:
    """Audit the whole price cache for series that have stopped updating.

    Use it to judge whether stored prices are stale; for one ticker's current
    quote use get_live_prices (its ``is_stale``). Lists series not updated for
    ``min_age_days`` (default 7, >= 0) calendar days before ``as_of``
    (YYYY-MM-DD, default today). Read-only; never fetches prices.

    Returns ``{as_of, min_age_days, count, held_stale_count, held_known,
    stale, no_data, future_dated, unreadable}``, plus ``held_lookup_error``
    when holdings could not be loaded. Each entry has ``ticker``,
    ``exchange``, ``held``; ``stale`` entries (held first, then most stale)
    add ``last_date`` and ``days_since_last_update``. ``no_data`` has no usable
    date, ``future_dated`` is dated after ``as_of`` and ``unreadable`` failed
    to load (with ``error``); ``count`` is all stale series. The cache also holds
    benchmark, FX and other unheld series, so judge the portfolio by
    ``held: true`` entries and ``held_stale_count``. When ``held_known`` is
    false every ``held`` is false and means "unknown".
    """

    # Raised as ToolError (not via _wrap_data_errors' ValueError) because only a
    # ToolError's message reaches the MCP client under mcp 2.x.
    try:
        threshold = validate_min_age_days(min_age_days)
    except ValueError as exc:
        raise ToolError(str(exc)) from exc
    try:
        reference = _parse_optional_date(as_of) or dt.date.today()
    except ValueError:
        raise ToolError(f"as_of must be an ISO date (YYYY-MM-DD), got: {as_of!r}") from None
    try:
        rows = scan_cache()
    except _KNOWN_DATA_ERRORS as exc:
        raise ToolError(f"get_data_freshness failed: {exc}") from exc
    held, held_error = _current_held_tickers()
    report = build_report(rows, threshold, reference, held_tickers=held)
    if held_error is not None:
        report["held_lookup_error"] = held_error
    return report


# GBP totals over the full transaction history, incl. pension contributions per tax year (#406).
register_transaction_summary_tool(mcp)
# Allocation by asset class, sector, region and currency (#405).
register_allocation_tools(mcp)
# Model mixes or current holdings through stored history: falls, recovery, phasing (#411).
register_backtest_tools(mcp)

# The app's pension forecast plus annual allowance / carry-forward headroom (#412).
register_pension_tools(mcp)

# The owner's investment plan record, drift against its target and review staleness (#557).
register_plan_tools(mcp)

# Read-only raw access to the data area (e.g. accounts/<owner>/<file>.json).
register_data_file_tools(mcp)

# The repository comes from the admin config (mcp_github_repo); the token is a secret.
register_issue_tool(mcp)

# Adds an instrument (metadata, history backfill, classification) to the data root; dry-run by default (#413).
register_admin_tools(mcp)

register_price_trigger_tools(mcp)

# Read and edit the user's saved watchlists, the store the Watchlist tab uses.
register_watchlist_tools(mcp)

# One read-only roll-up of data problems: costs, ISINs, series (#221).
register_data_quality_tools(mcp)

# One holding's cost basis, its source and how it was derived (#217).
register_cost_basis_tools(mcp)

# Fundamentals, valuation screening and sector peer comparison (leonarduk/NestFeather#8557).
register_fundamentals_tools(mcp)

# Rank instruments by Sharpe ratio over trailing windows, held or not (#724).
register_risk_return_tools(mcp)

# Stored, dated bond/fund facts (duration, YTM, TER, ISIN) from issuer pages (#410).
register_fund_facts_tools(mcp)

# Stored daily FX rates to GBP from the canonical FX store (#408).
register_fx_tools(mcp)

# Bank Rate and gilt par yields from stored Bank of England series (#409).
register_market_rates_tools(mcp)

# Corporate credit spreads from stored FRED series (#687).
register_credit_spreads_tools(mcp)
register_credit_risk_tools(mcp)

# News and external context, e.g. explaining a price move (leonarduk/NestFeather#9080).
# The search API key is a secret (env).
register_web_search_tool(mcp)

# Sanity check of one position's units, cost and value against the market price (#222).
register_position_tools(mcp)

# Date coverage of the cached price series (#407).
register_coverage_tools(mcp)

# Recent batch/job outcomes from the backend's run records (#223).
register_run_log_tools(mcp)

# Symbols that resolve to no canonical ticker (#220).
register_unmapped_symbols_tools(mcp)

# Reads a public page the user points at, beyond search snippets (leonarduk/NestFeather#9287).
register_web_fetch_tool(mcp)

# Did an import load, and what did it drop? Reads the backend's recorded import runs (#219).
register_ingest_tools(mcp)
