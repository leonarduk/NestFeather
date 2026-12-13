"""``get_data_coverage``: which dates each cached price series covers (#407).

For each series it reports the first and last date, the row count and the largest
gap between consecutive dates, e.g. to check which holdings have history back to
2008 before a stress test. It reads only the ``Date`` column of each cached parquet
file (``pd.read_parquet(path, columns=["Date"])``), never the full frame, never
fetches and never writes.

The counts describe the cached file as stored, i.e. before the read-time spike
guard (``backend/timeseries/outlier_guard.py``) drops the odd bad bar, so ``rows``
can exceed what ``get_instrument`` returns by those dropped bars.

A ticker with no cached series is reported under ``missing`` and a file that fails
to read under ``unreadable``; neither fails the call.
"""

from __future__ import annotations

import datetime as dt
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd
from backend.common.portfolio_loader import list_portfolios
from backend.timeseries.cache import (
    has_cached_meta_timeseries,
    list_cached_meta_tickers,
    meta_timeseries_cache_path,
)
from mcp.server.mcpserver.exceptions import ToolError

from nestfeather_advanced.mcp_server.freshness import held_tickers_from_portfolios
from nestfeather_advanced.mcp_server.timeseries_fields import resolve_series

MAX_COVERAGE_TICKERS = 500


def series_coverage(dates: pd.Series) -> Optional[Dict[str, Any]]:
    """First/last date, row count and largest calendar-day gap of ``dates``; None if none parse."""
    parsed = pd.to_datetime(dates, errors="coerce").dropna()
    if parsed.empty:
        return None
    days = sorted({stamp.date() for stamp in parsed})
    coverage: Dict[str, Any] = {
        "first_date": days[0].isoformat(),
        "last_date": days[-1].isoformat(),
        "rows": int(len(parsed)),
        "largest_gap_days": 0,
        "largest_gap_from": None,
        "largest_gap_to": None,
    }
    for before, after in zip(days, days[1:]):
        gap = (after - before).days
        if gap > coverage["largest_gap_days"]:
            coverage.update(largest_gap_days=gap, largest_gap_from=before.isoformat(), largest_gap_to=after.isoformat())
    return coverage


def _read_dates(symbol: str, exchange: str) -> pd.Series:
    frame = pd.read_parquet(meta_timeseries_cache_path(symbol, exchange), columns=["Date"])
    return frame["Date"]


def stored_span(ticker: str) -> Optional[Tuple[dt.date, dt.date]]:
    """First and last date of the cached series ``timeseries_for_ticker`` reads for ``ticker``; None if none."""
    series = resolve_series(ticker)
    if series is None or not has_cached_meta_timeseries(*series):
        return None
    coverage = series_coverage(_read_dates(*series))
    if coverage is None:
        return None
    return dt.date.fromisoformat(coverage["first_date"]), dt.date.fromisoformat(coverage["last_date"])


def _owner_tickers(owner: str) -> List[str]:
    wanted = owner.strip().lower()
    portfolios = [p for p in list_portfolios() if str(p.get("owner") or "").lower() == wanted]
    if not portfolios:
        raise ToolError(f"get_data_coverage: unknown owner {owner!r}; owner slugs come from list_owners.")
    return sorted(held_tickers_from_portfolios(portfolios))


def _requested(tickers: Optional[List[str]], owner: Optional[str]) -> List[Tuple[str, Optional[Tuple[str, str]]]]:
    """``(label, (symbol, exchange) or None)`` per requested series, de-duplicated in request order."""
    if tickers is not None and not (isinstance(tickers, list) and all(isinstance(t, str) for t in tickers)):
        raise ToolError(f"tickers must be a list of ticker strings, got: {tickers!r}")
    owner = (owner or "").strip() or None
    if tickers is None and owner is None:
        return [(f"{sym}.{ex}", (sym, ex)) for sym, ex in list_cached_meta_tickers()]
    labels = [t.strip() for t in tickers or [] if t.strip()]
    # An empty list with an owner means "just the owner's holdings"; alone it names nothing.
    if not labels and owner is None:
        raise ToolError(f"tickers must name at least one ticker (or pass owner), got: {tickers!r}")
    if owner:
        labels += _owner_tickers(owner)
    # Case-insensitive de-duplication; the first spelling is the one reported.
    first_spelling: Dict[str, str] = {}
    for label in labels:
        first_spelling.setdefault(label.upper(), label)
    unique = list(first_spelling.values())
    if len(unique) > MAX_COVERAGE_TICKERS:
        raise ToolError(f"get_data_coverage takes at most {MAX_COVERAGE_TICKERS} tickers, got {len(unique)}.")
    return [(label, resolve_series(label)) for label in unique]


def _cover_one(label: str, series: Optional[Tuple[str, str]], report: Dict[str, List[Dict[str, Any]]]) -> None:
    if series is None:
        report["missing"].append({"ticker": label, "reason": "ticker does not resolve to a SYMBOL.EXCHANGE series"})
        return
    symbol, exchange = series
    if not has_cached_meta_timeseries(symbol, exchange):
        report["missing"].append({"ticker": label, "reason": "no cached series"})
        return
    try:
        coverage = series_coverage(_read_dates(symbol, exchange))
    except Exception as exc:  # noqa: BLE001 - reported per series, like get_data_freshness
        report["unreadable"].append({"ticker": label, "error": f"{type(exc).__name__}: {exc}"})
        return
    if coverage is None:
        report["missing"].append({"ticker": label, "reason": "cached series has no dated rows"})
        return
    report["series"].append({"ticker": label, **coverage})


def get_data_coverage(tickers: Optional[List[str]] = None, owner: Optional[str] = None) -> Dict[str, Any]:
    """Date coverage of cached daily price series: first/last date, row count, largest gap.

    Use it to check how far back history goes (e.g. "which holdings have data
    since 2008?") or to find holes; for series that stopped updating use
    get_data_freshness, for the prices themselves get_instrument. Read-only;
    reads only the date column of each cached file and never fetches.

    Pass ``tickers`` (e.g. ``["VHYL.L"]``), ``owner`` (from list_owners: covers
    that owner's current holdings) or both (an empty ``tickers`` with ``owner``
    is owner only); with neither, every cached series (including benchmark and
    FX series) is covered.

    Returns ``{count, series, missing, unreadable}``. Each ``series`` entry is
    ``{ticker, first_date, last_date, rows, largest_gap_days,
    largest_gap_from, largest_gap_to}``; gaps are calendar days between
    consecutive dated rows, so 3 is an ordinary weekend. Counts are of the stored
    file, before the read-time bad-bar filter. ``missing`` lists ``{ticker,
    reason}`` for tickers with no cached series, ``unreadable`` ``{ticker,
    error}`` for files that failed to read. ``count`` is ``len(series)``.
    """

    try:
        requested = _requested(tickers, owner)
    # Listing the cache or loading the owner's accounts failed: under mcp 2.x only
    # a ToolError's message reaches the client.
    except (FileNotFoundError, ValueError, RuntimeError) as exc:
        raise ToolError(f"get_data_coverage failed: {exc}") from exc
    report: Dict[str, List[Dict[str, Any]]] = {"series": [], "missing": [], "unreadable": []}
    for label, series in requested:
        _cover_one(label, series, report)
    return {"count": len(report["series"]), **report}


def register_coverage_tools(server: Any) -> None:
    """Register ``get_data_coverage`` on ``server``."""

    server.tool()(get_data_coverage)
