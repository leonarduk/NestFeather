"""Data-freshness report: which cached price series have not updated for a while.

Kept free of MCP and cache imports so :func:`build_report` is a pure function that
tests can drive with plain rows. :func:`scan_cache` is the thin adapter that reads
the cached series the same way the backend's ``/data-quality/timeseries`` route does.

Staleness is measured in calendar days. Nothing is silently dropped: every series
lands in exactly one of ``stale``, ``no_data``, ``future_dated`` or ``unreadable``,
or is below the threshold.

Every reported entry carries ``held``: whether the series is a currently held
position (as opposed to a benchmark, FX, constituent or orphaned series). Held
stale series sort first and are counted separately in ``held_stale_count`` so the
few series that matter are not buried under unheld cleanup candidates (#215).
"""

from __future__ import annotations

import datetime as dt
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

DEFAULT_MIN_AGE_DAYS = 7

# (ticker, exchange, last_date, error). ``last_date`` is None when the series has
# no usable date; ``error`` is set (and ``last_date`` None) when it failed to load.
Row = Tuple[str, str, Optional[dt.date], Optional[str]]

# (TICKER, EXCHANGE) in upper case; EXCHANGE is None for a holding recorded
# without an exchange suffix, which then matches that ticker on any exchange.
HeldKey = Tuple[str, Optional[str]]


def parse_held_ticker(value: str) -> Optional[HeldKey]:
    """Split a holding ticker such as ``"AAPL.N"`` into ``("AAPL", "N")``.

    Holdings use ``SYMBOL.EXCHANGE`` while the cache names files
    ``SYMBOL_EXCHANGE.parquet``; splitting on the last dot keeps dotted symbols
    (``"BRK.B.N"`` -> ``("BRK.B", "N")``) intact. A ticker with no dot matches the
    symbol on any exchange. Blank values yield None.
    """
    text = value.strip().upper()
    if not text:
        return None
    symbol, sep, exchange = text.rpartition(".")
    if sep and symbol and exchange:
        return symbol, exchange
    bare = text.strip(".")
    return (bare, None) if bare else None


def held_tickers_from_portfolios(portfolios: Iterable[Dict[str, Any]]) -> Set[str]:
    """Collect the tickers of every non-zero holding in ``list_portfolios()`` output.

    Reads only the already-loaded account dicts (no pricing, no live fetch).
    Only holdings with an explicit positive numeric ``units`` count as held;
    missing, None, non-numeric (including bool/NaN) or <= 0 units are skipped, as are
    malformed entries, rather than failing the freshness report.
    """
    tickers: Set[str] = set()
    for portfolio in portfolios:
        for account in portfolio.get("accounts") or []:
            if not isinstance(account, dict):
                continue
            for holding in account.get("holdings") or []:
                if not isinstance(holding, dict):
                    continue
                ticker = holding.get("ticker")
                units = holding.get("units")
                if not isinstance(ticker, str) or not ticker.strip():
                    continue
                if not isinstance(units, (int, float)) or isinstance(units, bool) or not units > 0:
                    continue
                tickers.add(ticker)
    return tickers


def _held_keys(held_tickers: Iterable[str]) -> Set[HeldKey]:
    keys: Set[HeldKey] = set()
    for value in held_tickers:
        key = parse_held_ticker(value) if isinstance(value, str) else None
        if key is not None:
            keys.add(key)
    return keys


def _is_held(ticker: str, exchange: str, keys: Set[HeldKey]) -> bool:
    symbol = ticker.upper()
    return (symbol, exchange.upper()) in keys or (symbol, None) in keys


def validate_min_age_days(value: Any) -> int:
    """Return ``value`` as a non-negative int, or raise ValueError.

    Accepts ints, whole-number floats (JSON clients may send ``7.0``) and numeric
    strings. Booleans are rejected explicitly since ``bool`` subclasses ``int``.
    """
    message = f"min_age_days must be a non-negative integer, got: {value!r}"
    if isinstance(value, bool):
        raise ValueError(message)
    if isinstance(value, float):
        if not value.is_integer():
            raise ValueError(message)
        value = int(value)
    elif isinstance(value, str):
        try:
            value = int(value.strip())
        except ValueError:
            raise ValueError(message) from None
    if not isinstance(value, int) or value < 0:
        raise ValueError(message)
    return value


def build_report(
    rows: Iterable[Row],
    min_age_days: int,
    as_of: dt.date,
    held_tickers: Optional[Iterable[str]] = None,
) -> Dict[str, Any]:
    """Bucket ``rows`` by age relative to ``as_of``; see the module docstring.

    ``held_tickers`` are holding tickers (``"AAPL.N"`` style, see
    :func:`parse_held_ticker`). When None the held set is unknown: every entry gets
    ``held: False`` and ``held_known`` is False so callers don't read that as
    "nothing is held".
    """
    keys = _held_keys(held_tickers) if held_tickers is not None else set()
    stale: List[Dict[str, Any]] = []
    no_data: List[Dict[str, Any]] = []
    future_dated: List[Dict[str, Any]] = []
    unreadable: List[Dict[str, Any]] = []

    for ticker, exchange, last_date, error in rows:
        entry: Dict[str, Any] = {"ticker": ticker, "exchange": exchange, "held": _is_held(ticker, exchange, keys)}
        if error is not None:
            entry["error"] = error
            unreadable.append(entry)
            continue
        if last_date is None:
            no_data.append(entry)
            continue
        age = (as_of - last_date).days
        if age < 0:
            entry.update(last_date=last_date.isoformat(), days_ahead=-age)
            future_dated.append(entry)
        elif age >= min_age_days:
            entry.update(last_date=last_date.isoformat(), days_since_last_update=age)
            stale.append(entry)

    # Held series first so the ones that matter lead the list; then most stale first.
    stale.sort(key=lambda e: (not e["held"], -e["days_since_last_update"], e["ticker"], e["exchange"]))
    future_dated.sort(key=lambda e: (-e["days_ahead"], e["ticker"], e["exchange"]))
    no_data.sort(key=lambda e: (e["ticker"], e["exchange"]))
    unreadable.sort(key=lambda e: (e["ticker"], e["exchange"]))

    return {
        "as_of": as_of.isoformat(),
        "min_age_days": min_age_days,
        "count": len(stale),
        "held_stale_count": sum(1 for e in stale if e["held"]),
        "held_known": held_tickers is not None,
        "stale": stale,
        "no_data": no_data,
        "future_dated": future_dated,
        "unreadable": unreadable,
    }


def scan_cache() -> List[Row]:
    """Read the latest date of every cached meta timeseries, without any live fetch.

    Uses ``load_cached_meta_timeseries_full``, which never fetches or trims. A file
    that fails to load is returned with its error rather than skipped or raised, so
    one bad parquet file cannot fail (or silently shrink) the whole report.
    """
    # Deferred so importing this module (and unit-testing build_report) does not
    # pull in the backend's cache stack.
    import pandas as pd
    from backend.timeseries.cache import list_cached_meta_tickers, load_cached_meta_timeseries_full

    rows: List[Row] = []
    for ticker, exchange in list_cached_meta_tickers():
        try:
            df = load_cached_meta_timeseries_full(ticker, exchange)
            last_date = None
            if not df.empty and "Date" in df.columns:
                latest = pd.to_datetime(df["Date"], errors="coerce").max()
                last_date = None if pd.isna(latest) else latest.date()
        except Exception as exc:  # noqa: BLE001 - reported per series, see docstring
            rows.append((ticker, exchange, None, f"{type(exc).__name__}: {exc}"))
            continue
        rows.append((ticker, exchange, last_date, None))
    return rows
