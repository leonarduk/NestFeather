"""MCP tool for corporate credit spreads: Moody's Baa/Aaa minus 10y Treasury and ICE BofA OAS (#687).

The values are FRED series stored in the data root by the nestfeather backend
(``backend.timeseries.fred_series``, leonarduk/NestFeather#10602). The tool only
reads the stored files through the backend loaders, so a call never fetches
from FRED. Like every tool it is on by default and can be switched off one by
one in the admin config, or with the rest of the ``market`` toolset (see
``tool_switches``).

Licensing: the Moody's and ICE series on FRED are copyrighted by those
providers (ICE's for personal, non-commercial use). Check their terms before
offering this tool in a paid tier; its switch turns it off.
"""

from __future__ import annotations

import datetime as dt
import functools
import math
from typing import Any, Callable, Dict, List, Optional, TypeVar, Union

import pandas as pd
from backend.timeseries.fred_series import FRED_SERIES, FRED_SOURCE, FRED_UNITS, load_fred_rates, load_fred_series
from mcp.server.mcpserver.exceptions import ToolError

DEFAULT_LOOKBACK_DAYS = 365
MAX_ROWS = 1000
# Spread changes are measured back to the value on or before these many days earlier.
CHANGE_WINDOWS_DAYS = {"change_13w_pp": 13 * 7, "change_52w_pp": 52 * 7}

# Friendly names for the backend's FRED codes; a code added there without a name here is
# offered under its lower-cased code.
_FRIENDLY_NAMES = {
    "BAA10Y": "baa_10y",
    "AAA10Y": "aaa_10y",
    "BAMLH0A0HYM2": "us_high_yield",
    "BAMLC0A0CM": "us_investment_grade",
    "BAMLHE00EHYIOAS": "euro_high_yield",
}
# FRED only carries about the last three years of the ICE BofA indices.
_SHORT_HISTORY_PREFIX = "BAML"
SHORT_HISTORY_NOTE = (
    "ICE BofA series (us_high_yield, us_investment_grade, euro_high_yield) cover only about the last "
    "3 years on FRED, so their percentile ranks the latest value within that short window, not a full cycle."
)

_F = TypeVar("_F", bound=Callable[..., Any])


def _friendly_name(code: str) -> str:
    return _FRIENDLY_NAMES.get(code, code.lower())


def series_names() -> Dict[str, str]:
    """Friendly name -> FRED code, for every series in the backend's ``FRED_SERIES`` registry."""
    return {_friendly_name(code): code for code in FRED_SERIES}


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
    """FRED codes for ``series`` (friendly names or codes, any case), in request order; all when omitted."""
    if series is None:
        return list(FRED_SERIES)
    if isinstance(series, str):
        series = [series]
    if not isinstance(series, list) or not all(isinstance(s, str) for s in series):
        raise ValueError("series must be an array of strings")
    names = series_names()
    codes: List[str] = []
    for raw in series:
        key = raw.strip()
        code = names.get(key.lower()) or (key.upper() if key.upper() in FRED_SERIES else None)
        if code is None:
            allowed = ", ".join([*names, *FRED_SERIES])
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


def _change_since(history: pd.DataFrame, latest_date: pd.Timestamp, latest_value: float, days: int) -> Optional[float]:
    """Latest value minus the value on or before ``days`` earlier (pp); None when the history is shorter."""
    earlier = history[history["Date"] <= latest_date - pd.Timedelta(days=days)]
    if earlier.empty:
        return None
    return round(latest_value - float(earlier["Value"].iloc[-1]), 4)


def _percentile(history: pd.DataFrame, latest_value: float) -> float:
    """Share of stored days (percent) with a spread at or below the latest one."""
    return round(float((history["Value"] <= latest_value).mean()) * 100.0, 1)


def _latest(code: str, end: dt.date) -> Dict[str, Any]:
    """The series' most recent value on or before ``end``, its changes and its rank in the history to ``end``."""
    history = load_fred_series(code, None, end)
    if history.empty:
        empty = {"value": None, "date": None, **dict.fromkeys(CHANGE_WINDOWS_DAYS), "percentile": None}
        return {**empty, "history_start": None, "code": code, "units": FRED_UNITS, "source": FRED_SOURCE}
    row = history.iloc[-1]
    latest_date = pd.Timestamp(row["Date"])
    latest_value = float(row["Value"])
    return {
        "value": latest_value,
        "date": latest_date.date().isoformat(),
        **{key: _change_since(history, latest_date, latest_value, days) for key, days in CHANGE_WINDOWS_DAYS.items()},
        "percentile": _percentile(history, latest_value),
        "history_start": pd.Timestamp(history["Date"].iloc[0]).date().isoformat(),
        "code": code,
        "units": str(row.get("Units") or FRED_UNITS),
        "source": str(row.get("Source") or FRED_SOURCE),
    }


def _rows(codes: List[str], start: dt.date, end: dt.date) -> List[Dict[str, Any]]:
    wide = load_fred_rates(codes, start, end)
    return [
        {
            "date": pd.Timestamp(record["Date"]).date().isoformat(),
            **{_friendly_name(code): _value(record.get(code)) for code in codes},
        }
        for record in wide.to_dict("records")
    ]


def _series_info(code: str) -> Dict[str, Any]:
    return {"code": code, "description": FRED_SERIES[code].name, "units": FRED_UNITS, "source": FRED_SOURCE}


@_tool_errors
def get_credit_spreads(
    series: Optional[List[str]] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
) -> Dict[str, Any]:
    """Corporate credit spreads (percentage points) from stored FRED series, with context for the latest value.

    Use it for "is credit stress building?": spreads are a default and
    credit-risk signal (the free stand-in for CDS prices), not a measure of
    equity volatility. Values are read from series the app stores; a call
    never fetches from FRED, so the newest value may be a day or two old.
    For Bank Rate and gilt yields use get_market_rates.

    ``series`` is a list of names: ``baa_10y`` (Moody's Baa corporate yield
    minus 10-year Treasury, BAA10Y, daily from 1986), ``aaa_10y`` (Aaa minus
    10-year Treasury, AAA10Y, from 1983), ``us_high_yield`` (ICE BofA US High
    Yield OAS, BAMLH0A0HYM2), ``us_investment_grade`` (ICE BofA US Corporate
    OAS, BAMLC0A0CM), ``euro_high_yield`` (ICE BofA Euro High Yield OAS,
    BAMLHE00EHYIOAS); the FRED codes are accepted too. Default: all five.
    ``start_date``/``end_date`` are ISO dates (``YYYY-MM-DD``); ``end_date``
    defaults to today and ``start_date`` to 365 days before ``end_date``.
    Unknown series or malformed dates are errors.

    Returns ``{units, source, start_date, end_date, series, latest, rows,
    total_count, returned, truncated, no_data, note?}``. ``units`` is
    ``percent``: values are percentage points (1.48 = 1.48pp over
    Treasuries). ``series`` maps each name to ``{code, description, units,
    source}``. ``latest`` maps each name to ``{value, date, change_13w_pp,
    change_52w_pp, percentile, history_start, code, units, source}``: the most
    recent value on or before ``end_date``, its change in pp since the value
    13 and 52 weeks earlier (null when the history is shorter), and
    ``percentile``, the percent of stored days up to ``end_date`` with a spread
    at or below it (low = tight spreads, high = stress), over the history from
    ``history_start``. The ICE series only cover about the last 3 years on
    FRED, so their percentile is short-window; ``note`` says so when one is
    requested. ``rows`` are ``{date, <name>: value, ...}`` oldest first; a
    series with no value that day is null, never 0. At most 1000 rows are
    returned, the most recent ones (still oldest first); ``truncated`` is true
    when ``total_count`` is larger. ``no_data`` lists requested names with
    nothing stored in the window.
    """

    codes = _resolve_codes(series)
    start, end = _date_range(start_date, end_date)
    rows = _rows(codes, start, end)
    names = [_friendly_name(code) for code in codes]
    result: Dict[str, Any] = {
        "units": FRED_UNITS,
        "source": FRED_SOURCE,
        "start_date": start.isoformat(),
        "end_date": end.isoformat(),
        "series": {_friendly_name(code): _series_info(code) for code in codes},
        "latest": {_friendly_name(code): _latest(code, end) for code in codes},
        # Keep the most recent rows, as get_market_rates does.
        "rows": rows[-MAX_ROWS:],
        "total_count": len(rows),
        "returned": min(len(rows), MAX_ROWS),
        "truncated": len(rows) > MAX_ROWS,
        "no_data": [name for name in names if all(row[name] is None for row in rows)],
    }
    if any(code.startswith(_SHORT_HISTORY_PREFIX) for code in codes):
        result["note"] = SHORT_HISTORY_NOTE
    return result


def register_credit_spreads_tools(server: Any) -> None:
    """Register ``get_credit_spreads`` on ``server``."""

    server.tool()(get_credit_spreads)
