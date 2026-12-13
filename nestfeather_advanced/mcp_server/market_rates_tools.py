"""MCP tool for UK market rates: Bank Rate and nominal par gilt yields (#409).

The values are Bank of England IADB series stored in the data root by the
nestfeather backend (``backend.timeseries.boe_rates``, leonarduk/NestFeather#9322).
The tool only reads the stored files through the backend loaders, so a call
never fetches from the Bank of England. Like every tool it is on by default and
can be switched off one by one in the admin config, or with the rest of the
``market`` toolset (see ``tool_switches``).
"""

from __future__ import annotations

import datetime as dt
import functools
import math
from typing import Any, Callable, Dict, List, Optional, TypeVar, Union

import pandas as pd
from backend.timeseries.boe_rates import BOE_SERIES, BOE_SOURCE, BOE_UNITS, load_boe_rates, load_boe_series
from mcp.server.mcpserver.exceptions import ToolError

DEFAULT_LOOKBACK_DAYS = 365
MAX_ROWS = 1000

_F = TypeVar("_F", bound=Callable[..., Any])


def _friendly_name(code: str) -> str:
    """``bank_rate`` for the series without a tenor, ``gilt_<n>y`` for a par yield of tenor n years."""
    tenor = BOE_SERIES[code].tenor_years
    return "bank_rate" if tenor is None else f"gilt_{tenor}y"


def series_names() -> Dict[str, str]:
    """Friendly name -> BoE code, derived from the backend's ``BOE_SERIES`` registry."""
    return {_friendly_name(code): code for code in BOE_SERIES}


def _tool_errors(func: _F) -> _F:
    """Re-raise bad input as ``ToolError`` so the message reaches the client."""

    @functools.wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return func(*args, **kwargs)
        except ValueError as exc:
            raise ToolError(f"{func.__name__} failed: {exc}") from exc

    return wrapper  # type: ignore[return-value]


def _resolve_codes(series: Union[str, List[str], None]) -> List[str]:
    """BoE codes for ``series`` (friendly names or codes, any case), in request order; all when omitted."""
    if series is None:
        return list(BOE_SERIES)
    if isinstance(series, str):
        series = [series]
    if not isinstance(series, list) or not all(isinstance(s, str) for s in series):
        raise ValueError("series must be an array of strings")
    names = series_names()
    codes: List[str] = []
    for raw in series:
        key = raw.strip()
        code = names.get(key.lower()) or (key.upper() if key.upper() in BOE_SERIES else None)
        if code is None:
            allowed = ", ".join([*names, *BOE_SERIES])
            raise ValueError(f"unknown series {raw!r}; allowed: {allowed}")
        if code not in codes:
            codes.append(code)
    if not codes:
        raise ValueError("series must contain at least one series name or code")
    return codes


def _parse_date(value: Optional[str], field: str) -> Optional[dt.date]:
    if value is None or not str(value).strip():
        return None
    try:
        return dt.date.fromisoformat(str(value).strip())
    except ValueError:
        raise ValueError(f"{field} must be an ISO date (YYYY-MM-DD), got {value!r}") from None


def _today() -> dt.date:
    return dt.date.today()


def _date_range(start_date: Optional[str], end_date: Optional[str]) -> tuple[dt.date, dt.date]:
    end = _parse_date(end_date, "end_date") or _today()
    start = _parse_date(start_date, "start_date") or end - dt.timedelta(days=DEFAULT_LOOKBACK_DAYS)
    if start > end:
        raise ValueError(f"start_date {start.isoformat()} is after end_date {end.isoformat()}")
    return start, end


def _value(raw: Any) -> Optional[float]:
    """A stored value as a float, or None (never 0) where the series did not publish."""
    if raw is None or (isinstance(raw, float) and math.isnan(raw)) or pd.isna(raw):
        return None
    return float(raw)


def _latest(code: str, end: dt.date) -> Dict[str, Any]:
    """The series' most recent stored value on or before ``end`` (it may predate the requested window)."""
    frame = load_boe_series(code, None, end)
    if frame.empty:
        return {"value": None, "date": None, "code": code, "units": BOE_UNITS, "source": BOE_SOURCE}
    row = frame.iloc[-1]
    return {
        "value": _value(row["Value"]),
        "date": pd.Timestamp(row["Date"]).date().isoformat(),
        "code": code,
        "units": str(row.get("Units") or BOE_UNITS),
        "source": str(row.get("Source") or BOE_SOURCE),
    }


def _rows(codes: List[str], start: dt.date, end: dt.date) -> List[Dict[str, Any]]:
    wide = load_boe_rates(codes, start, end)
    return [
        {
            "date": pd.Timestamp(record["Date"]).date().isoformat(),
            **{_friendly_name(code): _value(record.get(code)) for code in codes},
        }
        for record in wide.to_dict("records")
    ]


def _series_info(code: str) -> Dict[str, Any]:
    entry = BOE_SERIES[code]
    return {
        "code": code,
        "description": entry.name,
        "tenor_years": entry.tenor_years,
        "units": BOE_UNITS,
        "source": BOE_SOURCE,
    }


@_tool_errors
def get_market_rates(
    series: Optional[List[str]] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
) -> Dict[str, Any]:
    """UK Bank Rate and nominal par gilt yields (percent) from stored Bank of England series.

    Use it for cash vs money-market vs gilt comparisons, the current Bank Rate,
    or rate history (daily from June 2007) for cash-return or gilt modelling.
    Values are read from series the app stores; a call never fetches from the
    Bank of England, so the newest value may be a day or two old (``latest``
    gives each series' date). For instrument prices use get_instrument.

    ``series`` is a list of names: ``bank_rate`` (Official Bank Rate, IUDBEDR),
    ``gilt_5y`` (IUDSNPY), ``gilt_10y`` (IUDMNPY), ``gilt_20y`` (IUDLNPY); the
    BoE codes themselves are accepted too. Default: all four.
    ``start_date``/``end_date`` are ISO dates (``YYYY-MM-DD``); ``end_date``
    defaults to today and ``start_date`` to 365 days before ``end_date``.
    Unknown series or malformed dates are errors.

    Returns ``{units, source, start_date, end_date, series, latest, rows,
    total_count, returned, truncated, no_data}``. ``units`` is ``percent``
    (3.75 = 3.75% a year) and ``source`` the Bank of England IADB. ``series``
    maps each requested name to ``{code, description, tenor_years, units,
    source}``. ``latest`` maps each name to ``{value, date, code, units,
    source}``: its most recent value on or before ``end_date``, even if older
    than ``start_date``. ``rows`` are ``{date, <name>: value, ...}`` oldest
    first, one per day any requested series published; a series with no value
    that day (gilt yields often lag Bank Rate by a day) is null, never 0. At
    most 1000 rows are returned, the most recent ones (still oldest first);
    ``truncated`` is true when ``total_count`` is larger, so narrow the dates
    for earlier rows. ``no_data`` lists requested names with nothing stored in
    the window.
    """

    codes = _resolve_codes(series)
    start, end = _date_range(start_date, end_date)
    rows = _rows(codes, start, end)
    names = [_friendly_name(code) for code in codes]
    return {
        "units": BOE_UNITS,
        "source": BOE_SOURCE,
        "start_date": start.isoformat(),
        "end_date": end.isoformat(),
        "series": {_friendly_name(code): _series_info(code) for code in codes},
        "latest": {_friendly_name(code): _latest(code, end) for code in codes},
        # Keep the most recent rows, as get_fx_history does: a long window's
        # useful end is usually the present, not its start.
        "rows": rows[-MAX_ROWS:],
        "total_count": len(rows),
        "returned": min(len(rows), MAX_ROWS),
        "truncated": len(rows) > MAX_ROWS,
        "no_data": [name for name in names if all(row[name] is None for row in rows)],
    }


def register_market_rates_tools(server: Any) -> None:
    """Register ``get_market_rates`` on ``server``."""

    server.tool()(get_market_rates)
