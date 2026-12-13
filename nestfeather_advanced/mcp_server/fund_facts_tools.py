"""MCP ``get_fund_facts`` tool: stored, dated bond/fund facts for ETFs and funds (#410).

Duration, yield to maturity, TER, ISIN, index and maturity band come from the
issuer's own pages, not from the market-data providers behind
``get_instrument_fundamentals`` (Yahoo reports none of them for LSE funds). They
are recorded by hand in the instrument metadata (``instruments/<EX>/<SYM>.json``
in nestfeather-data) under ``fund_facts`` and read here; the tool never scrapes.

Schema of ``fund_facts`` (every key optional)::

    "fund_facts": {
      "as_of": "2026-10-01",              # default date for fields without their own
      "source": "https://issuer/page",    # default source URL likewise
      "effective_duration_years": 6.66,   # a bare value inherits as_of/source above
      "weighted_avg_ytm_pct": {"value": 2.95, "as_of": "2026-10-02",
                               "source": "https://...", "note": "Yield to worst"},
      "distribution_yield_pct": ..., "ter_pct": ..., "isin": "IE...",
      "index": "...", "maturity_band": "1-10 years"
    }

Units are in the field names: ``_years`` and ``_pct`` (percent, 6.11 = 6.11%,
unlike the fractions elsewhere). A field that is absent or ``null`` is reported
as ``null``, never 0. Each value is returned with its own ``as_of`` and
``source``; market-driven fields (:data:`MARKET_FIELDS`) older than
:data:`STALE_AFTER_DAYS` are flagged stale but still returned.
"""

from __future__ import annotations

import datetime as dt
import functools
from typing import Any, Callable, Dict, List, Optional, Tuple, TypeVar

from backend.common.instruments import get_instrument_meta
from mcp.server.mcpserver.exceptions import ToolError

from nestfeather_advanced.screener.portfolio_screen import FUND_TYPES
from nestfeather_advanced.screener.valuation import is_closed_end_fund

STALE_AFTER_DAYS = 120

NUMERIC_FIELDS = ("effective_duration_years", "weighted_avg_ytm_pct", "distribution_yield_pct", "ter_pct")
TEXT_FIELDS = ("isin", "index", "maturity_band")
FACT_FIELDS = NUMERIC_FIELDS + TEXT_FIELDS
# Portfolio characteristics that move with the market; only these go stale. TER,
# ISIN, index and maturity band describe the fund itself and change rarely.
MARKET_FIELDS = ("effective_duration_years", "weighted_avg_ytm_pct", "distribution_yield_pct")

METADATA_ISIN_SOURCE = "instrument_metadata"

_F = TypeVar("_F", bound=Callable[..., Any])


def _tool_errors(func: _F) -> _F:
    """Re-raise bad input as ``ToolError`` so its message reaches the client."""

    @functools.wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return func(*args, **kwargs)
        except ValueError as exc:
            raise ToolError(f"{func.__name__} failed: {exc}") from exc

    return wrapper  # type: ignore[return-value]


def _text(value: Any) -> Optional[str]:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _parse_date(value: Any) -> Optional[dt.date]:
    try:
        return dt.date.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None


def _clean_value(field: str, raw: Any) -> Tuple[Any, Optional[str]]:
    """``(value, warning)``: a value of the wrong type becomes ``None`` with a warning, never 0."""

    if raw is None:
        return None, None
    if field in NUMERIC_FIELDS:
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            return None, f"{field}: recorded value {raw!r} is not a number; reported as null"
        return raw, None
    text = _text(raw)
    if text is None:
        return None, f"{field}: recorded value {raw!r} is not text; reported as null"
    return text, None


def _empty_fact() -> Dict[str, Any]:
    return {"value": None, "as_of": None, "source": None, "note": None, "age_days": None, "status": None}


def _fact(field: str, raw: Any, defaults: Dict[str, Any], today: dt.date, warnings: List[str]) -> Dict[str, Any]:
    entry = raw if isinstance(raw, dict) else {"value": raw}
    value, warning = _clean_value(field, entry.get("value"))
    if warning:
        warnings.append(warning)
    if value is None:
        return _empty_fact()
    as_of_raw = entry.get("as_of", defaults.get("as_of"))
    as_of = _parse_date(as_of_raw)
    if as_of_raw is not None and as_of is None:
        warnings.append(f"{field}: as_of {as_of_raw!r} is not an ISO date (YYYY-MM-DD)")
    age_days = (today - as_of).days if as_of else None
    status = None
    if field in MARKET_FIELDS:
        status = "undated" if age_days is None else ("stale" if age_days > STALE_AFTER_DAYS else "current")
    return {
        "value": value,
        "as_of": as_of.isoformat() if as_of else None,
        "source": _text(entry.get("source")) or _text(defaults.get("source")),
        "note": _text(entry.get("note")),
        "age_days": age_days,
        "status": status,
    }


def _metadata_isin(meta: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    isin = _text(meta.get("isin"))
    if isin is None or isin == "-":
        return None
    return {**_empty_fact(), "value": isin, "source": METADATA_ISIN_SOURCE}


def _is_fund(meta: Dict[str, Any]) -> bool:
    recorded = _text(meta.get("instrument_type")) or _text(meta.get("instrumentType"))
    return is_closed_end_fund(meta) or (recorded is not None and recorded.casefold() in FUND_TYPES)


def _note(is_fund: bool, recorded: bool, stale: List[str]) -> str:
    if not recorded:
        if not is_fund:
            return "Not recorded as a fund or ETF; fund facts apply to funds, so every value is null."
        return "No fund facts recorded for this fund yet; every value is null (not 0). Use the issuer's page."
    parts = ["Facts are copied from the issuer's pages and dated; quote each with its as_of and source."]
    if stale:
        parts.append(
            f"{', '.join(stale)} older than {STALE_AFTER_DAYS} days: still shown, but say how old they are "
            "and check the issuer's page for current figures."
        )
    return " ".join(parts)


def fund_facts_report(ticker: str, meta: Dict[str, Any], today: dt.date) -> Dict[str, Any]:
    """The ``get_fund_facts`` reply for ``ticker`` from its instrument ``meta``."""

    raw = meta.get("fund_facts")
    warnings: List[str] = []
    if raw is not None and not isinstance(raw, dict):
        warnings.append("fund_facts is not an object; ignored")
        raw = None
    stored = raw or {}
    defaults = {"as_of": stored.get("as_of"), "source": stored.get("source")}
    facts = {field: _fact(field, stored.get(field), defaults, today, warnings) for field in FACT_FIELDS}
    if facts["isin"]["value"] is None:
        facts["isin"] = _metadata_isin(meta) or facts["isin"]
    stale = [field for field in MARKET_FIELDS if facts[field]["status"] == "stale"]
    is_fund = _is_fund(meta)
    return {
        "ticker": ticker,
        "name": _text(meta.get("name")),
        "instrument_type": _text(meta.get("instrument_type")) or _text(meta.get("instrumentType")),
        "is_fund": is_fund,
        "facts_recorded": bool(stored),
        "facts": facts,
        "missing_fields": [field for field in FACT_FIELDS if facts[field]["value"] is None],
        "stale_fields": stale,
        "stale_after_days": STALE_AFTER_DAYS,
        "warnings": warnings,
        "note": _note(is_fund, bool(stored), stale),
    }


@_tool_errors
def get_fund_facts(ticker: str) -> Dict[str, Any]:
    """Bond/fund facts for an ETF or fund: duration, yield to maturity, distribution yield, TER, ISIN, index.

    Use it for fixed-income questions -- "how long is the duration of my gilt
    fund?", "what does this corporate bond ETF yield to maturity?", "what does it
    cost / which index does it track?". These are not in
    get_instrument_fundamentals (provider data, which has none of them for funds)
    or get_instrument (static details). Facts are copied from the issuer's own
    pages into the instrument metadata and read from there: no web call.

    ``ticker`` includes the exchange suffix, e.g. ``SLXX.L``. An unknown ticker
    is an error.

    Returns ``{ticker, name, instrument_type, is_fund, facts_recorded, facts,
    missing_fields, stale_fields, stale_after_days, warnings, note}``. ``facts``
    always has every field: ``effective_duration_years``,
    ``weighted_avg_ytm_pct``, ``distribution_yield_pct``, ``ter_pct`` (percent,
    6.11 = 6.11%, not fractions), ``isin``, ``index`` and ``maturity_band``
    (e.g. ``1-10 years``). Each is ``{value, as_of, source, note, age_days,
    status}``: ``source`` is the issuer URL (or ``instrument_metadata`` for an
    ISIN only recorded on the instrument), ``note`` says how the issuer labels
    the figure when it differs (e.g. yield to worst). A value not recorded is
    null, never 0 -- say it is unknown rather than estimating it. ``status`` is
    set for the market-driven duration and yields: ``current``, ``stale`` (older
    than ``stale_after_days``, listed in ``stale_fields``: still usable, but
    give its date and suggest checking the issuer) or ``undated``.
    """

    ticker = (ticker or "").strip().upper()
    if not ticker:
        raise ValueError("ticker is required, e.g. SLXX.L")
    meta = get_instrument_meta(ticker)
    if not meta:
        hint = "" if "." in ticker else " (include the exchange suffix, e.g. SLXX.L)"
        raise ValueError(f"no instrument metadata recorded for {ticker}{hint}")
    return fund_facts_report(ticker, meta, dt.date.today())


def register_fund_facts_tools(server: Any) -> None:
    """Register ``get_fund_facts`` on ``server``."""

    server.tool()(get_fund_facts)
