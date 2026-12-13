"""Screen every company held across the portfolios for valuation extremes.

Unlike :func:`nestfeather_advanced.screener.screen`, which filters a caller-supplied
ticker list and silently skips tickers it cannot fetch, this discovers the
tickers from the holdings themselves and accounts for every one of them: each
held ticker ends up in exactly one of ``results``, ``excluded``, ``no_data`` or
``failed``, so a missing ticker is never mistaken for "passed the filter".

Each company's P/E, P/B, EV/EBITDA and dividend yield are labelled ``cheap``,
``expensive`` or ``neutral`` against configurable thresholds. Funds and ETFs
are excluded (their multiples describe the wrapper, not a business);
investment trusts are excluded by default and, when included, also carry their
NAV premium/discount. This is a screen against fixed thresholds, not a
fair-value estimate or a recommendation.
"""

from __future__ import annotations

from datetime import date
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

import requests
from backend.common.instruments import get_instrument_meta
from backend.common.sector_labels import is_cash_instrument
from backend.common.ticker_utils import canonical_ticker

from nestfeather_advanced.screener import Fundamentals, failure_reason, fetch_fundamentals
from nestfeather_advanced.screener.valuation import _meta_str, _nav_info, is_closed_end_fund, nav_max_age_days

# metric -> (default cheap bound, default expensive bound). For the multiples
# lower is cheaper (cheap = value <= bound, expensive = value >= bound); for the
# dividend yield higher is cheaper. A bound of None turns that side off.
SCREENED_METRICS: Tuple[str, ...] = ("pe_ratio", "pb_ratio", "ev_ebitda", "dividend_yield")
DEFAULT_THRESHOLDS: Dict[str, Optional[float]] = {
    "pe_cheap_max": 15.0,
    "pe_expensive_min": 25.0,
    "pb_cheap_max": 1.0,
    "pb_expensive_min": 4.0,
    "ev_ebitda_cheap_max": 8.0,
    "ev_ebitda_expensive_min": 15.0,
    # Fraction, 0.05 = 5%. A low yield is not "expensive" on its own, so that side is off.
    "dividend_yield_cheap_min": 0.05,
    "dividend_yield_expensive_max": None,
}
_BOUNDS: Dict[str, Tuple[str, str]] = {
    "pe_ratio": ("pe_cheap_max", "pe_expensive_min"),
    "pb_ratio": ("pb_cheap_max", "pb_expensive_min"),
    "ev_ebitda": ("ev_ebitda_cheap_max", "ev_ebitda_expensive_min"),
    "dividend_yield": ("dividend_yield_cheap_min", "dividend_yield_expensive_max"),
}
_LOWER_IS_CHEAPER = frozenset({"pe_ratio", "pb_ratio", "ev_ebitda"})

# Instrument types whose multiples are not meaningful (pooled funds). Compared
# case-insensitively against the metadata ``instrument_type``/``instrumentType``.
FUND_TYPES = frozenset(
    {"etf", "etc", "etn", "fund", "mutualfund", "mutual fund", "unit trust", "oeic", "index fund", "money market"}
)
# Metadata placeholders that mean "type not recorded".
_UNKNOWN_TYPES = frozenset({"none", "unknown", "n/a", ""})

NOTE = (
    "Thresholds flag statistical cheapness or richness only; not a fair-value estimate or a "
    "recommendation. Instrument types come from nestfeather metadata: a company or trust recorded "
    "without a type is screened as a company and listed in 'unclassified'."
)

MetaLoader = Callable[[str], Dict[str, Any]]


def resolve_thresholds(overrides: Optional[Dict[str, Optional[float]]]) -> Dict[str, Optional[float]]:
    """The default thresholds with ``overrides`` applied; ``None`` turns a bound off."""

    thresholds = dict(DEFAULT_THRESHOLDS)
    if not overrides:
        return thresholds
    unknown = sorted(set(overrides) - set(DEFAULT_THRESHOLDS))
    if unknown:
        raise ValueError(f"unknown thresholds {unknown}; allowed: {', '.join(DEFAULT_THRESHOLDS)}")
    for name, value in overrides.items():
        if value is not None and (isinstance(value, bool) or not isinstance(value, (int, float))):
            raise ValueError(f"threshold {name} must be a number or null")
        thresholds[name] = None if value is None else float(value)
    for metric, (cheap_key, rich_key) in _BOUNDS.items():
        cheap, rich = thresholds[cheap_key], thresholds[rich_key]
        if cheap is None or rich is None:
            continue
        if metric in _LOWER_IS_CHEAPER and cheap >= rich:
            raise ValueError(f"{cheap_key} ({cheap:g}) must be below {rich_key} ({rich:g})")
        if metric not in _LOWER_IS_CHEAPER and cheap <= rich:
            raise ValueError(f"{cheap_key} ({cheap:g}) must be above {rich_key} ({rich:g})")
    return thresholds


def classify_metric(metric: str, value: Optional[float], thresholds: Dict[str, Optional[float]]) -> Optional[str]:
    """``cheap``/``expensive``/``neutral``; ``not_meaningful`` for a non-positive multiple or a negative yield.

    None when missing. A yield of 0 (no dividend) is a real value; below 0 it
    can only be a data error.
    """

    if value is None:
        return None
    if metric == "dividend_yield" and value < 0:
        return "not_meaningful"
    cheap, rich = (thresholds[key] for key in _BOUNDS[metric])
    if metric in _LOWER_IS_CHEAPER:
        if value <= 0:  # losses or negative book: not "cheap"
            return "not_meaningful"
        if cheap is not None and value <= cheap:
            return "cheap"
        if rich is not None and value >= rich:
            return "expensive"
        return "neutral"
    if cheap is not None and value >= cheap:
        return "cheap"
    if rich is not None and value <= rich:
        return "expensive"
    return "neutral"


def overall_signal(flags: Dict[str, Optional[str]]) -> str:
    """One label for the row: ``cheap``, ``expensive``, ``mixed``, ``neutral`` or ``no_data``.

    ``no_data`` also covers a row whose every metric is ``not_meaningful`` (e.g.
    negative P/E and P/B): fetched, but nothing usable to judge it on.
    """

    labels = {flag for flag in flags.values() if flag is not None}
    if not labels or labels == {"not_meaningful"}:
        return "no_data"
    cheap, rich = "cheap" in labels, "expensive" in labels
    if cheap and rich:
        return "mixed"
    if cheap:
        return "cheap"
    if rich:
        return "expensive"
    return "neutral"


def held_tickers_by_owner(
    portfolios: Iterable[Dict[str, Any]], owners: Optional[List[str]] = None
) -> Dict[str, List[str]]:
    """``{ticker: [owners holding it]}`` for every positive, non-cash holding of ``owners`` (all when None).

    ``portfolios`` is ``list_portfolios()`` output (unpriced account files). An
    owner name that matches no portfolio is an error listing the known owners.
    With no ``owners`` filter, holdings of a portfolio with no owner are kept,
    with no owner listed; a filter only matches named owners.
    """

    portfolios = [p for p in portfolios if isinstance(p, dict)]
    if owners is not None:
        known = {str(p.get("owner")).casefold(): str(p.get("owner")) for p in portfolios if p.get("owner")}
        missing = [o for o in owners if o.casefold() not in known]
        if missing:
            raise ValueError(f"unknown owners {missing}; known owners: {', '.join(sorted(known.values()))}")
        wanted = {o.casefold() for o in owners}
        portfolios = [p for p in portfolios if str(p.get("owner", "")).casefold() in wanted]

    held: Dict[str, set] = {}
    for portfolio in portfolios:
        owner = str(portfolio.get("owner") or "").strip()
        for account in portfolio.get("accounts") or []:
            if not isinstance(account, dict):
                continue
            for holding in account.get("holdings") or []:
                if not isinstance(holding, dict):
                    continue
                ticker, units = holding.get("ticker"), holding.get("units")
                if not isinstance(ticker, str) or not ticker.strip():
                    continue
                if not isinstance(units, (int, float)) or isinstance(units, bool) or not units > 0:
                    continue
                # A padded EPIC ("AV.") canonicalises to its listing ticker ("AV.L"),
                # so both holdings are one instrument and one row.
                ticker = canonical_ticker(ticker)
                # canonical_ticker turns "CASH." into bare "CASH", so match
                # every cash form nestfeather uses, not just the "CASH." prefix.
                if not ticker or is_cash_instrument(ticker):
                    continue
                holders = held.setdefault(ticker, set())
                if owner:
                    holders.add(owner)
    return {ticker: sorted(names) for ticker, names in sorted(held.items())}


def _instrument_kind(meta: Dict[str, Any]) -> Tuple[Optional[str], str]:
    """``(recorded type, kind)`` where kind is ``company``, ``investment_trust``, ``fund`` or ``unclassified``."""

    recorded = _meta_str(meta, "instrument_type", "instrumentType")
    if is_closed_end_fund(meta):
        return recorded, "investment_trust"
    if recorded is None or recorded.casefold() in _UNKNOWN_TYPES:
        return None, "unclassified"
    if recorded.casefold() in FUND_TYPES:
        return recorded, "fund"
    return recorded, "company"


def _row(
    ticker: str,
    owners: List[str],
    kind: str,
    recorded_type: Optional[str],
    meta: Dict[str, Any],
    fundamentals: Fundamentals,
    thresholds: Dict[str, Optional[float]],
    today: date,
    max_nav_age_days: int,
) -> Dict[str, Any]:
    values = {metric: getattr(fundamentals, metric) for metric in SCREENED_METRICS}
    flags = {metric: classify_metric(metric, value, thresholds) for metric, value in values.items()}
    row: Dict[str, Any] = {
        "ticker": ticker,
        "name": fundamentals.name or meta.get("name"),
        "owners": owners,
        "instrument_type": recorded_type,
        "kind": kind,
        **values,
        "flags": flags,
        "signal": overall_signal(flags),
        "source": fundamentals.source,
        "as_of": fundamentals.as_of,
    }
    if kind == "investment_trust":
        nav_warnings: List[str] = []
        nav = _nav_info(
            meta, True, fundamentals, fundamentals.price, fundamentals.currency, nav_warnings, today, max_nav_age_days
        )
        row["nav_premium_discount"] = nav.premium_discount
        row["nav_source"] = nav.source
        row["nav_as_of"] = nav.as_of
        row["nav_age_days"] = nav.age_days
        row["nav_status"] = nav.status
        row["nav_warnings"] = nav_warnings
    return row


def portfolio_valuation_screen(
    portfolios: Iterable[Dict[str, Any]],
    *,
    owners: Optional[List[str]] = None,
    thresholds: Optional[Dict[str, Optional[float]]] = None,
    include_trusts: bool = False,
    fetch: Callable[[str], Fundamentals] = fetch_fundamentals,
    load_meta: MetaLoader = get_instrument_meta,
    today: Optional[date] = None,
) -> Dict[str, Any]:
    """Screen every held company in ``portfolios`` (``list_portfolios()`` output).

    Returns ``{owners, thresholds, counts, results, excluded, no_data, failed,
    unclassified, nav_max_age_days, nav_attention, note}``; see the ``screen_portfolio_valuations`` MCP tool for
    the field meanings.
    """

    resolved = resolve_thresholds(thresholds)
    today = today or date.today()
    max_nav_age = nav_max_age_days()
    portfolios = list(portfolios)
    held = held_tickers_by_owner(portfolios, owners)
    if owners is None:
        screened_owners = sorted({o for names in held.values() for o in names})
    else:  # the portfolios' own spelling, as in each row's owners
        # Keyed as held_tickers_by_owner matches owners; valued as each row lists them.
        named = [str(p["owner"]) for p in portfolios if isinstance(p, dict) and p.get("owner")]
        known = {name.casefold(): name.strip() for name in named}
        screened_owners = sorted({known[o.casefold()] for o in owners})

    results: List[Dict[str, Any]] = []
    excluded: List[Dict[str, Any]] = []
    no_data: List[Dict[str, Any]] = []
    failed: List[Dict[str, Any]] = []
    unclassified: List[str] = []

    for ticker, holders in held.items():
        meta = load_meta(ticker) or {}
        recorded_type, kind = _instrument_kind(meta)
        if kind == "fund" or (kind == "investment_trust" and not include_trusts):
            reason = "fund or ETF" if kind == "fund" else "investment trust (pass include_trusts to screen it)"
            excluded.append({"ticker": ticker, "owners": holders, "instrument_type": recorded_type, "reason": reason})
            continue
        try:
            fundamentals = fetch(ticker)
        except (ValueError, RuntimeError, requests.RequestException) as exc:  # one bad ticker does not fail the screen
            failed.append({"ticker": ticker, "owners": holders, "error": failure_reason(exc)})
            continue
        if fundamentals.source is None:
            no_data.append({"ticker": ticker, "owners": holders, "instrument_type": recorded_type})
            continue
        if kind == "unclassified":
            unclassified.append(ticker)
        results.append(_row(ticker, holders, kind, recorded_type, meta, fundamentals, resolved, today, max_nav_age))

    signals = [row["signal"] for row in results]
    # Held trusts whose premium/discount rests on a stale or undated NAV.
    nav_attention = [
        {key: row[key] for key in ("ticker", "owners", "nav_status", "nav_as_of", "nav_age_days", "nav_source")}
        for row in results
        if row.get("nav_status") in ("stale", "undated")
    ]
    return {
        "owners": screened_owners,
        "thresholds": resolved,
        "counts": {
            "held": len(held),
            "screened": len(results),
            "cheap": signals.count("cheap"),
            "expensive": signals.count("expensive"),
            "mixed": signals.count("mixed"),
            "excluded": len(excluded),
            "no_data": len(no_data),
            "failed": len(failed),
        },
        "results": results,
        "excluded": excluded,
        "no_data": no_data,
        "failed": failed,
        "unclassified": unclassified,
        "nav_max_age_days": max_nav_age,
        "nav_attention": nav_attention,
        "note": NOTE,
    }
