"""Refresh held investment trusts' NAVs from their published NAVs (leonarduk/NestFeather#9232).

For every closed-end fund held across the portfolios, fetch its latest
published NAV from its :mod:`~nestfeather_advanced.screener.nav_sources` source and
record it in the instrument metadata as ``nav_per_share``/``nav_currency``/
``nav_as_of``, with ``nav_source``/``nav_source_url`` for provenance.
:func:`nestfeather_advanced.screener.valuation._nav_info` already prefers those fields
over the provider's book value.

Rules:

* only the NAV fields above are written; every other metadata key is kept;
* a recorded NAV dated after the published one is never replaced, and one
  dated the same day is left as it is (it came from the same announcement);
* a recorded NAV with no readable date is treated as older than any dated one;
* nothing is estimated: a trust with no source, no published NAV or a failed
  fetch keeps what it has and stays flagged by ``nav_attention``.

Every held trust gets exactly one outcome in the report: ``updated``,
``unchanged``, ``no_source``, ``no_announcement`` or ``failed``.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timezone
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional

import requests
from backend.common.instruments import get_instrument_meta, save_instrument_meta

from nestfeather_advanced.screener.nav_sources import (
    CachedFetcher,
    Fetcher,
    NavQuote,
    NavSource,
    NavSourceError,
    source_for,
)
from nestfeather_advanced.screener.portfolio_screen import failure_reason, held_tickers_by_owner
from nestfeather_advanced.screener.valuation import is_closed_end_fund

logger = logging.getLogger(__name__)

OUTCOMES = ("updated", "unchanged", "no_source", "no_announcement", "failed")
NAV_FIELDS = ("nav_per_share", "nav_currency", "nav_as_of", "nav_source", "nav_source_url")

MetaLoader = Callable[[str], Dict[str, Any]]
MetaSaver = Callable[..., Any]


def held_closed_end_trusts(
    portfolios: Iterable[Dict[str, Any]], load_meta: MetaLoader = get_instrument_meta
) -> Dict[str, List[str]]:
    """``{ticker: [owners]}`` for every held instrument whose metadata marks it a closed-end fund."""

    held = held_tickers_by_owner(portfolios)
    return {ticker: owners for ticker, owners in held.items() if is_closed_end_fund(load_meta(ticker) or {})}


def _recorded_as_of(meta: Mapping[str, Any]) -> Optional[date]:
    value = meta.get("nav_as_of")
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value.strip())
    except ValueError:
        return None


def nav_update(meta: Mapping[str, Any], quote: NavQuote) -> Optional[Dict[str, Any]]:
    """``meta`` with ``quote``'s NAV fields set, or ``None`` when the recorded NAV is as new or newer.

    Only :data:`NAV_FIELDS` change; key order and every other key are kept.
    """

    recorded = _recorded_as_of(meta)
    if recorded is not None and meta.get("nav_per_share") is not None and recorded >= quote.as_of:
        return None
    updated = dict(meta)
    updated.update(
        {
            "nav_per_share": quote.nav_per_share,
            "nav_currency": quote.currency,
            "nav_as_of": quote.as_of.isoformat(),
            "nav_source": quote.source,
            "nav_source_url": quote.source_url,
        }
    )
    return updated


def _result(ticker: str, owners: List[str], outcome: str, meta: Mapping[str, Any], **extra: Any) -> Dict[str, Any]:
    row: Dict[str, Any] = {
        "ticker": ticker,
        "owners": owners,
        "outcome": outcome,
        "previous_nav_per_share": meta.get("nav_per_share"),
        "previous_nav_as_of": meta.get("nav_as_of"),
    }
    row.update(extra)
    return row


def _quote_fields(quote: NavQuote) -> Dict[str, Any]:
    return {
        "nav_per_share": quote.nav_per_share,
        "nav_currency": quote.currency,
        "nav_as_of": quote.as_of.isoformat(),
        "source": quote.source,
        "source_url": quote.source_url,
    }


def refresh_trust_nav(
    ticker: str,
    owners: List[str],
    *,
    fetch: Fetcher,
    sources: Optional[Mapping[str, NavSource]] = None,
    load_meta: MetaLoader = get_instrument_meta,
    save_meta: MetaSaver = save_instrument_meta,
    today: Optional[date] = None,
) -> Dict[str, Any]:
    """Refresh one trust's NAV and return its outcome row (never raises for a source failure)."""

    today = today or date.today()
    meta = dict(load_meta(ticker) or {})
    source = source_for(ticker, sources)
    if source is None:
        return _result(ticker, owners, "no_source", meta, detail="no permitted NAV source for this trust")
    try:
        quote = source.latest_nav(ticker, fetch)
    except (requests.RequestException, NavSourceError, ValueError, KeyError, IndexError, TypeError) as exc:
        logger.warning("NAV refresh for %s via %s failed: %s", ticker, source.name, failure_reason(exc))
        return _result(ticker, owners, "failed", meta, source=source.name, detail=failure_reason(exc))
    if quote is None:
        logger.warning("NAV refresh for %s: %s publishes no NAV for it", ticker, source.name)
        return _result(ticker, owners, "no_announcement", meta, source=source.name, detail="no published NAV found")
    if quote.as_of > today:
        detail = f"published NAV is dated {quote.as_of.isoformat()}, after today"
        logger.warning("NAV refresh for %s via %s rejected: %s", ticker, source.name, detail)
        return _result(ticker, owners, "failed", meta, source=source.name, detail=detail)

    updated = nav_update(meta, quote)
    if updated is None:
        detail = f"recorded NAV dated {meta.get('nav_as_of')} is not older than the published {quote.as_of.isoformat()}"
        return _result(ticker, owners, "unchanged", meta, detail=detail, **_quote_fields(quote))
    save_meta(ticker, updated, sort_keys=False)
    logger.info(
        "NAV refresh for %s: %s %s as of %s (was %s as of %s)",
        ticker,
        quote.nav_per_share,
        quote.currency,
        quote.as_of.isoformat(),
        meta.get("nav_per_share"),
        meta.get("nav_as_of"),
    )
    return _result(ticker, owners, "updated", meta, **_quote_fields(quote))


def refresh_held_trust_navs(
    portfolios: Iterable[Dict[str, Any]],
    *,
    fetch: Optional[Fetcher] = None,
    sources: Optional[Mapping[str, NavSource]] = None,
    load_meta: MetaLoader = get_instrument_meta,
    save_meta: MetaSaver = save_instrument_meta,
    today: Optional[date] = None,
) -> Dict[str, Any]:
    """Refresh every held trust's NAV (``portfolios`` is ``list_portfolios()`` output).

    Returns ``{run_at, counts: {held_trusts, <outcome>: n}, results: [row per trust]}``.
    Each row has ``ticker``, ``owners``, ``outcome`` and the previous NAV, plus
    the published NAV/source when one was read and a ``detail`` otherwise.
    """

    fetch = fetch or CachedFetcher()
    trusts = held_closed_end_trusts(portfolios, load_meta)
    results = [
        refresh_trust_nav(
            ticker, owners, fetch=fetch, sources=sources, load_meta=load_meta, save_meta=save_meta, today=today
        )
        for ticker, owners in trusts.items()
    ]
    counts: Dict[str, int] = {"held_trusts": len(results)}
    counts.update({outcome: sum(1 for row in results if row["outcome"] == outcome) for outcome in OUTCOMES})
    return {"run_at": datetime.now(timezone.utc).isoformat(), "counts": counts, "results": results}
