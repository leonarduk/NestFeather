"""Optional extra per-row fields for ``get_instrument``'s timeseries (open/high/low/volume/source).

``backend.common.instrument_api.timeseries_for_ticker`` only emits ``{date, close,
close_gbp}`` per row. The cached frame behind it also holds Open/High/Low/Volume and
the Source each bar came from, which data diagnostics need (e.g. spotting a flat,
zero-volume Yahoo bar, leonarduk/NestFeather#9294). Rather than reimplementing
``timeseries_for_ticker`` -- whose default output must stay exactly as it is -- the
caller builds the default payload first and :func:`add_fields` annotates its rows
from the same cached range.

Only rows already in the payload are annotated, so a row the read-time spike guard
(``backend/timeseries/outlier_guard.py``) dropped stays dropped.

Units: ``open``/``high``/``low`` get the same curated pence correction
(``get_scaling_override``) that ``timeseries_for_ticker`` applies to ``close``, so
they are on the same basis as ``close`` -- the listing currency reported in
``price_currency``, not GBP. Only ``close`` has a GBP conversion (``close_gbp``).
``volume`` is the provider's traded-units count, unscaled.
"""

from __future__ import annotations

import datetime as dt
from collections import defaultdict, deque
from typing import Any, Deque, Dict, List, Optional, Sequence, Tuple

import pandas as pd
from backend.common import instrument_api
from backend.common.numeric_utils import is_nan
from backend.timeseries.cache import instrument_currency, load_meta_timeseries_range
from backend.utils.timeseries_helpers import get_scaling_override
from mcp.server.mcpserver.exceptions import ToolError

TIMESERIES_FIELDS = ("ohlcv", "source")
_OHLC = (("open", "Open"), ("high", "High"), ("low", "Low"))
# Upper-cased sterling codes ("GBp"/"GBX" mean pence): once the 0.01 pence
# correction is applied the values are in pounds whichever one metadata says.
_STERLING_CODES = {"GBX", "GBP"}


def normalise_fields(fields: Optional[List[str]]) -> List[str]:
    """The requested extra fields in canonical order; None or ``[]`` means none.

    An unknown entry raises ToolError so a typo cannot look like "no such data".
    """
    if not fields:
        return []
    if not isinstance(fields, list):
        raise ToolError(f"fields must be a list drawn from {list(TIMESERIES_FIELDS)}, got: {fields!r}")
    bad = [f for f in fields if not isinstance(f, str) or f.strip().lower() not in TIMESERIES_FIELDS]
    if bad:
        raise ToolError(f"fields must be a list drawn from {list(TIMESERIES_FIELDS)}, got unknown: {bad!r}")
    wanted = {f.strip().lower() for f in fields}
    return [f for f in TIMESERIES_FIELDS if f in wanted]


def resolve_series(ticker: str) -> Optional[Tuple[str, str]]:
    """``(symbol, exchange)`` of the cached series ``timeseries_for_ticker`` reads for ``ticker``.

    Uses the backend's own resolver so both always pick the same series (a bare
    symbol is looked up in the latest prices / exchange map; ``BP.`` maps to
    ``("BP", "L")``). None when the ticker does not resolve.
    """
    # Private backend helper, used deliberately: a second resolver here could
    # silently pick a different file than the one the close prices came from.
    return instrument_api._resolve_full_ticker(ticker, instrument_api._LATEST_PRICES)


def _price_currency(symbol: str, exchange: str, scale: float) -> str:
    currency = (instrument_currency(symbol, exchange) or "").strip()
    if scale == 0.01 and currency.upper() in _STERLING_CODES:
        return "GBP"
    return currency


def _number(value: Any, scale: float = 1.0) -> Optional[float]:
    if value is None or is_nan(value):
        return None
    try:
        return float(value) * scale
    except (TypeError, ValueError):
        return None


def _volume(value: Any) -> Optional[float]:
    number = _number(value)
    if number is not None and number.is_integer():
        return int(number)
    return number


def _source(value: Any) -> Optional[str]:
    if value is None or (not isinstance(value, str) and is_nan(value)):
        return None
    text = str(value).strip()
    return text or None


def _frame_rows_by_date(frame: pd.DataFrame) -> Dict[str, Deque[Dict[str, Any]]]:
    """Frame rows keyed by ISO date, in frame order (a date can repeat in the cache)."""
    by_date: Dict[str, Deque[Dict[str, Any]]] = defaultdict(deque)
    if frame is None or frame.empty or "Date" not in frame.columns:
        return by_date
    dates = pd.to_datetime(frame["Date"], errors="coerce")
    for when, (_, row) in zip(dates, frame.iterrows()):
        if pd.isna(when):
            continue
        by_date[when.date().isoformat()].append(row.to_dict())
    return by_date


def _extra(raw: Optional[Dict[str, Any]], fields: Sequence[str], scale: float) -> Dict[str, Any]:
    raw = raw or {}
    extra: Dict[str, Any] = {}
    if "ohlcv" in fields:
        for key, column in _OHLC:
            extra[key] = _number(raw.get(column), scale)
        extra["volume"] = _volume(raw.get("Volume"))
    if "source" in fields:
        extra["source"] = _source(raw.get("Source"))
    return extra


def add_fields(ticker: str, timeseries: Dict[str, Any], fields: Sequence[str]) -> Dict[str, Any]:
    """``timeseries`` with ``fields`` added to every ``prices``/``mini`` row, plus ``price_currency``.

    ``timeseries`` is ``timeseries_for_ticker``'s payload and is not mutated. A row
    with no matching cached bar gets null fields rather than being dropped.
    """
    prices: List[Dict[str, Any]] = list(timeseries.get("prices") or [])
    resolved = resolve_series(ticker) if prices else None
    if not fields or not resolved:
        return timeseries
    symbol, exchange = resolved
    first = dt.date.fromisoformat(prices[0]["date"])
    last = dt.date.fromisoformat(prices[-1]["date"])
    # The same guarded, LRU-cached range read timeseries_for_ticker made.
    frame = load_meta_timeseries_range(symbol, exchange, start_date=first, end_date=last)
    by_date = _frame_rows_by_date(frame)
    scale = get_scaling_override(symbol, exchange, None)
    enriched = []
    for row in prices:
        queue = by_date.get(row["date"])
        raw = queue.popleft() if queue else None
        enriched.append({**row, **_extra(raw, fields, scale)})
    # Each mini window is the tail of prices; keep each window's length as given.
    mini = {key: enriched[max(0, len(enriched) - len(rows)) :] for key, rows in (timeseries.get("mini") or {}).items()}
    return {
        **timeseries,
        "prices": enriched,
        "mini": mini,
        "price_currency": _price_currency(symbol, exchange, scale),
    }
