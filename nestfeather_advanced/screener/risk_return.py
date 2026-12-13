"""Per-instrument risk and return over trailing windows (leonarduk/NestFeather#724).

For each ticker and each trailing window (3, 5 and 10 years by default) this reports the
annualised total return, annualised volatility, Sharpe ratio and maximum drawdown, in GBP
and in the listing's own currency. It answers "which instruments paid best for the risk
taken", held or not.

Series come from the stored data root through the backtest loaders
(:mod:`nestfeather_advanced.mcp_server.backtest_series`), so they get the same cleaning: pence/pound
switches undone, one-day reverting spikes dropped, implausible dividends ignored, and
dividends reinvested on their ex-dates. Method choices:

- **Volatility from weekly (Friday) returns**, annualised by sqrt(52). The stored FX rates are
  not fixed at the New York close, so daily GBP returns of a US listing carry FX timing noise:
  SPY's daily-return volatility in GBP read 19.9% against 16.2% weekly, while VUSA.L (the same
  index quoted in London) read 14.7%. Weekly returns remove most of that noise.
- **Risk-free rate** is the mean Bank of England Bank Rate over the window, for both currency
  bases.
- **Return** is the geometric annualised change of the total-return index from the last value
  on or before the window start to the last stored value.
- A window is reported only when the stored history starts within ``START_GRACE`` of its start.

Nothing is fetched unless ``fetch_missing`` is set: then up to ``max_fetch`` tickers with no
stored prices are fetched through the backend's normal timeseries path, which stores prices and
dividends in the data root, so the next call reads them from storage.
"""

from __future__ import annotations

import logging
import math
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, Iterable, List, Optional, Tuple

import numpy as np
import pandas as pd
from backend.common.instruments import get_instrument_meta
from backend.config import config
from backend.timeseries.cache import load_meta_timeseries, map_in_caller_context

from nestfeather_advanced.mcp_server import backtest_series as series
from nestfeather_advanced.mcp_server.backtest_tools import series_basis
from nestfeather_advanced.screener import failure_reason
from nestfeather_advanced.screener.universes import UNIVERSES

logger = logging.getLogger(__name__)

DEFAULT_YEARS = (3, 5, 10)
MAX_YEARS = 20
START_GRACE = pd.Timedelta(days=10)
WEEKS_PER_YEAR = 52
DAYS_PER_YEAR = 365.25
# A series whose last close is this far behind the newest one is flagged as stale.
STALE_AFTER = pd.Timedelta(days=7)
# A daily move this large that survives cleaning is reported for a manual check.
BIG_MOVE = 0.40
FETCH_WORKERS = 4
# Upper bound on provider fetches in one call, so a cold universe cannot block a call for minutes.
MAX_FETCH = 50
# A ticker given without an exchange is taken as a US listing (the frontend's S&P 500 list is bare).
DEFAULT_EXCHANGE = "N"
# Listing currency assumed when no instrument metadata is stored.
EXCHANGE_CURRENCY = {"L": "GBP", "N": "USD", "TO": "CAD", "DE": "EUR"}
METHOD = (
    "Total return (dividends reinvested where stored); volatility = std of weekly (Friday) returns x sqrt(52); "
    "Sharpe = (annualised return - mean Bank Rate over the window) / volatility; max drawdown on the daily "
    "total-return index. Local-currency figures use the same Bank Rate. Past figures, not forecasts."
)
_BASIS_NAMES = {"total_return": "total", "partial": "partial", "price_only": "price"}


def normalise_years(years: Optional[Iterable[int]]) -> List[int]:
    """Sorted, de-duplicated window lengths in whole years; ``ValueError`` on anything else."""
    if years is None:
        return list(DEFAULT_YEARS)
    values = list(years)
    if not values:
        raise ValueError("years must list at least one window, e.g. [3, 5, 10]")
    out = set()
    for value in values:
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_YEARS:
            raise ValueError(f"years must be whole numbers from 1 to {MAX_YEARS}, got {value!r}")
        out.add(value)
    return sorted(out)


def listing_currency(ticker: str, meta: Dict[str, Any]) -> Tuple[Optional[str], str]:
    """``(currency, source)``: the stored metadata's quote currency, else the exchange's usual one."""
    currency = str(meta.get("currency") or "").strip()
    if currency:
        return currency, "metadata"
    exchange = ticker.rsplit(".", 1)[-1].upper()
    return EXCHANGE_CURRENCY.get(exchange), "exchange_default"


def _window_start(end: pd.Timestamp, years: int) -> pd.Timestamp:
    return end - pd.DateOffset(years=years)


def _round(value: float, places: int = 4) -> Optional[float]:
    return None if value is None or not math.isfinite(value) else round(float(value), places)


def window_metrics(
    index: pd.Series, start: pd.Timestamp, end: pd.Timestamp, risk_free: Optional[float]
) -> Optional[Dict]:
    """Return, volatility, Sharpe and max drawdown of ``index`` over ``start``..``end``.

    ``None`` when the index does not reach back to ``start`` (within ``START_GRACE``) or has
    too few weeks for a volatility. ``sharpe`` is ``None`` when ``risk_free`` is unknown.
    """
    index = index.dropna()
    if index.empty or index.index[0] > start + START_GRACE:
        return None
    before = index[index.index <= start]
    base_day = before.index[-1] if not before.empty else index.index[0]
    span = index[(index.index >= base_day) & (index.index <= end)]
    if len(span) < 2:
        return None
    years = (span.index[-1] - base_day).days / DAYS_PER_YEAR
    weekly = span.resample("W-FRI").last().dropna().pct_change().dropna()
    if years <= 0 or len(weekly) < 8:
        return None
    annual = (span.iloc[-1] / span.iloc[0]) ** (1 / years) - 1
    volatility = float(weekly.std(ddof=1) * math.sqrt(WEEKS_PER_YEAR))
    drawdown = float((span / span.cummax() - 1).min())
    sharpe = (annual - risk_free) / volatility if volatility > 0 and risk_free is not None else float("nan")
    return {
        "return": _round(annual),
        "volatility": _round(volatility),
        "sharpe": _round(sharpe, 3),
        "max_drawdown": _round(drawdown),
    }


class _RiskFree:
    """Mean Bank Rate (as a fraction) over a window, cached by window.

    ``None`` for a window with no stored Bank Rate: Sharpe ratios are then left out (and
    ``missing_windows`` records it) rather than failing the whole call.
    """

    def __init__(self) -> None:
        self._cache: Dict[Tuple[pd.Timestamp, pd.Timestamp], Optional[float]] = {}
        self.missing_windows = False

    def __call__(self, start: pd.Timestamp, end: pd.Timestamp) -> Optional[float]:
        key = (start, end)
        if key not in self._cache:
            try:
                rate = series.bank_rate_percent(series.business_days(start, end)).dropna()
            except ValueError:  # nothing stored at all
                rate = pd.Series(dtype=float)
            self._cache[key] = float(rate.mean()) / 100.0 if not rate.empty else None
            self.missing_windows = self.missing_windows or rate.empty
        return self._cache[key]


def _load_index(ticker: str, meta: Dict[str, Any]) -> Optional[series.Loaded]:
    """The ticker's stored total-return index in its own quote units (no FX), or ``None``.

    The spec's ``currency="GBP"`` is deliberate: it tells ``price_series`` not to convert, so
    the index stays in quote units and ``_in_gbp`` converts it once with the real currency.
    A pence (GBX) series needs no conversion either, since only ratios of it are used.
    A commodity pays no income, so its basis is total return without any dividend record,
    as in ``backtest_portfolio``.
    """
    income = str(meta.get("asset_class") or "").lower() != "commodity"
    spec = series.SeriesSpec(ticker, str(meta.get("name") or ticker), series.PRICE, currency="GBP", income=income)
    found = series.price_series(spec)
    return found if found is not None and not found.index.dropna().empty else None


def _load_all(tickers: List[str], metas: Dict[str, Dict[str, Any]], loaded: Dict[str, series.Loaded]) -> List[str]:
    """Add each stored ticker's index to ``loaded``; returns the tickers with nothing stored."""
    missing = []
    for ticker in tickers:
        found = _load_index(ticker, metas[ticker])
        if found is None:
            missing.append(ticker)
        else:
            loaded[ticker] = found
    return missing


def _fetch(tickers: List[str], years: int) -> Tuple[List[str], List[str]]:
    """Fetch and store history for ``tickers``: ``(stored, notes)``, a note per ticker that failed.

    ``load_meta_timeseries`` is called with the explicit exchange, which is what it stores
    under; it does not re-resolve the exchange from another listing's metadata.
    """
    days = int(years * DAYS_PER_YEAR) + 30

    def one(ticker: str) -> Tuple[str, Optional[str]]:
        symbol, exchange = ticker.rsplit(".", 1)
        try:
            load_meta_timeseries(symbol, exchange, days)
        except Exception as exc:  # one bad ticker must not sink the batch; it is reported in notes
            logger.warning("risk_return: fetch failed for %s: %s", ticker, failure_reason(exc))
            return ticker, f"{ticker}: fetch failed ({type(exc).__name__}: {failure_reason(exc)})"
        if series.load_closes(symbol, exchange).empty:
            if not _has_usable_metadata(ticker):
                return (
                    ticker,
                    f"{ticker}: no instrument metadata, so the backend will not fetch it; add it with add_instrument",
                )
            return ticker, f"{ticker}: the price provider returned no history"
        return ticker, None

    with ThreadPoolExecutor(max_workers=FETCH_WORKERS) as pool:
        results = list(map_in_caller_context(pool, one, tickers))
    return [t for t, problem in results if problem is None], [p for _, p in results if p]


def _has_usable_metadata(ticker: str) -> bool:
    """Whether the backend will fetch ``ticker``: it skips one whose metadata is missing or only a stub."""
    meta = get_instrument_meta(ticker) or {}
    return any(value not in (None, "") for key, value in meta.items() if key not in ("ticker", "exchange", "name"))


def _normalise_tickers(tickers: Iterable[str]) -> Dict[str, str]:
    """``{ticker: as_requested}`` in request order; a bare symbol is taken as a US listing."""
    out: Dict[str, str] = {}
    for raw in tickers:
        requested = str(raw or "").strip()
        ticker = requested.upper()
        if not ticker or ticker.startswith(".") or ticker.endswith("."):
            raise ValueError(f"tickers must be SYMBOL.EXCHANGE (e.g. VUSA.L, SPY.N) or a US symbol, got {raw!r}")
        if "." not in ticker:
            ticker = f"{ticker}.{DEFAULT_EXCHANGE}"
        out.setdefault(ticker, requested)
    return out


def _fetch_missing(
    missing: List[str],
    metas: Dict[str, Dict[str, Any]],
    loaded: Dict[str, series.Loaded],
    max_fetch: int,
    years: int,
) -> Tuple[List[str], List[str], List[str]]:
    """Fetch up to ``max_fetch`` of ``missing`` into storage and load them: ``(fetched, missing, notes)``."""
    if config.offline_mode:
        return [], missing, ["offline mode is on, so nothing was fetched"]
    batch = missing[:max_fetch]
    fetched, notes = _fetch(batch, years)
    _load_all(fetched, metas, loaded)
    if len(missing) > len(batch):
        notes.append(
            f"{len(missing) - len(batch)} ticker(s) were over max_fetch and not tried; call again for the next batch"
        )
    return fetched, [t for t in missing if t not in loaded], notes


def _big_moves(ticker: str, local: pd.Series, since: pd.Timestamp) -> List[str]:
    """A note listing daily moves over ``BIG_MOVE`` since ``since`` that survived cleaning, if any."""
    moves = local.pct_change()
    big = moves[(moves.abs() > BIG_MOVE) & (moves.index > since)]
    if big.empty:
        return []
    shown = ", ".join(f"{day.date()} {move:+.0%}" for day, move in big.head(5).items())
    more = f" and {len(big) - 5} more" if len(big) > 5 else ""
    return [f"{ticker}: {len(big)} daily move(s) over {BIG_MOVE:.0%} ({shown}{more}); check they are real events"]


def _in_gbp(ticker: str, local: pd.Series, currency: Optional[str], notes: List[str]) -> Optional[pd.Series]:
    """``local`` converted to GBP (appending what was done to ``notes``); ``None`` when it cannot be."""
    if currency is None:
        notes.append(f"{ticker}: quote currency unknown, so no GBP figures")
        return None
    if currency in series.NO_FX_CURRENCIES:
        return local
    try:
        gbp, fx_notes = series.to_gbp(local, currency, ticker)
    except ValueError as exc:
        notes.append(str(exc))
        return None
    notes.extend(fx_notes)
    return gbp


def _row(
    ticker: str,
    requested: str,
    meta: Dict[str, Any],
    loaded: series.Loaded,
    years: List[int],
    risk_free: _RiskFree,
    newest: pd.Timestamp,
) -> Dict[str, Any]:
    local = loaded.index.dropna()
    currency, currency_source = listing_currency(ticker, meta)
    notes = list(loaded.notes)
    gbp = _in_gbp(ticker, local, currency, notes)
    end = local.index[-1]
    if newest - end > STALE_AFTER:
        notes.append(f"{ticker}: last stored close {end.date()} is behind the newest ({newest.date()})")
    windows: Dict[str, Optional[Dict[str, Any]]] = {}
    for years_back in years:
        start = _window_start(end, years_back)
        rf = risk_free(start, end)
        local_m = window_metrics(local, start, end, rf)
        if local_m is None:
            windows[str(years_back)] = None
            continue
        gbp_m = window_metrics(gbp, start, end, rf) if gbp is not None else None
        windows[str(years_back)] = {"gbp": gbp_m, "local": local_m}
    longest = _window_start(end, max(years))
    notes.extend(_big_moves(ticker, local, longest))
    basis, _ = series_basis(
        loaded.spec, loaded.first_dividend, max(longest, local.index[0]), end, loaded.confirmed_from
    )
    return {
        "ticker": ticker,
        "requested": requested,
        "name": str(meta["name"]) if meta.get("name") else None,
        "currency": currency,
        "currency_source": currency_source,
        "return_basis": _BASIS_NAMES.get(basis, basis),
        "first_date": local.index[0].date().isoformat(),
        "last_date": end.date().isoformat(),
        "windows": windows,
        "notes": notes,
    }


def risk_return_for_tickers(
    tickers: List[str],
    years: Optional[List[int]] = None,
    fetch_missing: bool = False,
    max_fetch: int = 25,
) -> Dict[str, Any]:
    """Risk and return for ``tickers`` over each of ``years`` (see the module docstring).

    ``tickers`` are ``SYMBOL.EXCHANGE``; a bare symbol is taken as a US listing (``.N``).
    Returns ``{as_of, risk_free, method, rows, missing, pending, fetched, notes}``; ``pending``
    is how many tickers have no stored history yet (``len(missing)``). ``rows`` keep the
    request order; each has ``ticker`` (normalised), ``requested`` (as passed) and
    ``windows[str(years)] = {"gbp": {...} | None, "local": {...}}``, or ``None`` when the
    stored history does not cover that window. All rates are fractions. ``max_fetch`` is
    at most ``MAX_FETCH``.
    """
    windows = normalise_years(years)
    symbols = _normalise_tickers(tickers)
    if isinstance(max_fetch, bool) or not isinstance(max_fetch, int) or not 0 <= max_fetch <= MAX_FETCH:
        raise ValueError(f"max_fetch must be a whole number from 0 to {MAX_FETCH}, got {max_fetch!r}")

    metas = {ticker: get_instrument_meta(ticker) or {} for ticker in symbols}
    loaded: Dict[str, series.Loaded] = {}
    missing = _load_all(symbols, metas, loaded)
    fetched: List[str] = []
    notes: List[str] = []
    if fetch_missing and missing:
        fetched, missing, notes = _fetch_missing(missing, metas, loaded, max_fetch, max(windows))
    if not loaded:
        return {
            "as_of": None,
            "risk_free": {},
            "method": METHOD,
            "rows": [],
            "missing": missing,
            "pending": len(missing),
            "fetched": fetched,
            "notes": notes,
        }

    newest = max(item.index.dropna().index[-1] for item in loaded.values())
    risk_free = _RiskFree()
    rows = [_row(t, symbols[t], metas[t], loaded[t], windows, risk_free, newest) for t in symbols if t in loaded]
    rates = {str(y): _round(risk_free(_window_start(newest, y), newest)) for y in windows}
    if risk_free.missing_windows:
        notes.append("no Bank Rate is stored for some windows, so their Sharpe ratios are left out")
    return {
        "as_of": newest.date().isoformat(),
        "risk_free": rates,
        "method": METHOD,
        "rows": rows,
        "missing": missing,
        "pending": len(missing),
        "fetched": fetched,
        "notes": notes,
    }


def instrument_risk_return(ticker: str, years: Optional[List[int]] = None) -> Optional[Dict[str, Any]]:
    """One ticker's row from :func:`risk_return_for_tickers` (stored data only); ``None`` if nothing is stored."""
    rows = risk_return_for_tickers([ticker], years)["rows"]
    return rows[0] if rows else None


def min_sharpe(row: Dict[str, Any], years: List[int], basis: str = "gbp") -> Optional[float]:
    """Lowest Sharpe across ``years`` for one row; ``None`` unless every window has one."""
    values = []
    for years_back in years:
        window = row["windows"].get(str(years_back))
        metrics = window.get(basis) if window else None
        if not metrics or metrics.get("sharpe") is None:
            return None
        values.append(metrics["sharpe"])
    return float(np.min(values))


# -- screening (``screen_risk_adjusted``) --

MAX_SCREEN_TICKERS = 600
MAX_LIMIT = 200
COMBINED_UNIVERSES = {"ftse350": ("ftse100", "ftse250")}


def universe_names() -> List[str]:
    return sorted([*UNIVERSES, *COMBINED_UNIVERSES])


def resolve_universe(name: str) -> List[Tuple[str, str]]:
    """``(ticker, name)`` pairs of a named universe; ``ValueError`` listing the names when unknown."""
    key = str(name or "").strip().lower()
    parts = COMBINED_UNIVERSES.get(key, (key,))
    if any(part not in UNIVERSES for part in parts):
        raise ValueError(f"unknown universe {name!r}; choose one of {', '.join(universe_names())}")
    return [pair for part in parts for pair in UNIVERSES[part]]


def _screen_targets(tickers: Optional[List[str]], universe: Optional[str]) -> Tuple[List[str], Dict[str, str]]:
    """The tickers to screen and any names the universe supplies; exactly one source is allowed."""
    has_tickers = tickers is not None and len(tickers) > 0
    has_universe = universe is not None and str(universe).strip() != ""
    if has_tickers == has_universe:
        raise ValueError("pass exactly one of tickers or universe")
    if has_universe:
        pairs = resolve_universe(str(universe))
        return [ticker for ticker, _ in pairs], dict(pairs)
    if not isinstance(tickers, list) or not all(isinstance(t, str) for t in tickers):
        raise ValueError("tickers must be an array of strings")
    symbols = list(_normalise_tickers(tickers))
    if len(symbols) > MAX_SCREEN_TICKERS:
        raise ValueError(f"at most {MAX_SCREEN_TICKERS} tickers per call, got {len(symbols)}")
    return symbols, {}


def _screen_options(
    years: Optional[List[int]], currency: str, rank_by: Any, max_drawdown: Optional[float], limit: int
) -> Tuple[List[int], str, Optional[int], int]:
    """Validated ``(windows, basis, rank_window, display_window)``; ``rank_window`` None means "min"."""
    windows = normalise_years(years)
    basis = str(currency or "").strip().lower()
    if basis not in ("gbp", "local"):
        raise ValueError(f"currency must be 'GBP' or 'local', got {currency!r}")
    key = str(rank_by).strip().lower().removesuffix("y")
    if key == "min":
        rank_window = None
    elif key.isdigit() and int(key) in windows:
        rank_window = int(key)
    else:
        raise ValueError(f"rank_by must be 'min' or one of the requested years {windows}, got {rank_by!r}")
    if max_drawdown is not None and not -1.0 <= float(max_drawdown) <= 0.0:
        raise ValueError(f"max_drawdown is a fraction from -1 to 0 (e.g. -0.3 for a 30% fall), got {max_drawdown!r}")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_LIMIT:
        raise ValueError(f"limit must be between 1 and {MAX_LIMIT}, got {limit!r}")
    return windows, basis, rank_window, rank_window or max(windows)


def _screen_row(
    row: Dict[str, Any], basis: str, windows: List[int], rank_window: Optional[int], display: int
) -> Optional[Dict[str, Any]]:
    """One result row, or ``None`` when the ranking value is unavailable."""
    if rank_window is None:
        key = min_sharpe(row, windows, basis)
    else:
        window = row["windows"].get(str(rank_window))
        key = ((window or {}).get(basis) or {}).get("sharpe")
    if key is None:
        return None
    shown = (row["windows"].get(str(display)) or {}).get(basis) or {}
    sharpe_by_window = {}
    for years_back in windows:
        metrics = (row["windows"].get(str(years_back)) or {}).get(basis)
        sharpe_by_window[f"{years_back}y"] = metrics.get("sharpe") if metrics else None
    return {
        "ticker": row["ticker"],
        "name": row["name"],
        "rank_value": key,
        "sharpe": sharpe_by_window,
        "return": shown.get("return"),
        "volatility": shown.get("volatility"),
        "max_drawdown": shown.get("max_drawdown"),
        "currency": row["currency"],
        "return_basis": row["return_basis"],
        "notes": row["notes"],
    }


def screen_risk_return(
    tickers: Optional[List[str]] = None,
    universe: Optional[str] = None,
    years: Optional[List[int]] = None,
    currency: str = "GBP",
    rank_by: Any = "min",
    min_sharpe_value: Optional[float] = None,
    max_drawdown: Optional[float] = None,
    limit: int = 25,
    fetch_missing: bool = False,
    max_fetch: int = 25,
) -> Dict[str, Any]:
    """Rank ``tickers`` or a named ``universe`` by Sharpe ratio, best first (see ``screen_risk_adjusted``)."""
    symbols, names = _screen_targets(tickers, universe)
    windows, basis, rank_window, display = _screen_options(years, currency, rank_by, max_drawdown, limit)
    data = risk_return_for_tickers(symbols, windows, fetch_missing=fetch_missing, max_fetch=max_fetch)
    results, not_covered = [], 0
    for row in data["rows"]:
        # A universe's curated name beats the stored provider name (often truncated for London ETFs).
        row["name"] = names.get(row["ticker"]) or row["name"]
        item = _screen_row(row, basis, windows, rank_window, display)
        if item is None:
            not_covered += 1
            continue
        if min_sharpe_value is not None and item["rank_value"] < min_sharpe_value:
            continue
        if max_drawdown is not None and (item["max_drawdown"] is None or item["max_drawdown"] < max_drawdown):
            continue
        results.append(item)
    results.sort(key=lambda item: item["rank_value"], reverse=True)
    return {
        "as_of": data["as_of"],
        "currency": basis.upper() if basis == "gbp" else "local",
        "rank_by": "min" if rank_window is None else f"{rank_window}y",
        "metrics_window": f"{display}y",
        "risk_free": data["risk_free"],
        "method": data["method"],
        "screened": len(symbols),
        "matched": len(results),
        "not_covered": not_covered,
        "results": results[:limit],
        "missing": data["missing"],
        "pending": data["pending"],
        "fetched": data["fetched"],
        "notes": data["notes"],
    }
