"""MCP tools for fundamentals and valuation: per-instrument data, screening and peers.

They read through the screener engine's fundamentals cache
(``nestfeather_advanced.screener.fetch_fundamentals``), so repeated calls for a ticker
on the same day do not hit the data provider again. Fields a provider does not
supply come back as ``null``, never ``0``. Like every tool they are on by
default and can be switched off one by one in the admin config, or with the rest
of the ``market`` toolset (see ``tool_switches``).
"""

from __future__ import annotations

import functools
from typing import Any, Callable, Dict, List, Optional, TypeVar

import requests
from backend.common.portfolio_loader import list_portfolios
from mcp.server.mcpserver.exceptions import ToolError

from nestfeather_advanced.screener import fetch_fundamentals, screen
from nestfeather_advanced.screener.peers import MAX_PEERS, peer_comparison
from nestfeather_advanced.screener.portfolio_screen import failure_reason, portfolio_valuation_screen
from nestfeather_advanced.screener.portfolio_technicals import portfolio_technicals_screen
from nestfeather_advanced.screener.technicals import instrument_technicals
from nestfeather_advanced.screener.valuation import instrument_valuation

MAX_SCREEN_TICKERS = 50
MAX_FUNDAMENTALS_TICKERS = 20


# The screen() thresholds a caller may pass in ``filters``. Kept as an explicit
# list rather than read from screen()'s signature, so a new screen() parameter
# (a cache or timeout flag) never becomes a caller-settable filter by accident.
# tests/mcp_server/test_fundamentals_tools.py checks it against screen()'s
# keyword-only *_min/*_max parameters, so adding a threshold there fails until it
# is added here too.
SCREEN_FILTERS: tuple[str, ...] = (
    "peg_max",
    "pe_max",
    "de_max",
    "lt_de_max",
    "interest_coverage_min",
    "current_ratio_min",
    "quick_ratio_min",
    "fcf_min",
    "eps_min",
    "gross_margin_min",
    "operating_margin_min",
    "net_margin_min",
    "ebitda_margin_min",
    "roa_min",
    "roe_min",
    "roi_min",
    "dividend_yield_min",
    "dividend_payout_ratio_max",
    "beta_max",
    "shares_outstanding_min",
    "float_shares_min",
    "market_cap_min",
    "high_52w_max",
    "low_52w_min",
    "avg_volume_min",
    "pb_max",
    "ps_max",
    "ev_ebitda_max",
    "revenue_growth_min",
    "earnings_growth_min",
)

_F = TypeVar("_F", bound=Callable[..., Any])


def _tool_errors(func: _F) -> _F:
    """Re-raise bad input and provider failures as ``ToolError`` so the message reaches the client.

    Under mcp 2.x only a ``ToolError``'s message is shown to the client; anything
    else is reduced to a generic "Error executing tool".
    """

    @functools.wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return func(*args, **kwargs)
        except (ValueError, RuntimeError, requests.RequestException) as exc:
            raise ToolError(f"{func.__name__} failed: {exc}") from exc

    return wrapper  # type: ignore[return-value]


def _clean_tickers(tickers: List[str], limit: int) -> List[str]:
    if not isinstance(tickers, list) or not all(isinstance(t, str) for t in tickers):
        raise ValueError("tickers must be an array of strings")
    cleaned = list(dict.fromkeys(t.strip().upper() for t in tickers if t.strip()))
    if not cleaned:
        raise ValueError("tickers must contain at least one ticker")
    if len(cleaned) > limit:
        raise ValueError(f"tickers must contain at most {limit} entries")
    return cleaned


def _clean_filters(filters: Optional[Dict[str, float]]) -> Dict[str, float]:
    if not filters:
        return {}
    unknown = sorted(set(filters) - set(SCREEN_FILTERS))
    if unknown:
        raise ValueError(f"unknown filters {unknown}; allowed: {', '.join(SCREEN_FILTERS)}")
    for name, value in filters.items():
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"filter {name} must be a number")
    return dict(filters)


def _as_requested(ticker: str, fundamentals: Any) -> Dict[str, Any]:
    """``fundamentals`` reported under the ticker the caller passed.

    ``fetch_fundamentals`` returns a padded EPIC (``AV.``) under its listing
    (``AV.L``); the reply keeps the caller's form so it lines up with the request.
    """

    return {**fundamentals.model_dump(), "ticker": ticker}


def _fundamentals_for_each(tickers: List[str]) -> Dict[str, Any]:
    results: List[Dict[str, Any]] = []
    failed: List[Dict[str, str]] = []
    for ticker in tickers:
        try:
            results.append(_as_requested(ticker, fetch_fundamentals(ticker)))
        except (ValueError, RuntimeError, requests.RequestException) as exc:
            failed.append({"ticker": ticker, "error": failure_reason(exc)})
    return {"results": results, "failed": failed}


@_tool_errors
def get_instrument_fundamentals(ticker: Optional[str] = None, tickers: Optional[List[str]] = None) -> Dict[str, Any]:
    """Fundamentals and valuation ratios (P/E, P/B, dividend yield...) for a ticker (e.g. ``AAPL.N``, ``VOD.L``).

    Use it for "is it cheap / profitable / indebted?"; for NAV discount, benchmark
    and risk with data-quality caveats use get_instrument_valuation; for price history or static
    details (sector, currency) use get_instrument, for the current price
    get_live_prices, to filter many tickers screen_instruments, and to set its
    multiples against its sector get_peer_comparison. Data comes from Yahoo Finance
    (Alpha Vantage as fallback) and is cached for at most a day, so a call may
    fetch from the provider.

    Pass ``ticker`` for one instrument, or ``tickers`` (up to 20) for several
    in one call, which returns ``{results, failed}``: ``results`` holds one
    object per ticker as below, ``failed`` lists ``{ticker, error}`` for those
    whose fetch failed.

    Returns one flat object: ``ticker``, ``name``; provenance ``source``
    (``yahoo`` or ``alpha_vantage``; cite it with ``as_of``, the date the values
    were fetched) -- ``source`` null means no provider had data and every value
    is null; valuation ``pe_ratio`` (trailing), ``forward_pe``, ``peg_ratio``,
    ``pb_ratio``, ``ps_ratio``, ``ev_ebitda``, ``eps``, ``book_value`` (with
    ``book_value_as_of``); growth and margins ``revenue_growth``, ``earnings_growth``,
    ``gross_margin``, ``operating_margin``, ``net_margin``, ``ebitda_margin``;
    returns ``roe``, ``roa``, ``roi``; balance sheet ``de_ratio``,
    ``lt_de_ratio``, ``current_ratio``, ``quick_ratio``,
    ``fcf``, ``total_debt``, ``total_cash``, ``net_debt``, ``ebitda`` (trailing,
    in ``financial_currency``), ``net_debt_to_ebitda`` (null unless EBITDA is
    positive); from the latest
    annual statements (Yahoo only, fiscal period ending ``statements_as_of``)
    ``ebit``, ``total_assets``, ``total_liabilities``, ``retained_earnings``,
    ``working_capital``, ``interest_coverage`` (EBIT / interest expense) and
    ``altman_z`` (original public-company Z-score: below 1.8 distress, above
    3.0 safe; null unless every input is present and ``market_cap`` is in, or
    can be converted with stored FX to, ``financial_currency``, the rate used
    being ``market_cap_fx_rate``; not meaningful for banks, insurers or
    property companies); ``price`` in
    ``currency`` (``GBp`` = pence) with ``financial_currency`` for the
    statement figures; dividends ``dividend_yield`` (a fraction, 0.034 = 3.4%),
    ``dividend_payout_ratio``; and ``beta``, ``market_cap``, ``revenue``, ``shares_outstanding``,
    ``float_shares``, ``high_52w``, ``low_52w``, ``avg_volume``. Values are as
    the provider reports them (growth and margins as fractions, 0.12 =
    12%); a value the provider does not supply is null, never 0.
    """

    if tickers is not None:
        if ticker and ticker.strip():
            raise ValueError("pass ticker or tickers, not both")
        return _fundamentals_for_each(_clean_tickers(tickers, MAX_FUNDAMENTALS_TICKERS))
    ticker = (ticker or "").strip().upper()
    if not ticker:
        raise ValueError("ticker is required (or tickers, for several)")
    return _as_requested(ticker, fetch_fundamentals(ticker))


@_tool_errors
def screen_instruments(tickers: List[str], filters: Optional[Dict[str, float]] = None) -> List[Dict[str, Any]]:
    """Filter up to 50 given tickers by fundamentals thresholds; returns those passing every filter.

    Use it to shortlist (e.g. "which of these have P/E under 15?"); for one
    ticker's full numbers use get_instrument_fundamentals, and to compare one
    ticker with its sector use get_peer_comparison. It does not discover
    tickers: pass them, e.g. from get_portfolio holdings; to screen everything
    held use screen_portfolio_valuations. Each ticker may fetch from the
    provider, as get_instrument_fundamentals does.

    ``filters`` maps threshold names to numbers, e.g. ``{"pe_max": 15,
    "pb_max": 2, "dividend_yield_min": 0.03}``: ``*_max`` keeps values at or
    below the limit and ``*_min`` at or above, in the units of
    get_instrument_fundamentals' fields. Names include pe_max, peg_max, pb_max,
    ps_max, ev_ebitda_max, revenue_growth_min, earnings_growth_min, roe_min,
    dividend_yield_min, de_max and market_cap_min; an unknown name is an error
    that lists them all. With no filters every fetchable ticker is returned. A
    ticker missing a filtered value is excluded, and one whose data cannot be
    fetched is silently left out, so absence does not prove it failed a filter.

    Returns a list of objects with the same fields as get_instrument_fundamentals.
    """

    cleaned = _clean_tickers(tickers, MAX_SCREEN_TICKERS)
    return [row.model_dump() for row in screen(cleaned, **_clean_filters(filters))]


@_tool_errors
def screen_portfolio_valuations(
    owners: Optional[List[str]] = None,
    thresholds: Optional[Dict[str, Optional[float]]] = None,
    include_trusts: bool = False,
) -> Dict[str, Any]:
    """Screen every company held across all portfolios (or the named ``owners``) for cheap/expensive valuations.

    Use it for "which of my holdings look cheap or expensive?"; it finds the
    tickers itself, with no limit on how many, and accounts for every one. To
    filter a ticker list you choose use screen_instruments; for one ticker's
    full numbers get_instrument_fundamentals; for a trust's NAV discount with
    caveats get_instrument_valuation. The first call of the day may take a
    while: each held ticker may fetch from the provider (cached for a day).

    ``owners`` limits the screen to those owner slugs (from list_owners); an
    unknown one is an error and ``[]`` means every owner. Funds and ETFs are excluded, as are investment
    trusts unless ``include_trusts`` is true (they then also carry
    ``nav_premium_discount``, price / NAV - 1, with ``nav_source``,
    ``nav_as_of``, ``nav_age_days``, ``nav_status`` (``current``, ``stale``
    or ``undated``; only a current NAV's premium/discount is reliable) and
    ``nav_warnings``). ``thresholds``
    overrides any of the defaults (``null`` turns a bound off): ``pe_cheap_max`` 15, ``pe_expensive_min`` 25,
    ``pb_cheap_max`` 1, ``pb_expensive_min`` 4, ``ev_ebitda_cheap_max`` 8,
    ``ev_ebitda_expensive_min`` 15, ``dividend_yield_cheap_min`` 0.05 (a
    fraction) and ``dividend_yield_expensive_max`` null. Bounds are inclusive.

    Returns ``{owners, thresholds, counts, results, excluded, no_data, failed,
    unclassified, nav_max_age_days, nav_attention, note}``. Each held non-cash ticker is in exactly one of
    ``results``, ``excluded`` (``reason``), ``no_data`` (no provider had
    fundamentals) or ``failed`` (``error``), so a ticker missing from
    ``results`` was not silently dropped. Each result has ``ticker``, ``name``,
    ``owners``, ``instrument_type``, ``kind`` (``company``,
    ``investment_trust`` or ``unclassified``), ``pe_ratio`` (trailing),
    ``pb_ratio``, ``ev_ebitda``, ``dividend_yield``, ``flags`` (per metric
    ``cheap``/``expensive``/``neutral``, ``not_meaningful`` for a non-positive
    multiple or a negative yield, null when missing), ``signal`` (``cheap``,
    ``expensive``, ``mixed``, ``neutral``, or ``no_data`` when no metric is
    usable, including when every one is ``not_meaningful``), ``source`` and
    ``as_of``.
    ``unclassified`` lists screened tickers with no instrument type recorded:
    they are treated as companies but may be trusts or funds.
    ``nav_attention`` lists screened trusts whose NAV is stale (older than
    ``nav_max_age_days``, a config setting) or undated, with ``ticker``,
    ``owners``, ``nav_status``, ``nav_as_of``, ``nav_age_days`` and
    ``nav_source``: tell the user their premium/discount is unreliable until
    the NAV is updated. Threshold flags only, not a fair-value estimate or a
    recommendation.
    """

    if owners is not None:
        if not isinstance(owners, list) or not all(isinstance(o, str) for o in owners):
            raise ValueError("owners must be an array of strings")
        names = list(dict.fromkeys(o.strip() for o in owners if o.strip()))
        if owners and not names:
            raise ValueError("owners must name at least one owner; omit it to screen all owners")
        owners = names or None
    if thresholds is not None and not isinstance(thresholds, dict):
        raise ValueError("thresholds must be an object")
    return portfolio_valuation_screen(
        list_portfolios(), owners=owners, thresholds=thresholds, include_trusts=bool(include_trusts)
    )


@_tool_errors
def get_peer_comparison(ticker: str, peers: Optional[List[str]] = None) -> Dict[str, Any]:
    """One ticker's valuation multiples set against the median of its sector peers.

    Use it for "is it expensive for its sector?"; for the raw numbers use
    get_instrument_fundamentals. Peers default to the other instruments nestfeather
    tracks in the same sector (per instrument metadata), up to 10. Pass
    ``peers`` (at most 10) to choose them instead; it is required when the
    ticker has no recorded sector.
    Each ticker may fetch from the provider, as get_instrument_fundamentals does.

    Returns ``{ticker, name, sector, peers, peers_failed, metrics, note}``.
    ``peers`` lists the peers compared and ``peers_failed`` those whose data
    could not be fetched. ``metrics`` maps ``pe_ratio``, ``pb_ratio``,
    ``ps_ratio``, ``ev_ebitda``, ``peg_ratio`` and ``dividend_yield`` to
    ``{value, peer_median, peer_count, vs_median_pct, position}``. ``position``
    is ``below``, ``in_line`` (within 10% of the median) or ``above``;
    ``insufficient_peers`` when fewer than 3 peers have a usable value; or
    ``not_comparable`` when the ticker's own value is missing or, for the
    multiples, not positive (e.g. a P/E from losses). Relative positioning only,
    not a fair-value estimate or a recommendation.
    """

    peer_list = _clean_tickers(peers, MAX_PEERS) if peers else None
    return peer_comparison(ticker or "", peer_list)


@_tool_errors
def get_instrument_valuation(ticker: str) -> Dict[str, Any]:
    """Valuation profile for one ticker: multiples, NAV premium/discount, yield, gearing, benchmark and risk.

    Use it for "is it cheap, and how sure are we?", and for investment trusts'
    discount to NAV; for every raw provider field use get_instrument_fundamentals,
    and to set multiples against sector peers get_peer_comparison. May fetch from
    the provider (cached for at most a day) and reads up to five years of prices.

    Returns ``{ticker, name, instrument_type, is_closed_end_fund, price,
    price_currency, valuation, nav, income, balance_sheet, benchmark, risk,
    data_quality}``. ``valuation``: ``pe_ratio`` (trailing), ``forward_pe``,
    ``pb_ratio``, ``ev_ebitda``; both P/Es are null for a closed-end fund (its
    earnings include portfolio gains; a warning quotes the provider's value).
    ``nav``: ``nav_per_share``, ``currency``,
    ``as_of``, ``source`` (``metadata`` = recorded on the instrument;
    ``reported_book_value`` = the provider's last reported net assets per share,
    used only for instruments typed as investment trusts),
    ``premium_discount`` (price / NAV - 1; negative = discount; null for an
    undated book value, which can have the wrong sign), ``age_days``,
    ``max_age_days`` (the configured limit) and ``status`` (``current``,
    ``stale`` = older than the limit, ``undated`` = age unknown, as for most
    book values). Trust NAVs move daily: quote a stale or undated NAV's
    premium/discount only with its age, as unreliable. ``income``:
    ``dividend_yield``, ``dividend_yield_source`` (``provider``, or
    ``stored_dividends`` = trailing-12-month stored dividends / price, used
    when the provider has no positive yield), ``payout_ratio``,
    ``dividend_cover``. ``balance_sheet``:
    ``net_debt``, ``net_gearing`` (net debt / net assets), ``debt_to_equity``
    (percent, as Yahoo reports it). ``benchmark``: ``{ticker, name, source,
    asset_class, asset_class_basis, note}``, a comparison reference, not index
    membership: ``metadata`` (set on the instrument), ``aic_sector`` (a
    regional index matching an investment trust's AIC sector, e.g. Japan),
    ``exchange_default`` (an equity index, used only for equities) or ``none``
    (a bond, cash, commodity or unclassifiable fund: ``ticker`` and beta are
    null and ``note`` says why). ``risk``: ``volatility_1y``, ``beta_3y`` (weekly, against the
    benchmark), ``beta_provider``, ``max_drawdown`` with peak/trough dates and
    the history span. ``data_quality``: ``price_last_date``, ``price_stale``,
    ``suspect_moves`` (one-day moves of 50%+, likely artefacts) and
    ``warnings``; read them before relying on any number. Ratios are fractions
    (0.05 = 5%); a value no source supplies is null, never estimated.
    """

    return instrument_valuation(ticker or "").model_dump()


@_tool_errors
def get_instrument_technicals(ticker: str) -> Dict[str, Any]:
    """Technical indicators for one ticker from its daily closes: trend, momentum, range and relative strength.

    Use it for "what is the chart doing?" -- trend, overbought/oversold, distance
    from the 52-week high -- and pair it with get_instrument_valuation, which
    answers "is it cheap?". Reads up to two years of the app's cached closes; no
    provider call except for an untracked benchmark.

    Returns ``{ticker, name, price, price_currency, as_of, moving_averages, rsi,
    macd, bollinger, range_52w, returns, return_basis, relative_strength,
    signals, data_quality}``. ``moving_averages``: ``sma_20``/``sma_50``/``sma_200``,
    ``vs_sma_*`` (price / average - 1), ``trend`` (``uptrend`` = price > 50 >
    200, ``downtrend`` = the reverse, else ``mixed``), ``cross_state``
    (``golden``/``death``) and the last cross with its date. ``rsi``: 14-day
    Wilder ``value`` and ``zone`` (``overbought`` >= 70, ``oversold`` <= 30,
    ``neutral``). ``macd``: 12/26/9 ``macd``, ``signal``, ``histogram`` and the
    ``last_crossover`` (``bullish``/``bearish``) with its date. ``bollinger``:
    20-day, 2 standard deviation bands and ``percent_b`` (0 = lower band, 1 =
    upper). ``range_52w``: high/low with dates, ``position`` (0 = at the low, 1 =
    at the high) and ``from_high``. ``returns``: ``1m``, ``3m``, ``6m``, ``1y``
    total returns (dividends reinvested); ``return_basis`` is ``total``, or
    ``price`` (with a warning) when no dividend history is stored, so income is
    left out. ``relative_strength``: the benchmark (as in
    get_instrument_valuation), ``excess_3m``/``excess_1y`` (total return less the
    benchmark's) and ``benchmark_return_basis``; the excesses are null, with
    a warning, for a bond, cash, commodity or unclassifiable fund with no
    benchmark of its own, rather than a misleading comparison with an equity
    index. ``signals`` restates the readings in plain words; they
    describe the chart and are not buy or sell recommendations, so present them
    as such. Averages, RSI, MACD, Bollinger and the 52-week range use the
    traded price. Closes only, so no ATR or volume indicators. Fractions (0.05 = 5%);
    price levels are in the quote's units (pence for GBX). An indicator without
    enough history is null; read ``data_quality.warnings`` first.
    """

    return instrument_technicals(ticker or "").model_dump()


@_tool_errors
def screen_portfolio_technicals(
    owners: Optional[List[str]] = None,
    filters: Optional[Dict[str, Any]] = None,
    sort_by: Optional[str] = None,
    limit: Optional[int] = None,
) -> Dict[str, Any]:
    """Screen every instrument held across all portfolios (or the named ``owners``) on its technical readings.

    Use it for "which of my holdings are in a downtrend / oversold / below their
    200-day average / near their 52-week low / lagging the market?"; it finds
    the tickers itself and accounts for every one. For one ticker's full
    readings use get_instrument_technicals. To set charts against valuation
    ("cheap and oversold" vs "cheap but falling"), also call
    screen_portfolio_valuations and join on ``ticker``. Reads the app's cached
    closes; funds, ETFs and trusts are included.

    ``owners`` limits it to those owner slugs (from list_owners); an unknown
    one is an error. ``filters`` keeps rows meeting every condition given
    (a row missing that reading never matches): ``trend``
    (``uptrend``/``downtrend``/``mixed``), ``cross_state``
    (``golden``/``death``), ``rsi_zone`` (``overbought``/``oversold``/
    ``neutral``), ``macd_last_crossover`` (``bullish``/``bearish``),
    ``below_sma_200`` / ``above_sma_200`` (booleans), and inclusive numeric
    bounds ``rsi_min``, ``rsi_max``, ``range_position_min``,
    ``range_position_max`` (0 = at the 52-week low, 1 = at the high),
    ``from_high_max``, ``return_1m_min``/``_max``, ``return_1y_min``/``_max``,
    ``excess_1y_min``/``_max`` (fractions, 0.05 = 5%). ``sort_by`` ranks the
    results by ``rsi``, ``range_position``, ``from_high``, ``vs_sma_200``,
    ``percent_b``, ``return_1m``/``3m``/``6m``/``1y``, ``excess_3m`` or
    ``excess_1y``, ascending, or descending with a ``-`` prefix; rows without
    that reading go last. ``limit`` caps the results (``truncated`` says so).

    Returns ``{owners, filters, sort_by, counts, results, filtered_out,
    no_data, failed, truncated, note}``. Each held non-cash ticker is in
    exactly one of ``results``, ``filtered_out`` (tickers that did not match),
    ``no_data`` (no price history) or ``failed`` (``error``). ``counts`` covers
    every screened ticker before filtering: ``uptrend``, ``downtrend``,
    ``mixed``, ``below_sma_200``, ``oversold``, ``overbought``,
    ``near_52w_high``/``near_52w_low`` (within 5% of the range's end). Each
    result has ``ticker``, ``name``, ``owners``, ``instrument_type``,
    ``price``, ``price_currency``, ``as_of``, ``trend``, ``vs_sma_50``,
    ``vs_sma_200``, ``cross_state``, ``last_cross`` and its date, ``rsi``,
    ``rsi_zone``, ``macd_last_crossover`` and its date, ``percent_b``,
    ``range_position``, ``from_high``, ``return_1m``/``3m``/``6m``/``1y``
    (total returns, dividends reinvested), ``return_basis`` (``total``, or
    ``price`` when no dividend history is stored), ``benchmark`` (ticker, null
    when none is comparable), ``benchmark_source``, ``asset_class``,
    ``excess_3m``, ``excess_1y``, ``benchmark_return_basis``, ``price_stale``
    and ``warnings``. Bond, cash, commodity and unclassifiable funds without a
    benchmark of their own have null ``excess_*``, so they never match an
    ``excess_1y`` filter and sort last on it. Readings describe past prices
    and are not buy or sell recommendations; present them as such.
    """

    if owners is not None:
        if not isinstance(owners, list) or not all(isinstance(o, str) for o in owners):
            raise ValueError("owners must be an array of strings")
        names = list(dict.fromkeys(o.strip() for o in owners if o.strip()))
        if owners and not names:
            raise ValueError("owners must name at least one owner; omit it to screen all owners")
        owners = names or None
    return portfolio_technicals_screen(list_portfolios(), owners=owners, filters=filters, sort_by=sort_by, limit=limit)


def register_fundamentals_tools(server: Any) -> None:
    """Register the fundamentals, valuation, screening and peer comparison tools on ``server``."""

    for tool in (
        get_instrument_fundamentals,
        get_instrument_valuation,
        get_instrument_technicals,
        screen_instruments,
        screen_portfolio_valuations,
        screen_portfolio_technicals,
        get_peer_comparison,
    ):
        server.tool()(tool)
