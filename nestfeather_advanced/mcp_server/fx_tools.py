"""MCP ``get_fx_history`` tool: stored daily FX rates to GBP (leonarduk/NestFeather#408).

Reads the backend's canonical FX store through ``backend.timeseries.cache.load_fx_history``
(leonarduk/NestFeather#9322), which never touches the network. That store, not the older
``timeseries/meta/{CCY}GBP_FX.parquet`` series, is the one source of FX history here.

Direction is always explicit: ``gbp_per_unit`` is how many GBP one unit of the currency
buys (EUR 0.86 means 1 EUR = 0.86 GBP). The inverse is only returned on request, under
its own ``units_per_gbp`` key. GBP itself is the base currency: it has no stored series,
so it is answered with a constant ``gbp_per_unit_constant`` of 1.0 and no rows.
"""

from __future__ import annotations

import datetime as dt
import re
from typing import Any, Dict, List, Optional

from backend.timeseries.cache import load_fx_history
from mcp.server.mcpserver.exceptions import ToolError

DEFAULT_MAX_ROWS = 2000
MAX_ROWS_LIMIT = 10000
MAX_CURRENCIES = 10
RATE_DECIMALS = 6
_CODE_RE = re.compile(r"[A-Z]{3}")


def _parse_date(name: str, value: Optional[str]) -> Optional[dt.date]:
    if value is None or not value.strip():
        return None
    try:
        return dt.date.fromisoformat(value.strip())
    except ValueError:
        raise ToolError(f"{name} must be an ISO date (YYYY-MM-DD), got: {value!r}") from None


def _normalise_codes(currencies: List[str]) -> List[str]:
    """Upper-cased, de-duplicated ISO-4217-style codes in request order; anything else is a ToolError."""
    if not currencies:
        raise ToolError("currencies must list at least one ISO 4217 code, e.g. ['USD', 'EUR'].")
    codes: List[str] = []
    bad = []
    for raw in currencies:
        code = raw.strip().upper() if isinstance(raw, str) else ""
        if not _CODE_RE.fullmatch(code):
            bad.append(raw)
        elif code not in codes:
            codes.append(code)
    if bad:
        raise ToolError(f"currencies must be 3-letter ISO 4217 codes (e.g. 'USD'), got: {bad!r}")
    if len(codes) > MAX_CURRENCIES:
        raise ToolError(f"at most {MAX_CURRENCIES} currencies per call, got {len(codes)}.")
    return codes


def _gbp_entry() -> Dict[str, Any]:
    return {
        "currency": "GBP",
        "gbp_per_unit_constant": 1.0,
        "gbp_per_unit": [],
        "first_date": None,
        "last_date": None,
        "rows": 0,
        "total_rows": 0,
        "truncated": False,
        "note": "GBP is the base currency: 1 GBP = 1 GBP on every date, so no series is stored or returned.",
    }


def _valid_rows(frame: Any) -> Any:
    """Drop rows with no date or no usable rate: NaN would not serialise as JSON and 0 has no inverse."""
    frame = frame.dropna(subset=["Date", "Rate"])
    return frame[frame["Rate"] > 0]


def _currency_entry(code: str, frame: Any, max_rows: int, include_inverse: bool) -> Dict[str, Any]:
    """One currency's rows (oldest first); when over ``max_rows`` the most recent ``max_rows`` are kept."""
    frame = frame.sort_values("Date")
    total = len(frame)
    kept = frame.tail(max_rows)
    rows = []
    for day, rate in zip(kept["Date"], kept["Rate"]):
        # The store holds float32 values: round off the noise (BoE publishes 4 dp).
        row: Dict[str, Any] = {"date": day.date().isoformat(), "rate": round(float(rate), RATE_DECIMALS)}
        if include_inverse:
            row["units_per_gbp"] = round(1.0 / float(rate), RATE_DECIMALS)
        rows.append(row)
    entry: Dict[str, Any] = {
        "currency": code,
        "gbp_per_unit": rows,
        "first_date": rows[0]["date"],
        "last_date": rows[-1]["date"],
        "rows": len(rows),
        "total_rows": total,
        "truncated": total > len(rows),
    }
    if entry["truncated"]:
        entry["note"] = (
            f"Only the latest {len(rows)} of {total} rows are returned; "
            "narrow start_date/end_date or raise max_rows for earlier dates."
        )
    return entry


def get_fx_history(
    currencies: List[str],
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    max_rows: int = DEFAULT_MAX_ROWS,
    include_inverse: bool = False,
) -> Dict[str, Any]:
    """Stored daily FX rates to GBP for each currency, e.g. to convert USD/EUR/CAD values or proxies.

    ``currencies`` are ISO 4217 codes (``["USD", "EUR", "CAD"]``; case-insensitive,
    duplicates ignored, at most 10). ``start_date``/``end_date`` are inclusive
    ``YYYY-MM-DD`` bounds (default: all stored history, from 2007 for USD/EUR/CAD).
    Read-only: the backend's canonical FX store, never a live fetch.

    Returns ``{currencies, missing, direction}``. Each ``currencies`` entry is
    ``{currency, gbp_per_unit: [{date, rate}], first_date, last_date, rows,
    total_rows, truncated}`` with rows oldest first. ``rate`` is **GBP per 1 unit**
    of the currency (EUR rate 0.86 means 1 EUR = 0.86 GBP; to convert to GBP,
    multiply). Rates are rounded to 6 dp. ``include_inverse=true`` adds
    ``units_per_gbp`` (= 1 / rate) to each row. ``max_rows`` (default 2000, max 10000) caps rows per currency;
    when ``truncated`` only the most recent rows are kept. GBP returns
    ``gbp_per_unit_constant`` 1.0 and no rows. Codes with no stored data in the
    range are listed in ``missing``. Bad codes or dates are an error.
    """

    codes = _normalise_codes(currencies)
    start = _parse_date("start_date", start_date)
    end = _parse_date("end_date", end_date)
    if start and end and start > end:
        raise ToolError(f"start_date {start} is after end_date {end}.")
    if isinstance(max_rows, bool) or not isinstance(max_rows, int) or not 1 <= max_rows <= MAX_ROWS_LIMIT:
        raise ToolError(f"max_rows must be between 1 and {MAX_ROWS_LIMIT}, got {max_rows}.")

    results: List[Dict[str, Any]] = []
    missing: List[str] = []
    for code in codes:
        if code == "GBP":
            results.append(_gbp_entry())
            continue
        frame = _valid_rows(load_fx_history(code, start, end))
        if frame.empty:
            missing.append(code)
            continue
        results.append(_currency_entry(code, frame, max_rows, include_inverse))
    return {
        "currencies": results,
        "missing": missing,
        "direction": "rate = GBP per 1 unit of currency (multiply a foreign amount by rate to get GBP)",
    }


def register_fx_tools(server: Any) -> None:
    """Register ``get_fx_history`` on ``server``."""

    server.tool()(get_fx_history)
