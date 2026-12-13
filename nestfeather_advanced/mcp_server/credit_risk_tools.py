"""MCP ``get_credit_risk`` tool: a per-company credit/distress verdict (leonarduk/NestFeather#701).

``get_credit_spreads`` only answers "is credit stress building across the
market?"; single-name CDS prices are not freely available. This tool puts the
per-company signals the app already has into one banded verdict with the
reasons spelled out:

* solvency, from ``fetch_fundamentals``: Altman Z, interest cover (EBIT /
  interest), net debt / EBITDA, current ratio and free cash flow;
* the market's view, from ``instrument_technicals``: the fall from the
  52-week high while the price is below its 200-day average;
* context, from ``get_credit_spreads``: where market-wide spreads stand, read
  once per call, so a single-name flag can be set against general stress.

The banding is a fixed, documented rule (``THRESHOLDS``), not a model, and a
missing input is reported in ``data_gaps`` rather than counted as safe. It
describes signals, never "buy" or "sell".
"""

from __future__ import annotations

import functools
from typing import Any, Callable, Dict, List, Optional, Tuple, TypeVar

import requests
from backend.common.instruments import get_instrument_meta
from backend.common.portfolio_loader import list_portfolios
from mcp.server.mcpserver.exceptions import ToolError

from nestfeather_advanced.mcp_server.credit_spreads_tools import get_credit_spreads
from nestfeather_advanced.screener import Fundamentals, fetch_fundamentals
from nestfeather_advanced.screener.portfolio_screen import _instrument_kind, failure_reason, held_tickers_by_owner
from nestfeather_advanced.screener.technicals import InstrumentTechnicals, instrument_technicals
from nestfeather_advanced.screener.valuation import _meta_str

MAX_TICKERS = 20

# Every cut-off the banding uses; reasons quote the one that was crossed.
THRESHOLDS: Dict[str, float] = {
    "altman_z_distress_below": 1.8,
    "altman_z_safe_from": 3.0,
    "interest_coverage_weak_below": 1.5,
    "net_debt_to_ebitda_watch_above": 4.0,
    "current_ratio_watch_below": 1.0,
    # Fraction: -0.40 = 40% below the 52-week high.
    "drawdown_watch_below": -0.40,
}
BANDS: Tuple[str, ...] = ("high", "watch", "low", "unknown")
# Sectors (nestfeather metadata, case-insensitive substring) where Altman Z and
# interest cover say little: lenders, insurers and property companies carry
# debt as their business model.
NOT_APPLICABLE_SECTORS: Tuple[str, ...] = ("financ", "bank", "insur", "real estate", "property", "reit")
CONTEXT_SERIES: Tuple[str, ...] = ("us_high_yield", "euro_high_yield", "baa_10y")

NOTE = (
    "Signals against fixed thresholds, not a credit rating, a default probability or a "
    "recommendation. Statement figures can be up to a year old (see statements_as_of)."
)

FundamentalsLoader = Callable[[str], Fundamentals]
TechnicalsLoader = Callable[[str], InstrumentTechnicals]
MetaLoader = Callable[[str], Dict[str, Any]]
ContextLoader = Callable[[], Dict[str, Any]]

_F = TypeVar("_F", bound=Callable[..., Any])


def _tool_errors(func: _F) -> _F:
    """Re-raise bad input as ``ToolError`` so the message reaches the client."""

    @functools.wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return func(*args, **kwargs)
        except (ValueError, RuntimeError, requests.RequestException) as exc:
            raise ToolError(f"{func.__name__} failed: {exc}") from exc

    return wrapper  # type: ignore[return-value]


def _signal(value: Any, threshold: Optional[float], as_of: Optional[str], source: Optional[str]) -> Dict[str, Any]:
    return {"value": value, "threshold": threshold, "as_of": as_of, "source": source}


def _solvency_signals(f: Fundamentals) -> Dict[str, Dict[str, Any]]:
    """Each fundamentals input with the threshold it is judged against and where it came from."""

    stmt, info = f.statements_as_of, f.as_of
    return {
        "altman_z": _signal(f.altman_z, THRESHOLDS["altman_z_distress_below"], stmt, f.source),
        "interest_coverage": _signal(f.interest_coverage, THRESHOLDS["interest_coverage_weak_below"], stmt, f.source),
        "net_debt_to_ebitda": _signal(
            f.net_debt_to_ebitda, THRESHOLDS["net_debt_to_ebitda_watch_above"], info, f.source
        ),
        "current_ratio": _signal(f.current_ratio, THRESHOLDS["current_ratio_watch_below"], info, f.source),
        "fcf": _signal(f.fcf, 0.0, info, f.source),
        "net_debt": _signal(f.net_debt, None, info, f.source),
    }


def _market_signals(t: Optional[InstrumentTechnicals]) -> Dict[str, Dict[str, Any]]:
    from_high = t.range_52w.from_high if t is not None else None
    vs_200 = t.moving_averages.vs_sma_200 if t is not None else None
    as_of = t.as_of if t is not None else None
    return {
        "from_52w_high": _signal(from_high, THRESHOLDS["drawdown_watch_below"], as_of, "stored closes"),
        "vs_sma_200": _signal(vs_200, 0.0, as_of, "stored closes"),
    }


def _value(signals: Dict[str, Dict[str, Any]], name: str) -> Optional[float]:
    return signals[name]["value"]


def _high_reasons(signals: Dict[str, Dict[str, Any]], applicable: bool) -> List[str]:
    if not applicable:
        return []
    reasons = []
    z, cover = _value(signals, "altman_z"), _value(signals, "interest_coverage")
    if z is not None and z < THRESHOLDS["altman_z_distress_below"]:
        reasons.append(f"Altman Z {z:.2f} is below the {THRESHOLDS['altman_z_distress_below']} distress line")
    if cover is not None and cover < THRESHOLDS["interest_coverage_weak_below"]:
        reasons.append(f"interest cover {cover:.2f}x is below {THRESHOLDS['interest_coverage_weak_below']}x")
    return reasons


def _z_grey_reason(signals: Dict[str, Dict[str, Any]], applicable: bool) -> List[str]:
    z = _value(signals, "altman_z")
    low, high = THRESHOLDS["altman_z_distress_below"], THRESHOLDS["altman_z_safe_from"]
    if applicable and z is not None and low <= z < high:
        return [f"Altman Z {z:.2f} is in the {low}-{high} grey zone"]
    return []


def _supporting_reasons(signals: Dict[str, Dict[str, Any]]) -> List[str]:
    """Signals that add to a flag raised by something else but never raise one on their own.

    A current ratio below 1 is normal for retailers, grocers and subscription
    businesses (stock and deferred revenue turn over fast), so alone it is noise.
    """

    current = _value(signals, "current_ratio")
    if current is not None and current < THRESHOLDS["current_ratio_watch_below"]:
        return [f"current ratio {current:.2f} is below {THRESHOLDS['current_ratio_watch_below']}"]
    return []


def _watch_reasons(signals: Dict[str, Dict[str, Any]], applicable: bool) -> List[str]:
    reasons = _z_grey_reason(signals, applicable)
    leverage = _value(signals, "net_debt_to_ebitda")
    fcf = _value(signals, "fcf")
    from_high, vs_200 = _value(signals, "from_52w_high"), _value(signals, "vs_sma_200")
    if leverage is not None and leverage > THRESHOLDS["net_debt_to_ebitda_watch_above"]:
        reasons.append(f"net debt is {leverage:.1f}x EBITDA (above {THRESHOLDS['net_debt_to_ebitda_watch_above']}x)")
    if fcf is not None and fcf < 0:
        reasons.append("free cash flow is negative")
    if from_high is not None and vs_200 is not None and from_high < THRESHOLDS["drawdown_watch_below"] and vs_200 < 0:
        reasons.append(f"price is {-from_high:.0%} below its 52-week high and under its 200-day average")
    return reasons


def _data_gaps(signals: Dict[str, Dict[str, Any]], applicable: bool) -> List[str]:
    skip = set() if applicable else {"altman_z", "interest_coverage"}
    return [name for name, signal in signals.items() if signal["value"] is None and name not in skip]


def _band(signals: Dict[str, Dict[str, Any]], applicable: bool) -> Tuple[str, List[str]]:
    """``(band, reasons)`` under the fixed rule in the module docstring."""

    high = _high_reasons(signals, applicable)
    watch = _watch_reasons(signals, applicable)
    if high or watch:
        watch = watch + _supporting_reasons(signals)
    if high:
        return "high", high + watch
    core = ("altman_z", "interest_coverage") if applicable else ("net_debt_to_ebitda", "current_ratio", "fcf")
    if all(_value(signals, name) is None for name in core):
        return "unknown", watch + ["the core solvency inputs are missing"]
    if watch:
        return "watch", watch
    return "low", []


def _is_not_applicable(meta: Dict[str, Any]) -> bool:
    sector = (_meta_str(meta, "sector") or "").casefold()
    return any(fragment in sector for fragment in NOT_APPLICABLE_SECTORS)


def _mitigations(signals: Dict[str, Dict[str, Any]]) -> List[str]:
    net_debt = _value(signals, "net_debt")
    return ["the company holds more cash than debt (net cash)"] if net_debt is not None and net_debt < 0 else []


def _technicals_or_none(ticker: str, load: TechnicalsLoader) -> Optional[InstrumentTechnicals]:
    try:
        return load(ticker)
    except (ValueError, RuntimeError, KeyError):  # no stored closes is a data gap, not a failure
        return None


def assess(
    ticker: str,
    fundamentals: Fundamentals,
    technicals: Optional[InstrumentTechnicals],
    meta: Dict[str, Any],
) -> Dict[str, Any]:
    """The credit-risk row for one ticker from already-loaded inputs."""

    applicable = not _is_not_applicable(meta)
    signals = {**_solvency_signals(fundamentals), **_market_signals(technicals)}
    band, reasons = _band(signals, applicable)
    if not applicable:
        reasons = reasons + [f"Altman Z and interest cover not applied to sector {_meta_str(meta, 'sector')!r}"]
    return {
        "ticker": ticker,
        "name": fundamentals.name or meta.get("name"),
        "sector": _meta_str(meta, "sector"),
        "band": band,
        "reasons": reasons,
        "mitigations": _mitigations(signals),
        "signals": signals,
        "not_applicable": not applicable,
        "data_gaps": _data_gaps(signals, applicable),
        "statements_as_of": fundamentals.statements_as_of,
        "financial_currency": fundamentals.financial_currency,
    }


def _sorted_by_band(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return sorted(rows, key=lambda row: (BANDS.index(row["band"]), row["ticker"]))


def _counts(rows: List[Dict[str, Any]]) -> Dict[str, int]:
    return {band: sum(1 for row in rows if row["band"] == band) for band in BANDS}


def market_context(load_spreads: Callable[..., Dict[str, Any]]) -> Dict[str, Any]:
    """Latest market-wide spreads for context; a dict with ``available`` false when none are stored."""

    try:
        latest = load_spreads(series=list(CONTEXT_SERIES))["latest"]
    except (ToolError, ValueError, RuntimeError, KeyError, OSError) as exc:
        return {"available": False, "reason": str(exc) or type(exc).__name__}
    picked = {
        name: {key: latest[name].get(key) for key in ("value", "date", "percentile", "change_13w_pp")}
        for name in CONTEXT_SERIES
        if name in latest
    }
    if all(entry["value"] is None for entry in picked.values()):
        return {"available": False, "reason": "no credit spread series stored yet", "series": picked}
    return {"available": True, "units": "percent", "series": picked}


def _screen_tickers(
    tickers: List[str],
    holders: Dict[str, List[str]],
    loaders: Tuple[FundamentalsLoader, TechnicalsLoader, MetaLoader],
) -> Dict[str, Any]:
    load_fundamentals, load_technicals, load_meta = loaders
    results: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    failed: List[Dict[str, str]] = []
    for ticker in tickers:
        meta = load_meta(ticker) or {}
        recorded_type, kind = _instrument_kind(meta)
        if holders and kind in ("fund", "investment_trust"):
            skipped.append({"ticker": ticker, "owners": holders.get(ticker, []), "instrument_type": recorded_type})
            continue
        try:
            fundamentals = load_fundamentals(ticker)
        except (ValueError, RuntimeError, requests.RequestException) as exc:
            failed.append({"ticker": ticker, "error": failure_reason(exc)})
            continue
        row = assess(ticker, fundamentals, _technicals_or_none(ticker, load_technicals), meta)
        if holders:
            row["owners"] = holders.get(ticker, [])
        results.append(row)
    return {"results": _sorted_by_band(results), "skipped": skipped, "failed": failed}


def _clean_list(name: str, values: Optional[List[str]], upper: bool) -> Optional[List[str]]:
    if values is None:
        return None
    if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
        raise ValueError(f"{name} must be an array of strings")
    cleaned = list(dict.fromkeys((v.strip().upper() if upper else v.strip()) for v in values if v.strip()))
    if not cleaned:
        raise ValueError(f"{name} must name at least one entry")
    return cleaned


def _chosen_tickers(
    ticker: Optional[str], tickers: Optional[List[str]], owners: Optional[List[str]]
) -> Tuple[List[str], Dict[str, List[str]]]:
    """``(tickers, holders)`` for the one mode the caller picked; holders is empty outside owners mode."""

    given = [name for name, value in (("ticker", ticker), ("tickers", tickers), ("owners", owners)) if value]
    if len(given) != 1:
        raise ValueError("pass exactly one of ticker, tickers or owners")
    if owners:
        holders = held_tickers_by_owner(list_portfolios(), _clean_list("owners", owners, upper=False))
        return list(holders), holders
    cleaned = _clean_list("tickers", tickers, upper=True) if tickers else [str(ticker).strip().upper()]
    if len(cleaned) > MAX_TICKERS:
        raise ValueError(f"tickers must contain at most {MAX_TICKERS} entries; use owners to screen holdings")
    return cleaned, {}


@_tool_errors
def get_credit_risk(
    ticker: Optional[str] = None,
    tickers: Optional[List[str]] = None,
    owners: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Per-company credit/distress verdict: is this company (or any company I hold) at credit risk?

    Use it for single-name credit risk; get_credit_spreads only covers the
    market as a whole. Pass exactly one of ``ticker``, ``tickers`` (up to 20)
    or ``owners`` (e.g. ["steve"]: every company those owners hold; funds,
    ETFs and investment trusts are listed under ``skipped``). Each ticker may
    fetch fundamentals from the provider (cached for a day); prices are the
    app's stored closes.

    Each result has ``band``: ``high`` when Altman Z < 1.8 or interest cover
    (EBIT / interest) < 1.5; else ``watch`` when any of Altman Z 1.8-3.0, net
    debt / EBITDA > 4, negative free cash flow, or a price more than 40% below
    its 52-week high and under its 200-day average; else ``low``. A current
    ratio < 1 is listed as a reason only alongside another flag, never on its
    own (it is normal for retailers and grocers); ``unknown`` when the core solvency inputs are missing (never
    counted as safe). For financials and property companies
    (``not_applicable`` true) Altman Z and interest cover are not used and
    the band rests on the other signals. ``reasons`` name each threshold
    crossed; ``mitigations`` notes net cash (a loss-maker with net cash is a
    dilution risk more than a default risk); ``signals`` gives every input as
    ``{value, threshold, as_of, source}``; ``data_gaps`` lists inputs that were
    null. Results are sorted high, watch, low, unknown.

    Returns ``{thresholds, counts, results, skipped, failed, market_context,
    note}``; ``market_context`` holds the latest US/euro high-yield and
    Baa-10y spreads with their percentile, or ``available`` false when none
    are stored. Signals against fixed thresholds, not a credit rating or a
    buy/sell recommendation; present them as such.
    """

    chosen, holders = _chosen_tickers(ticker, tickers, owners)
    screened = _screen_tickers(chosen, holders, (fetch_fundamentals, instrument_technicals, get_instrument_meta))
    return {
        "thresholds": dict(THRESHOLDS),
        "counts": _counts(screened["results"]),
        **screened,
        "market_context": market_context(get_credit_spreads),
        "note": NOTE,
    }


def register_credit_risk_tools(server: Any) -> None:
    """Register ``get_credit_risk`` on ``server``."""

    server.tool()(get_credit_risk)
