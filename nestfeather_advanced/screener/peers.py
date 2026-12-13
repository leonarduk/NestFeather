"""Compare one instrument's valuation multiples with its sector peers.

Peers default to the other instruments nestfeather tracks (``data/instruments``)
in the same sector. Each multiple is set against the peer median and labelled
``below``/``in_line``/``above``. This is relative positioning only -- not a
fair-value estimate and not a buy/sell signal.
"""

from __future__ import annotations

from statistics import median
from typing import Any, Callable, Dict, Iterable, List, Optional

from backend.common.instruments import get_instrument_meta, list_instruments
from backend.common.ticker_utils import canonical_ticker

from nestfeather_advanced.screener import Fundamentals, fetch_fundamentals

# Multiples are only comparable when positive: a negative P/E means losses,
# not "cheap", so non-positive values are left out of the peer median.
POSITIVE_MULTIPLES = ("pe_ratio", "pb_ratio", "ps_ratio", "ev_ebitda", "peg_ratio")
COMPARED_METRICS = POSITIVE_MULTIPLES + ("dividend_yield",)

MAX_PEERS = 10
MIN_PEERS_FOR_MEDIAN = 3
IN_LINE_BAND_PCT = 10.0

NOTE = (
    "Relative positioning against the peer median only; not a fair-value estimate "
    "or a recommendation. Sector labels come from instrument metadata and peers "
    "are limited to instruments nestfeather tracks."
)


def _sector_of(meta: Dict[str, Any]) -> Optional[str]:
    sector = (meta.get("sector") or "").strip()
    return sector or None


def find_sector_peers(
    ticker: str, sector: str, instruments: Iterable[Dict[str, Any]], limit: int = MAX_PEERS
) -> List[str]:
    """Tracked tickers in ``sector`` (case-insensitive), excluding ``ticker`` and cash."""

    wanted = sector.casefold()
    own = ticker.upper()
    peers = {
        str(item["ticker"]).upper()
        for item in instruments
        if item.get("ticker")
        and (_sector_of(item) or "").casefold() == wanted
        and str(item["ticker"]).upper() != own
        and not str(item["ticker"]).upper().startswith("CASH.")
    }
    return sorted(peers)[:limit]


def _usable(metric: str, value: Optional[float]) -> bool:
    if value is None:
        return False
    return value > 0 if metric in POSITIVE_MULTIPLES else True


def _compare_metric(metric: str, own: Optional[float], peer_values: List[float]) -> Dict[str, Any]:
    row: Dict[str, Any] = {
        "value": own,
        "peer_median": None,
        "peer_count": len(peer_values),
        "vs_median_pct": None,
        "position": None,
    }
    if len(peer_values) < MIN_PEERS_FOR_MEDIAN:
        row["position"] = "insufficient_peers"
        return row
    peer_median = median(peer_values)
    row["peer_median"] = round(peer_median, 4)
    if not _usable(metric, own) or peer_median == 0:
        row["position"] = "not_comparable"
        return row
    diff_pct = (own - peer_median) / abs(peer_median) * 100  # type: ignore[operator]
    row["vs_median_pct"] = round(diff_pct, 1)
    if abs(diff_pct) <= IN_LINE_BAND_PCT:
        row["position"] = "in_line"
    else:
        row["position"] = "below" if diff_pct < 0 else "above"
    return row


def _fetch_peers(tickers: List[str], fetch: Callable[[str], Fundamentals]) -> tuple[List[Fundamentals], List[str]]:
    fetched: List[Fundamentals] = []
    failed: List[str] = []
    for tkr in tickers:
        try:
            fetched.append(fetch(tkr))
        except Exception:  # one bad peer must not sink the comparison; reported below
            failed.append(tkr)
    return fetched, failed


def peer_comparison(
    ticker: str,
    peers: Optional[List[str]] = None,
    *,
    fetch: Callable[[str], Fundamentals] = fetch_fundamentals,
) -> Dict[str, Any]:
    """Compare ``ticker``'s multiples with the median of its peers.

    ``peers`` overrides the default same-sector peer set (at most ``MAX_PEERS``;
    more is an error rather than a silent cut). Raises ValueError when no peers
    can be determined.
    """

    ticker = canonical_ticker(ticker)
    if not ticker:
        raise ValueError("ticker is required")
    sector = _sector_of(get_instrument_meta(ticker))
    if peers:
        peer_tickers = sorted({canonical_ticker(p) for p in peers} - {ticker, ""})
        if len(peer_tickers) > MAX_PEERS:
            raise ValueError(f"at most {MAX_PEERS} peers can be compared, got {len(peer_tickers)}")
    elif sector:
        peer_tickers = find_sector_peers(ticker, sector, list_instruments())
    else:
        raise ValueError(f"No sector recorded for {ticker}; pass peers explicitly to compare it.")
    if not peer_tickers:
        raise ValueError(f"No peers found for {ticker} (sector: {sector or 'unknown'}).")

    own = fetch(ticker)
    peer_rows, failed = _fetch_peers(peer_tickers, fetch)
    metrics = {
        metric: _compare_metric(
            metric,
            getattr(own, metric),
            [getattr(p, metric) for p in peer_rows if _usable(metric, getattr(p, metric))],
        )
        for metric in COMPARED_METRICS
    }
    return {
        "ticker": own.ticker,
        "name": own.name,
        "sector": sector,
        "peers": [p.ticker for p in peer_rows],
        "peers_failed": failed,
        "metrics": metrics,
        "note": NOTE,
    }
