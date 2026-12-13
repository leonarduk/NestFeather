"""MCP ``get_data_quality_report``: one read-only roll-up of known data problems (#221).

It answers "is my data trustworthy?" without reading files by hand, combining:

* the nestfeather backend's own issue list (``backend.data_quality.issues.aggregate_issues``,
  what ``GET /data-quality/issues`` serves): wrong exchange / unresolved tickers (unmapped
  symbols), missing series, stale series, gaps, duplicate dates, outliers, missing metadata,
  ticker/cache-key mismatches, implausible booked costs and missing asset classes;
* checks the backend does not run yet, implemented here on read-only backend accessors:
  holdings with an unknown or zero booked cost, SELLs whose cost basis is unknown, duplicate
  ISINs across instrument metadata, London lines carrying a foreign ISIN, zero-volume
  price spikes the read-time guard hides but storage still holds, and instrument
  ``proxy`` blocks (#547) that are invalid, or missing for a held instrument.

Read-only: no writes and no live provider fetches (cost checks price holdings inside
``cache_only()``, as the backend's own book-cost check does). Each check runs on its own, so
one failing check is reported in ``check_errors`` rather than hiding the others.
"""

from __future__ import annotations

import datetime as dt
import logging
import re
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Callable, Dict, FrozenSet, Iterable, List, Optional, Set, Tuple

import pandas as pd
from backend.common.cash_tickers import is_cash_ticker
from backend.common.holding_utils import enrich_holding, is_cost_basis_unreliable
from backend.common.instruments import get_instrument_meta, list_instruments
from backend.config import config
from backend.data_quality.issues import SEVERITY as BACKEND_SEVERITY
from backend.data_quality.issues import aggregate_issues, iter_holdings
from backend.routes.transactions import load_all_transactions
from backend.timeseries.cache import (
    cache_only,
    has_cached_meta_timeseries,
    list_cached_meta_tickers,
    load_cached_meta_timeseries_full,
    meta_timeseries_cache_path,
)
from backend.timeseries.outlier_guard import drop_zero_volume_spikes
from mcp.server.mcpserver.exceptions import ToolError

from nestfeather_advanced.mcp_server.proxy_checks import known_series_tickers, long_history_columns, proxy_problems

logger = logging.getLogger(__name__)

DEFAULT_LIMIT = 50
MAX_LIMIT = 500

UNKNOWN_COST_BASIS = "UNKNOWN_COST_BASIS"
ZERO_BOOK_COST = "ZERO_BOOK_COST"
SELL_UNKNOWN_COST_BASIS = "SELL_UNKNOWN_COST_BASIS"
DUPLICATE_ISIN = "DUPLICATE_ISIN"
FOREIGN_ISIN_LSE = "FOREIGN_ISIN_LSE"
ZERO_VOLUME_SPIKE = "ZERO_VOLUME_SPIKE"
INVALID_PROXY = "INVALID_PROXY"
MISSING_PROXY = "MISSING_PROXY"

# Default severity of the checks run here; the backend's types keep the backend's severity.
LOCAL_SEVERITY = {
    UNKNOWN_COST_BASIS: "medium",
    ZERO_BOOK_COST: "low",
    SELL_UNKNOWN_COST_BASIS: "medium",
    DUPLICATE_ISIN: "medium",
    FOREIGN_ISIN_LSE: "low",
    ZERO_VOLUME_SPIKE: "medium",
    INVALID_PROXY: "medium",
    MISSING_PROXY: "low",
}
ISSUE_TYPES = tuple(sorted({*BACKEND_SEVERITY, *LOCAL_SEVERITY}))
SEVERITIES = ("high", "medium", "low")
_SEVERITY_RANK = {name: rank for rank, name in enumerate(SEVERITIES)}

# ISIN country prefixes that are normal for a London line: UK and Crown Dependencies, plus the
# Irish/Luxembourg UCITS domiciles of most LSE-listed ETFs/ETCs, and XS (international ISINs
# used by many LSE-listed ETNs/ETCs and bonds). Any other prefix on a .L line is worth a look:
# BMY.L, WIX.L and REC.L once carried other companies' US ISINs (leonarduk/NestFeather#9295).
LSE_ISIN_PREFIXES = frozenset({"GB", "IE", "JE", "GG", "IM", "LU", "XS"})
_ISIN_RE = re.compile(r"^[A-Z]{2}[A-Z0-9]{9}[0-9]$")

Issue = Dict[str, Any]


def _issue(issue_type: str, issue_id: str, entity: Dict[str, Any], description: str, fix: str, preview: Any) -> Issue:
    """An issue in the same shape as the backend's ``DataQualityIssue.to_dict()``."""
    return {
        "id": f"{issue_type}:{issue_id}",
        "type": issue_type,
        "severity": LOCAL_SEVERITY[issue_type],
        "entity": entity,
        "description": description,
        "suggested_fix": fix,
        "preview": preview,
        # No automated fix in the nestfeather admin page for these.
        "fixable": False,
    }


# ─────── instrument metadata: ISINs ───────


def _lse_ticker(meta: Dict[str, Any]) -> Optional[str]:
    """The instrument's ``SYM.L`` ticker when it is a London line, else None."""
    ticker = str(meta.get("ticker") or "").strip().upper()
    exchange = str(meta.get("exchange") or "").strip().upper()
    if ticker.endswith(".L"):
        return ticker
    if exchange == "L" and ticker and "." not in ticker:
        return f"{ticker}.L"
    return None


def isin_issues(instruments: Iterable[Dict[str, Any]]) -> List[Issue]:
    """Duplicate ISINs across instruments, and London lines whose ISIN is not a UK-ish one.

    Two lines of one fund in different currencies legitimately share an ISIN, so a duplicate
    whose (non-blank) names all match is ``low`` severity; differing or missing names (one instrument wearing another's
    ISIN, as PHSP.L once wore PHGP.L's) stay ``medium``. A malformed ISIN is not judged here.
    """
    by_isin: Dict[str, Dict[str, str]] = defaultdict(dict)
    issues: List[Issue] = []
    for meta in instruments:
        isin = str(meta.get("isin") or "").strip().upper()
        ticker = str(meta.get("ticker") or "").strip().upper()
        if not isin or not ticker:
            continue
        by_isin[isin].setdefault(ticker, str(meta.get("name") or ""))
        lse = _lse_ticker(meta)
        if lse and _ISIN_RE.match(isin) and isin[:2] not in LSE_ISIN_PREFIXES:
            issues.append(
                _issue(
                    FOREIGN_ISIN_LSE,
                    lse,
                    {"ticker": lse, "isin": isin},
                    f"London line {lse} ({meta.get('name') or 'no name'}) has a {isin[:2]} ISIN {isin}. "
                    "Overseas companies traded in London via depositary interests are legitimate; "
                    "otherwise the ISIN probably belongs to another instrument.",
                    "Check the ISIN against the LSE/issuer page and correct the instrument metadata.",
                    {"isin": isin, "name": meta.get("name")},
                )
            )
    for isin, lines in sorted(by_isin.items()):
        if len(lines) < 2:
            continue
        tickers = sorted(lines)
        issue = _issue(
            DUPLICATE_ISIN,
            isin,
            {"isin": isin, "tickers": tickers},
            f"ISIN {isin} is shared by {', '.join(tickers)}.",
            "Correct the ISIN of the instrument(s) it does not belong to; currency lines of one fund may share it.",
            {"names": {ticker: lines[ticker] for ticker in tickers}},
        )
        names = {name.strip().lower() for name in lines.values()}
        if len(names) == 1 and "" not in names:
            issue["severity"] = "low"
        issues.append(issue)
    return issues


# ─────── transactions: SELLs with unknown cost ───────


def sell_cost_issues(transactions: Iterable[Any]) -> List[Issue]:
    """One issue per owner/account whose SELLs have no matched cost (realised gains understated).

    A SELL counts when the Section 104 matcher left units unmatched (``unmatched_units > 0``)
    and found no cost at all (``cost_basis_gbp`` 0 or missing): usually a BUY or transfer-in
    that predates the transaction history.
    """
    sells: Dict[Tuple[str, str], int] = Counter()
    unknown: Dict[Tuple[str, str], List[Dict[str, Any]]] = defaultdict(list)
    for tx in transactions:
        if (tx.type or "").upper() != "SELL":
            continue
        key = (tx.owner, tx.account)
        sells[key] += 1
        if (tx.unmatched_units or 0) > 0 and not (tx.cost_basis_gbp or 0):
            unknown[key].append(
                {
                    "id": tx.id,
                    "date": tx.date,
                    "ticker": tx.ticker,
                    "units": tx.units if tx.units is not None else tx.shares,
                    "unmatched_units": tx.unmatched_units,
                    "proceeds_gbp": tx.proceeds_gbp,
                }
            )
    issues = []
    for (owner, account), rows in sorted(unknown.items()):
        rows.sort(key=lambda row: str(row["date"] or ""), reverse=True)
        tickers = sorted({str(row["ticker"]).upper() for row in rows if row["ticker"]})
        issues.append(
            _issue(
                SELL_UNKNOWN_COST_BASIS,
                f"{owner}:{account}",
                {"owner": owner, "account": account, "tickers": tickers},
                f"{len(rows)} of {sells[(owner, account)]} SELLs in {owner}/{account} have no cost basis, "
                "so their realised gains are not known.",
                "Add the missing BUY/TRANSFER_IN transactions (or an opening cost) for these tickers.",
                {"unknown_count": len(rows), "sell_count": sells[(owner, account)], "sells": rows},
            )
        )
    return issues


# ─────── holdings: unknown or zero booked cost ───────


def _number(value: Any) -> float:
    """``value`` as a float; 0.0 when missing or not a number (a bad row must not fail the check)."""
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _units(holding: Dict[str, Any]) -> float:
    return _number(holding.get("units"))


def _is_priceable(ticker: str) -> bool:
    """A ``SYMBOL.EXCHANGE`` ticker that is not a cash line (``CASH.N``, Pathward Financial, is priceable)."""
    symbol, sep, exchange = ticker.rpartition(".")
    return bool(sep and symbol and exchange) and not is_cash_ticker(ticker)


def cost_issue(owner: str, account: str, holding: Dict[str, Any], enriched: Dict[str, Any]) -> Optional[Issue]:
    """Classify one enriched holding's cost: None when booked, else unknown or derived-from-zero.

    ``UNKNOWN_COST_BASIS``: no booked cost and nothing to derive one from (the cost is a guess
    at today's price, ``cost_basis_source: unknown``, or zero), so its gain is unknown.
    ``ZERO_BOOK_COST``: no booked cost, but one was derived from the acquisition-date close.
    """
    if _number(holding.get("cost_basis_gbp")) > 0:
        return None
    ticker = str(enriched.get("ticker") or holding.get("ticker") or "").upper()
    source = enriched.get("cost_basis_source")
    effective = enriched.get("effective_cost_basis_gbp")
    entity = {"owner": owner, "account": account, "holding": ticker}
    preview = {"units": holding.get("units"), "cost_basis_source": source, "effective_cost_basis_gbp": effective}
    if is_cost_basis_unreliable(source) or not _number(effective) > 0:
        return _issue(
            UNKNOWN_COST_BASIS,
            f"{owner}:{account}:{ticker}",
            entity,
            f"Holding {ticker} in {owner}/{account} has no booked cost and none could be derived; "
            "its gain is unknown.",
            "Add cost_basis_gbp (or the acquisition date and BUY) from the broker statement.",
            preview,
        )
    return _issue(
        ZERO_BOOK_COST,
        f"{owner}:{account}:{ticker}",
        entity,
        f"Holding {ticker} in {owner}/{account} has no booked cost; £{effective} is an estimate "
        "from the acquisition-date price.",
        "Add the real cost_basis_gbp from the broker statement.",
        preview,
    )


def holding_cost_issues() -> List[Issue]:
    """Cost issues for every non-cash holding with units, priced from the cache only."""
    issues = []
    price_cache: Dict[str, float] = {}
    today = dt.date.today()
    with cache_only():
        for owner, account, holding in iter_holdings():
            ticker = str(holding.get("ticker") or "").strip().upper()
            if _units(holding) <= 0 or not _is_priceable(ticker):
                continue
            issue = cost_issue(owner, account, holding, enrich_holding(holding, today, price_cache))
            if issue is not None:
                issues.append(issue)
    return issues


# ─────── cached series: zero-volume spikes ───────


def spike_issue(ticker: str, exchange: str, raw: pd.DataFrame, guarded: pd.DataFrame) -> Optional[Issue]:
    """The rows the read-time spike guard dropped from ``raw``, as an issue; None if none were."""
    dropped = raw.loc[~raw.index.isin(guarded.index)]
    if dropped.empty:
        return None
    rows = [
        {
            "date": pd.Timestamp(row["Date"]).date().isoformat(),
            "close": float(row["Close"]),
            "source": None if pd.isna(row.get("Source")) else str(row.get("Source")),
        }
        for _, row in dropped.iterrows()
    ]
    return _issue(
        ZERO_VOLUME_SPIKE,
        f"{ticker}:{exchange}",
        {"ticker": ticker, "exchange": exchange},
        f"{len(rows)} zero-volume price spike(s) in stored {ticker}.{exchange} "
        f"({', '.join(row['date'] for row in rows)}); hidden at read time but still in storage.",
        "Remove or correct the rows in the stored series (Time Series editor or nestfeather-data).",
        {"dropped": rows},
    )


def series_spike_issues() -> List[Issue]:
    """Spike issues across every cached meta series (raw parquet, no fetch)."""
    issues = []
    for ticker, exchange in list_cached_meta_tickers():
        # A unique positional index lets spike_issue match the kept rows back to the raw ones.
        raw = load_cached_meta_timeseries_full(ticker, exchange).reset_index(drop=True)
        issue = spike_issue(ticker, exchange, raw, drop_zero_volume_spikes(raw, ticker=ticker, exchange=exchange))
        if issue is not None:
            issues.append(issue)
    return issues


# ─────── instrument proxies (#547) ───────

# A held instrument whose own prices start after this needs a proxy.daily, so daily
# backtests and stress tests can cover the 2008 crash.
PROXY_DAILY_CUTOFF = dt.date(2008, 1, 2)


def _meta_ticker(meta: Dict[str, Any]) -> str:
    ticker = str(meta.get("ticker") or "").strip().upper()
    exchange = str(meta.get("exchange") or "").strip().upper()
    if ticker and "." not in ticker and exchange:
        return f"{ticker}.{exchange}"
    return ticker


def invalid_proxy_issues(
    instruments: Iterable[Dict[str, Any]], known_tickers: Set[str], columns: FrozenSet[str]
) -> List[Issue]:
    """One issue per instrument whose ``proxy`` block fails nestfeather's ``validate_proxy``."""
    issues = []
    for meta in instruments:
        if not isinstance(meta, dict) or meta.get("proxy") is None:
            continue
        problems = proxy_problems(meta, known_tickers, columns)
        if not problems:
            continue
        ticker = _meta_ticker(meta)
        issues.append(
            _issue(
                INVALID_PROXY,
                ticker,
                {"ticker": ticker},
                f"{ticker} has an invalid proxy block, so backtests and stress tests ignore it: "
                f"{'; '.join(problems)}.",
                "Correct the proxy block in the instrument metadata (instruments/<EX>/<SYM>.json).",
                {"problems": problems, "proxy": meta.get("proxy")},
            )
        )
    return issues


def missing_proxy_parts(proxy: Any, first_own_date: Optional[dt.date]) -> List[str]:
    """Which of ``long_history``/``daily`` a held instrument's proxy lacks.

    ``long_history`` is always wanted; ``daily`` only when the instrument's own prices
    start after :data:`PROXY_DAILY_CUTOFF` (unknown when it has no stored series).
    """
    proxy = proxy if isinstance(proxy, dict) else {}
    missing = [] if proxy.get("long_history") else ["long_history"]
    if first_own_date is not None and first_own_date > PROXY_DAILY_CUTOFF and not proxy.get("daily"):
        missing.append("daily")
    return missing


def _missing_proxy_description(ticker: str, missing: List[str], first: Optional[str], rationale: Any) -> str:
    parts = []
    if "long_history" in missing:
        parts.append("no proxy.long_history, so long-run backtests have no annual returns for it")
    if "daily" in missing:
        parts.append(
            f"no proxy.daily while its own prices only start on {first} (after "
            f"{PROXY_DAILY_CUTOFF.isoformat()}), so daily backtests and stress tests before then lack it"
        )
    description = f"Held instrument {ticker} has {' and '.join(parts)}."
    if rationale:
        description += (
            " Its proxy rationale (preview.rationale) records why; where it says no proxy is needed or "
            "none fits, this is a known, accepted gap rather than an error."
        )
    return description


def missing_proxy_issue(
    ticker: str, proxy: Any, first_own_date: Optional[dt.date], held_in: List[str]
) -> Optional[Issue]:
    """The ``MISSING_PROXY`` issue for one held instrument, or None when nothing is missing."""
    missing = missing_proxy_parts(proxy, first_own_date)
    if not missing:
        return None
    first = first_own_date.isoformat() if first_own_date else None
    rationale = proxy.get("rationale") if isinstance(proxy, dict) else None
    return _issue(
        MISSING_PROXY,
        ticker,
        {"ticker": ticker},
        _missing_proxy_description(ticker, missing, first, rationale),
        "Add the missing part of the proxy block in instruments/<EX>/<SYM>.json, or leave it when the "
        "rationale accepts the gap.",
        {"missing": missing, "first_own_date": first, "held_in": held_in, "rationale": rationale},
    )


def first_own_date(ticker: str) -> Optional[dt.date]:
    """First date of the stored series for ``SYMBOL.EXCHANGE`` (Date column only); None if none."""
    symbol, _, exchange = ticker.rpartition(".")
    if not has_cached_meta_timeseries(symbol, exchange):
        return None
    frame = pd.read_parquet(meta_timeseries_cache_path(symbol, exchange), columns=["Date"])
    dates = pd.to_datetime(frame["Date"], errors="coerce").dropna()
    return None if dates.empty else dates.min().date()


def held_instruments() -> Dict[str, List[str]]:
    """``{SYMBOL.EXCHANGE: ["owner/account", ...]}`` for every non-cash holding with units."""
    held: Dict[str, List[str]] = defaultdict(list)
    for owner, account, holding in iter_holdings():
        ticker = str(holding.get("ticker") or "").strip().upper()
        where = f"{owner}/{account}"
        if _units(holding) > 0 and _is_priceable(ticker) and where not in held[ticker]:
            held[ticker].append(where)
    return dict(held)


def proxy_issues() -> List[Issue]:
    """``INVALID_PROXY`` for any instrument; ``MISSING_PROXY`` for held ones.

    An instrument with an invalid proxy is reported only as invalid. A held ticker with no
    metadata file is left to the backend's ``MISSING_METADATA``.
    """
    root = getattr(config, "data_root", None)
    columns = long_history_columns(Path(root) if root else None)
    issues = invalid_proxy_issues(list_instruments(), known_series_tickers(), columns)
    invalid = {issue["entity"]["ticker"] for issue in issues}
    for ticker, held_in in sorted(held_instruments().items()):
        meta = get_instrument_meta(ticker)
        if not meta or ticker in invalid:
            continue
        issue = missing_proxy_issue(ticker, meta.get("proxy"), first_own_date(ticker), held_in)
        if issue is not None:
            issues.append(issue)
    return issues


# ─────── roll-up ───────


def backend_issues() -> List[Issue]:
    """The backend's aggregated issue list (holdings + series), as served by /data-quality/issues."""
    return [issue.to_dict() for issue in aggregate_issues()]


CHECKS: Tuple[Tuple[str, Callable[[], List[Issue]]], ...] = (
    ("backend", backend_issues),
    ("holding_costs", holding_cost_issues),
    ("sell_costs", lambda: sell_cost_issues(load_all_transactions())),
    ("isins", lambda: isin_issues(list_instruments())),
    ("zero_volume_spikes", series_spike_issues),
    ("proxies", proxy_issues),
)


def collect_issues(checks: Iterable[Tuple[str, Callable[[], List[Issue]]]] = CHECKS) -> Tuple[List[Issue], List[Dict]]:
    """Run every check; return ``(issues, check_errors)``.

    A check that raises is reported in ``check_errors`` (and logged) instead of failing the
    whole report, so one broken source cannot hide the problems the others found.
    """
    issues: List[Issue] = []
    errors: List[Dict[str, str]] = []
    for name, check in checks:
        try:
            issues.extend(check())
        # Deliberately broad: any failure is surfaced to the caller in check_errors.
        except Exception as exc:  # noqa: BLE001
            logger.warning("Data quality check %s failed", name, exc_info=True)
            errors.append({"check": name, "error": f"{type(exc).__name__}: {exc}"})
    return issues, errors


def _entity_tickers(entity: Dict[str, Any]) -> set:
    names = {str(entity.get(key) or "").upper() for key in ("ticker", "holding")}
    if entity.get("ticker") and entity.get("exchange"):
        names.add(f"{entity['ticker']}.{entity['exchange']}".upper())
    names.update(str(t).upper() for t in entity.get("tickers") or [])
    names.discard("")
    return names | {name.rpartition(".")[0] for name in names if "." in name}


Holders = Dict[str, List[str]]


def _place_matches(place: str, filters: Dict[str, Optional[str]]) -> bool:
    """True when an ``owner/account`` holding place passes the owner and account filters."""
    owner, _, account = place.partition("/")
    values = {"owner": owner, "account": account}
    return all(not filters[key] or values[key].lower() == filters[key].lower() for key in values)


def _held_in_scope(entity: Dict[str, Any], filters: Dict[str, Optional[str]], holders: Holders) -> bool:
    """True when an instrument-level issue names a ticker held in the filtered owner/account."""
    tickers = _entity_tickers(entity)
    return any(
        ticker in tickers and any(_place_matches(place, filters) for place in places)
        for ticker, places in holders.items()
    )


def _matches(issue: Issue, filters: Dict[str, Optional[str]], holders: Optional[Holders] = None) -> bool:
    entity = issue.get("entity") or {}
    if filters["type"] and issue["type"] != filters["type"]:
        return False
    if filters["severity"] and issue["severity"] != filters["severity"]:
        return False
    if filters["owner"] or filters["account"]:
        if "owner" in entity or "account" in entity:
            for key in ("owner", "account"):
                if filters[key] and str(entity.get(key) or "").lower() != filters[key].lower():
                    return False
        # An instrument-level issue (ISIN, series, proxy) has no owner: keep it when the
        # filtered owner/account holds that instrument, so a per-owner report is not falsely clean.
        elif not _held_in_scope(entity, filters, holders or {}):
            return False
    return not filters["ticker"] or filters["ticker"].upper() in _entity_tickers(entity)


def _clean_filters(**raw: Optional[str]) -> Dict[str, Optional[str]]:
    """Blank filters count as omitted; an unknown type or severity is a ToolError, not "no issues"."""
    filters = {key: ((value or "").strip() or None) for key, value in raw.items()}
    if filters["type"]:
        filters["type"] = filters["type"].upper()
        if filters["type"] not in ISSUE_TYPES:
            raise ToolError(f"type must be one of {', '.join(ISSUE_TYPES)}; got {raw['type']!r}")
    if filters["severity"]:
        filters["severity"] = filters["severity"].lower()
        if filters["severity"] not in SEVERITIES:
            raise ToolError(f"severity must be one of {', '.join(SEVERITIES)}; got {raw['severity']!r}")
    return filters


def build_report(
    issues: List[Issue],
    check_errors: List[Dict],
    filters: Dict[str, Optional[str]],
    limit: int,
    holders: Optional[Holders] = None,
) -> Dict[str, Any]:
    """Filter, count and cap ``issues``: high severity first, then by type and id.

    ``holders`` (``held_instruments()`` output) lets an owner/account filter keep the
    instrument-level issues for instruments held there.
    """
    matching = sorted(
        (issue for issue in issues if _matches(issue, filters, holders)),
        key=lambda issue: (_SEVERITY_RANK.get(issue["severity"], len(SEVERITIES)), issue["type"], issue["id"]),
    )
    returned = matching[: max(1, min(limit, MAX_LIMIT))]
    report: Dict[str, Any] = {
        "total_count": len(matching),
        "returned": len(returned),
        "truncated": len(matching) > len(returned),
        "counts_by_type": dict(sorted(Counter(issue["type"] for issue in matching).items())),
        "counts_by_severity": {s: n for s in SEVERITIES if (n := sum(i["severity"] == s for i in matching))},
        "issues": returned,
    }
    if check_errors:
        report["check_errors"] = check_errors
    return report


def _holders_index() -> Tuple[Holders, List[Dict]]:
    """``(held_instruments(), check_errors)``: a failure is reported, not raised, like a check's."""
    try:
        return held_instruments(), []
    # Deliberately broad, as in collect_issues: the failure is surfaced in check_errors.
    except Exception as exc:  # noqa: BLE001
        logger.warning("Data quality holdings index failed", exc_info=True)
        return {}, [{"check": "held_instruments", "error": f"{type(exc).__name__}: {exc}"}]


def get_data_quality_report(
    type: Optional[str] = None,  # noqa: A002 - matches GET /data-quality/issues
    severity: Optional[str] = None,
    owner: Optional[str] = None,
    account: Optional[str] = None,
    ticker: Optional[str] = None,
    limit: int = DEFAULT_LIMIT,
) -> Dict[str, Any]:
    """One roll-up of known data problems: answers "is my data trustworthy?" before trusting a number.

    Read-only; never fetches prices. Combines the app's data-quality issues (WRONG_EXCHANGE,
    UNRESOLVED_TICKER, MISSING_SERIES, STALE_SERIES, UNTRACKED_STALE_SERIES, GAPS, DUPLICATES,
    OUTLIERS, MISSING_METADATA, TICKER_MISMATCH, IMPLAUSIBLE_BOOK_COST, MISSING_ASSET_CLASS) with
    UNKNOWN_COST_BASIS and ZERO_BOOK_COST (holdings without a booked cost),
    SELL_UNKNOWN_COST_BASIS (per owner/account: SELLs with no matched cost, so realised gains
    are wrong), DUPLICATE_ISIN, FOREIGN_ISIN_LSE (a .L line with a non-UK/IE/LU/Channel
    Islands ISIN), ZERO_VOLUME_SPIKE (bad stored price rows), INVALID_PROXY (an instrument's
    proxy block fails validation, so it is ignored) and MISSING_PROXY (a held instrument has no
    proxy.long_history, or its own prices start after 2008-01-02 with no proxy.daily; preview
    gives missing, first_own_date, held_in and the proxy rationale, which may already accept
    the gap). For one series' staleness detail use get_data_freshness.

    Optional filters: ``type`` (one of the above), ``severity`` (high, medium, low), ``owner``,
    ``account`` (holding/account issues for them, plus instrument issues such as ISINs, series
    and proxies for instruments held there), ``ticker`` (e.g. ``VHYL.L`` or ``VHYL``).
    ``limit`` caps the issues returned (default 50, max 500).

    Returns ``{total_count, returned, truncated, counts_by_type, counts_by_severity,
    issues}``; counts cover ALL matching issues, high severity first. Each issue is ``{id,
    type, severity, entity, description, suggested_fix, preview, fixable}``. ``check_errors``
    (``[{check, error}]``) lists any check that failed, so missing results are never silent.
    """

    filters = _clean_filters(type=type, severity=severity, owner=owner, account=account, ticker=ticker)
    issues, check_errors = collect_issues()
    holders: Holders = {}
    if filters["owner"] or filters["account"]:
        holders, index_errors = _holders_index()
        check_errors.extend(index_errors)
    return build_report(issues, check_errors, filters, limit, holders)


def register_data_quality_tools(server: Any) -> None:
    """Register ``get_data_quality_report`` on ``server``."""

    server.tool()(get_data_quality_report)
