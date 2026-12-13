"""Screen every instrument held across the portfolios on its technical readings.

The portfolio-wide counterpart of :func:`nestfeather_advanced.screener.technicals.instrument_technicals`,
built like :mod:`nestfeather_advanced.screener.portfolio_screen`: the tickers come from
the holdings themselves and every held non-cash ticker ends up in exactly one of
``results``, ``filtered_out``, ``no_data`` or ``failed``, so a missing ticker is
never mistaken for "did not match".

Unlike the valuation screen, funds, ETFs and investment trusts are included:
a price chart means the same thing whatever the wrapper. Each row is a compact
summary of the instrument's technicals (trend, cross, RSI, MACD, Bollinger %B,
52-week range, returns, relative strength); ``filters`` keeps the rows matching
every condition given and ``sort_by`` ranks them. Returns and excess returns are
total returns (dividends reinvested), with ``return_basis`` /
``benchmark_return_basis`` saying ``"price"`` where no dividend history is
stored. The readings describe past prices only; they are not recommendations.
"""

from __future__ import annotations

from datetime import date
from typing import Any, Callable, Dict, Iterable, List, Optional

import pandas as pd
from backend.common.instruments import get_instrument_meta
from backend.timeseries.corporate_actions import stored_dividends
from backend.timeseries.total_return import DividendLoader

from nestfeather_advanced.screener.portfolio_screen import failure_reason, held_tickers_by_owner
from nestfeather_advanced.screener.technicals import InstrumentTechnicals, instrument_technicals
from nestfeather_advanced.screener.valuation import PriceLoader, _meta_str, default_price_loader

# filter name -> allowed values (enum filters) or None (numeric bound / boolean).
ENUM_FILTERS: Dict[str, frozenset] = {
    "trend": frozenset({"uptrend", "downtrend", "mixed"}),
    "cross_state": frozenset({"golden", "death"}),
    "rsi_zone": frozenset({"overbought", "oversold", "neutral"}),
    "macd_last_crossover": frozenset({"bullish", "bearish"}),
}
# filter name -> (row field, "min" | "max"). Bounds are inclusive.
NUMERIC_FILTERS: Dict[str, tuple] = {
    "rsi_min": ("rsi", "min"),
    "rsi_max": ("rsi", "max"),
    "range_position_min": ("range_position", "min"),
    "range_position_max": ("range_position", "max"),
    "from_high_max": ("from_high", "max"),
    "return_1m_min": ("return_1m", "min"),
    "return_1m_max": ("return_1m", "max"),
    "return_1y_min": ("return_1y", "min"),
    "return_1y_max": ("return_1y", "max"),
    "excess_1y_min": ("excess_1y", "min"),
    "excess_1y_max": ("excess_1y", "max"),
}
BOOLEAN_FILTERS = frozenset({"below_sma_200", "above_sma_200"})
ALLOWED_FILTERS = tuple(ENUM_FILTERS) + tuple(NUMERIC_FILTERS) + tuple(sorted(BOOLEAN_FILTERS))

SORT_FIELDS = (
    "rsi",
    "range_position",
    "from_high",
    "vs_sma_200",
    "percent_b",
    "return_1m",
    "return_3m",
    "return_6m",
    "return_1y",
    "excess_3m",
    "excess_1y",
)

NOTE = (
    "Readings from past daily closes; they describe what each price has done, not what it will do, "
    "and are not buy or sell recommendations. Funds and trusts are included. Join with "
    "screen_portfolio_valuations on ticker to set these against valuation."
)

TechnicalsFn = Callable[..., InstrumentTechnicals]
MetaLoader = Callable[[str], Dict[str, Any]]


def resolve_filters(filters: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Validate ``filters``; return them with ``None`` values dropped."""

    if not filters:
        return {}
    if not isinstance(filters, dict):
        raise ValueError("filters must be an object")
    unknown = sorted(set(filters) - set(ALLOWED_FILTERS))
    if unknown:
        raise ValueError(f"unknown filters {unknown}; allowed: {', '.join(ALLOWED_FILTERS)}")
    resolved: Dict[str, Any] = {}
    for name, value in filters.items():
        if value is None:
            continue
        if name in ENUM_FILTERS:
            if not isinstance(value, str) or value.strip().lower() not in ENUM_FILTERS[name]:
                raise ValueError(f"filter {name} must be one of {', '.join(sorted(ENUM_FILTERS[name]))}")
            resolved[name] = value.strip().lower()
        elif name in BOOLEAN_FILTERS:
            if not isinstance(value, bool):
                raise ValueError(f"filter {name} must be true or false")
            resolved[name] = value
        else:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"filter {name} must be a number")
            resolved[name] = float(value)
    if resolved.get("below_sma_200") and resolved.get("above_sma_200"):
        raise ValueError("below_sma_200 and above_sma_200 cannot both be true")
    return resolved


def parse_sort(sort_by: Optional[str]) -> tuple[Optional[str], bool]:
    """``(field, descending)`` from ``"rsi"`` / ``"-excess_1y"``; ``(None, False)`` when unset."""

    if not sort_by:
        return None, False
    if not isinstance(sort_by, str):
        raise ValueError("sort_by must be a string")
    descending = sort_by.startswith("-")
    field = sort_by.lstrip("-").strip()
    if field not in SORT_FIELDS:
        raise ValueError(f"unknown sort_by {sort_by!r}; allowed: {', '.join(SORT_FIELDS)} (prefix - for descending)")
    return field, descending


def row_from_technicals(t: InstrumentTechnicals, owners: List[str], instrument_type: Optional[str]) -> Dict[str, Any]:
    """The compact per-instrument summary a screen row carries."""

    ma, rng, rs = t.moving_averages, t.range_52w, t.relative_strength
    return {
        "ticker": t.ticker,
        "name": t.name,
        "owners": owners,
        "instrument_type": instrument_type,
        "price": t.price,
        "price_currency": t.price_currency,
        "as_of": t.as_of,
        "trend": ma.trend,
        "vs_sma_50": ma.vs_sma_50,
        "vs_sma_200": ma.vs_sma_200,
        "cross_state": ma.cross_state,
        "last_cross": ma.last_cross,
        "last_cross_date": ma.last_cross_date,
        "rsi": t.rsi.value,
        "rsi_zone": t.rsi.zone,
        "macd_last_crossover": t.macd.last_crossover,
        "macd_last_crossover_date": t.macd.last_crossover_date,
        "percent_b": t.bollinger.percent_b,
        "range_position": rng.position,
        "from_high": rng.from_high,
        **{f"return_{label}": t.returns.get(label) for label in ("1m", "3m", "6m", "1y")},
        "return_basis": t.return_basis,
        "benchmark": rs.benchmark.ticker,
        "benchmark_source": rs.benchmark.source,
        "asset_class": rs.benchmark.asset_class,
        "excess_3m": rs.excess_3m,
        "excess_1y": rs.excess_1y,
        "benchmark_return_basis": rs.benchmark_return_basis,
        "price_stale": t.data_quality.price_stale,
        "warnings": list(t.data_quality.warnings),
    }


def matches(row: Dict[str, Any], filters: Dict[str, Any]) -> bool:
    """True when ``row`` meets every filter; a missing reading never matches a filter on it."""

    for name, wanted in filters.items():
        if name in ENUM_FILTERS:
            if row.get(name) != wanted:
                return False
        elif name in BOOLEAN_FILTERS:
            vs = row.get("vs_sma_200")
            if vs is None:
                return False
            side = vs < 0 if name == "below_sma_200" else vs > 0
            if side != wanted:
                return False
        else:
            field, side = NUMERIC_FILTERS[name]
            value = row.get(field)
            if value is None:
                return False
            if side == "min" and value < wanted:
                return False
            if side == "max" and value > wanted:
                return False
    return True


def _caching_loader(loader: PriceLoader) -> PriceLoader:
    """Load each series once per screen: most holdings share a handful of benchmarks."""

    cache: Dict[tuple, pd.Series] = {}

    def load(ticker: str, days: int) -> pd.Series:
        key = (ticker, days)
        if key not in cache:
            cache[key] = loader(ticker, days)
        return cache[key]

    return load


def _caching_dividends(loader: Optional[DividendLoader]) -> DividendLoader:
    """Read each instrument's dividends once per screen (``None``, "no history", is cached too)."""

    source = loader or stored_dividends
    cache: Dict[tuple, Optional[pd.Series]] = {}

    def load(symbol: str, exchange: str) -> Optional[pd.Series]:
        key = (symbol, exchange)
        if key not in cache:
            cache[key] = source(symbol, exchange)
        return cache[key]

    return load


def portfolio_technicals_screen(
    portfolios: Iterable[Dict[str, Any]],
    *,
    owners: Optional[List[str]] = None,
    filters: Optional[Dict[str, Any]] = None,
    sort_by: Optional[str] = None,
    limit: Optional[int] = None,
    technicals: TechnicalsFn = instrument_technicals,
    load_prices: PriceLoader = default_price_loader,
    load_meta: MetaLoader = get_instrument_meta,
    today: Optional[date] = None,
    load_dividends: Optional[DividendLoader] = None,
) -> Dict[str, Any]:
    """Screen every held instrument in ``portfolios`` (``list_portfolios()`` output) on its technicals.

    Returns ``{owners, filters, sort_by, counts, results, filtered_out, no_data,
    failed, truncated, note}``; see the ``screen_portfolio_technicals`` MCP tool
    for the field meanings.
    """

    resolved = resolve_filters(filters)
    sort_field, descending = parse_sort(sort_by)
    if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit < 1):
        raise ValueError("limit must be a positive integer")
    portfolios = list(portfolios)
    held = held_tickers_by_owner(portfolios, owners)
    if owners is None:
        screened_owners = sorted({o for names in held.values() for o in names})
    else:
        named = [str(p["owner"]) for p in portfolios if isinstance(p, dict) and p.get("owner")]
        known = {name.casefold(): name.strip() for name in named}
        screened_owners = sorted({known[o.casefold()] for o in owners})

    loader = _caching_loader(load_prices)
    dividends = _caching_dividends(load_dividends)
    rows: List[Dict[str, Any]] = []
    no_data: List[Dict[str, Any]] = []
    failed: List[Dict[str, Any]] = []
    for ticker, holders in held.items():
        meta = load_meta(ticker) or {}
        instrument_type = _meta_str(meta, "instrument_type", "instrumentType")
        try:
            result = technicals(ticker, load_prices=loader, meta=meta, today=today, load_dividends=dividends)
        except Exception as exc:  # one bad ticker does not fail the screen
            failed.append({"ticker": ticker, "owners": holders, "error": failure_reason(exc)})
            continue
        if result.price is None:
            no_data.append({"ticker": ticker, "owners": holders, "instrument_type": instrument_type})
            continue
        rows.append(row_from_technicals(result, holders, instrument_type))

    results = [row for row in rows if matches(row, resolved)]
    filtered_out = [row["ticker"] for row in rows if not matches(row, resolved)]
    if sort_field:
        present = [r for r in results if r.get(sort_field) is not None]
        missing = [r for r in results if r.get(sort_field) is None]
        present.sort(key=lambda r: r[sort_field], reverse=descending)
        results = present + missing  # rows without the reading go last either way
    truncated = limit is not None and len(results) > limit
    if truncated:
        results = results[:limit]

    def count(field: str, value: Any) -> int:
        return sum(1 for row in rows if row.get(field) == value)

    return {
        "owners": screened_owners,
        "filters": resolved,
        "sort_by": sort_by or None,
        "counts": {
            "held": len(held),
            "screened": len(rows),
            "matched": len(rows) - len(filtered_out),
            "uptrend": count("trend", "uptrend"),
            "downtrend": count("trend", "downtrend"),
            "mixed": count("trend", "mixed"),
            "below_sma_200": sum(1 for row in rows if (row.get("vs_sma_200") or 0) < 0),
            "oversold": count("rsi_zone", "oversold"),
            "overbought": count("rsi_zone", "overbought"),
            "near_52w_high": sum(1 for row in rows if (row.get("range_position") or 0) >= 0.95),
            "near_52w_low": sum(
                1 for row in rows if row.get("range_position") is not None and row["range_position"] <= 0.05
            ),
            "no_data": len(no_data),
            "failed": len(failed),
        },
        "results": results,
        "filtered_out": filtered_out,
        "no_data": no_data,
        "failed": failed,
        "truncated": truncated,
        "note": NOTE,
    }
