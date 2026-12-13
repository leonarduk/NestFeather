"""Per-instrument valuation profile: multiples, NAV, income, gearing, benchmark and risk.

Builds on :func:`nestfeather_advanced.screener.fetch_fundamentals` (Yahoo Finance, Alpha
Vantage fallback) and the app's cached price history. It adds:

* **NAV and premium/discount** for investment trusts. No free source publishes
  daily UK trust NAVs through an API (the AIC and Morningstar only show them on
  web pages), so the NAV is, in order of preference:

  1. ``nav_per_share`` recorded in the instrument metadata (e.g. copied from the
     trust's latest NAV announcement, or written by
     :mod:`nestfeather_advanced.screener.nav_refresh` from the manager's published
     NAV), with ``nav_currency``/``nav_as_of``;
  2. the provider's book value per share -- for an investment trust that *is*
     its last reported NAV, published with its half-year/quarterly accounts.

  Book value is only treated as NAV for instruments whose metadata type marks
  them as a closed-end fund; for an operating company it is just book value
  and ``pb_ratio`` already covers it.

  Trust NAVs move daily, so every NAV carries its age and a ``status``:
  ``current`` (dated within the configurable ``nav_max_age_days``), ``stale``
  (older) or ``undated`` (no usable date, as for most provider book values).
  A stale or undated NAV's premium/discount is unreliable, and says so.
* **Benchmark reference**: the metadata ``benchmark`` if set, otherwise a
  default by listing exchange. It is a comparison reference, not a claim of
  index membership.
* **Benchmark reference**: the metadata ``benchmark`` if set, otherwise an
  equity index chosen by listing exchange -- but only for instruments that are
  (or are assumed to be) equities. A bond, cash or commodity fund, or a fund
  whose asset class cannot be told, gets no default benchmark: comparing it
  with the stock market would be misleading, so beta and relative strength are
  left empty with a note saying why. It is a comparison reference, not a claim
  of index membership.
* **Income** from the provider's dividend yield; when the provider has none (or
  reports 0) the trailing-12-month dividends stored with the app's price
  history are divided by the price instead (``dividend_yield_source`` says
  which). Yahoo reports a 0.0 yield for some paying trusts (SJG.L).
* **No P/E for closed-end funds**: an investment trust's "earnings" include
  gains on its portfolio, so a trailing or forward P/E is not a valuation
  multiple; both are null for them, with a warning quoting the provider value.
* **Risk** from up to five years of daily closes: annualised volatility, beta
  against the benchmark (weekly returns) and maximum drawdown.
* **Data quality**: stale price series, suspect one-day moves (likely data
  artefacts) and implausible provider values, so the numbers are never shown
  without their caveats.

Every value a source does not provide is ``None``; nothing is estimated or
filled in. Ratios and percentages are fractions (0.05 = 5%).
"""

from __future__ import annotations

import re
from datetime import date, timedelta
from typing import Any, Callable, Dict, List, Optional

import numpy as np
import pandas as pd
import yfinance as yf
from pydantic import BaseModel, Field

from backend.common.instruments import get_instrument_meta
from backend.common.ticker_utils import canonical_ticker
from backend.timeseries.corporate_actions import DIVIDEND, load_corporate_actions

from nestfeather_advanced.screener import (
    MINOR_CURRENCIES,
    Fundamentals,
    _current_config,
    _yahoo_symbol,
    failure_reason,
    fetch_fundamentals,
)

HISTORY_DAYS = 5 * 365
VOLATILITY_DAYS = 365
BETA_YEARS = 3
MIN_BETA_WEEKS = 52
MIN_VOLATILITY_RETURNS = 60
TRADING_DAYS_PER_YEAR = 252
# A paying instrument yielding under 0.1% is almost always a pence/pounds slip.
MIN_PLAUSIBLE_DIVIDEND_YIELD = 0.001
# A close older than this many calendar days (a long weekend plus slack) is stale.
STALE_PRICE_DAYS = 4
# A one-day move this large is far more often a bad print or a pence/pounds
# mix-up than a real move; it is flagged, not removed.
SUSPECT_MOVE = 0.5
MAX_SUSPECT_MOVES_LISTED = 5
# Default limit on a NAV's age, overridable with the ``nav_max_age_days``
# config setting. UK trusts announce NAVs daily, weekly or at least monthly, so
# a NAV older than a month has missed at least one announcement.
DEFAULT_NAV_MAX_AGE_DAYS = 31
NAV_STATUSES = ("current", "stale", "undated")

CLOSED_END_TYPES = frozenset(
    {
        "investment trust",
        "investment company",
        "closed-end fund",
        "closed end fund",
        "closedendfund",
        "vct",
    }
)

# Default comparison benchmark per listing exchange, as tickers the app's price
# cache can load (ETFs that track the index, so their history is always there).
DEFAULT_BENCHMARKS: Dict[str, Dict[str, str]] = {
    "L": {"ticker": "FTAL.L", "name": "FTSE All-Share (SPDR FTAL ETF)"},
    "N": {"ticker": "VUSA.L", "name": "S&P 500 (Vanguard VUSA ETF)"},
    "O": {"ticker": "VUSA.L", "name": "S&P 500 (Vanguard VUSA ETF)"},
    "OQ": {"ticker": "VUSA.L", "name": "S&P 500 (Vanguard VUSA ETF)"},
    "NASDAQ": {"ticker": "VUSA.L", "name": "S&P 500 (Vanguard VUSA ETF)"},
    "NYSE": {"ticker": "VUSA.L", "name": "S&P 500 (Vanguard VUSA ETF)"},
    "US": {"ticker": "VUSA.L", "name": "S&P 500 (Vanguard VUSA ETF)"},
}
GLOBAL_BENCHMARK = {"ticker": "VWRL.L", "name": "FTSE All-World (Vanguard VWRL ETF)"}

# Regional equity benchmark for an investment trust's AIC sector (``aic.sector`` in its
# metadata), used before the exchange default so a Japan or emerging-markets trust is not
# compared with UK shares (nestfeather-advanced#735). Every ticker is an ETF whose stored history
# the price cache already holds. Sectors not listed (UK, specialist, property, debt, ...)
# fall through to the exchange default or, for non-equity classes, to no benchmark.
_JAPAN = {"ticker": "VJPN.L", "name": "FTSE Japan (Vanguard VJPN ETF)"}
_ASIA_PACIFIC = {"ticker": "VAPX.L", "name": "FTSE Developed Asia Pacific ex Japan (Vanguard VAPX ETF)"}
_EUROPE = {"ticker": "VERX.L", "name": "FTSE Developed Europe ex UK (Vanguard VERX ETF)"}
_NORTH_AMERICA = {"ticker": "VUSA.L", "name": "S&P 500 (Vanguard VUSA ETF)"}
AIC_SECTOR_BENCHMARKS: Dict[str, Dict[str, str]] = {
    "japan": _JAPAN,
    "japanese smaller companies": _JAPAN,
    "asia pacific": _ASIA_PACIFIC,
    "asia pacific equity income": _ASIA_PACIFIC,
    "asia pacific smaller companies": _ASIA_PACIFIC,
    "china / greater china": {"ticker": "HMCH.L", "name": "MSCI China (HSBC HMCH ETF)"},
    "europe": _EUROPE,
    "european smaller companies": _EUROPE,
    "global emerging markets": {"ticker": "VFEM.L", "name": "FTSE Emerging Markets (Vanguard VFEM ETF)"},
    "global": GLOBAL_BENCHMARK,
    "global equity income": GLOBAL_BENCHMARK,
    "global smaller companies": GLOBAL_BENCHMARK,
    "north america": _NORTH_AMERICA,
    "north american smaller companies": _NORTH_AMERICA,
}

# Asset classification, for deciding whether an equity default benchmark fits.
# Instrument metadata does not reliably record an asset class yet, and its
# ``sector`` is often wrong for funds (equity ETFs tagged "Fixed Income", a gilt
# ETF tagged "Real Estate"), so a fund's name is trusted over its sector.
EQUITY = "equity"
# Recorded ``asset_class`` values (casefolded) -> class. Informative values not
# listed (property, multi-asset, crypto, ...) are kept as given and treated as
# non-equity; uninformative ones fall through to the other signals.
ASSET_CLASS_ALIASES: Dict[str, str] = {
    "equity": EQUITY,
    "equities": EQUITY,
    "stock": EQUITY,
    "stocks": EQUITY,
    "shares": EQUITY,
    "bond": "bond",
    "bonds": "bond",
    "fixed income": "bond",
    "gilt": "bond",
    "gilts": "bond",
    "credit": "bond",
    "cash": "cash",
    "money market": "cash",
    "commodity": "commodity",
    "commodities": "commodity",
    "gold": "commodity",
    "precious metals": "commodity",
}
UNINFORMATIVE_ASSET_CLASSES = frozenset({"", "none", "null", "unknown", "fund", "other"})
# A single company's share: its name ("Gold Fields", "Bond International") says
# nothing about its asset class.
COMPANY_TYPES = frozenset({"equity", "stock", "share", "shares", "common stock", "reit"})
# Instrument types that name the class themselves.
TYPE_CLASSES: Dict[str, str] = {
    "cash": "cash",
    "money market": "cash",
    "moneymarket": "cash",
    "bond": "bond",
    "gilt": "bond",
    "etc": "commodity",
    "commodity": "commodity",
}
# Name keywords, checked in this order; the first class with a match wins.
NAME_KEYWORDS: tuple = (
    ("cash", ("money market", "ultrashort", "ultra short", "liquidity", "overnight")),
    (
        "bond",
        (
            "bond",
            "bonds",
            "gilt",
            "gilts",
            "treasury",
            "treasuries",
            "govt",
            "fixed income",
            "credit",
            "inflation linked",
            "inflation-linked",
            "aggregate",
        ),
    ),
    ("commodity", ("gold", "silver", "platinum", "palladium", "precious metals", "commodity", "commodities")),
)
# Name markers of an equity fund, which outrank a (noisy) non-equity sector.
EQUITY_NAME_MARKERS = (
    "equity",
    "equities",
    "msci",
    "s&p",
    "ftse",
    "stoxx",
    "nasdaq",
    "dow jones",
    "russell",
    "topix",
    "nikkei",
    "small cap",
    "dividend",
)
SECTOR_CLASSES: tuple = (("fixed income", "bond"), ("money market", "cash"), ("commodit", "commodity"))

PriceLoader = Callable[[str, int], pd.Series]
# (symbol, exchange) -> stored corporate actions (Date, Action, Value, Currency, ...).
ActionsLoader = Callable[[str, str], pd.DataFrame]
TRAILING_DIVIDEND_DAYS = 365


class ValuationMultiples(BaseModel):
    pe_ratio: Optional[float] = None
    forward_pe: Optional[float] = None
    pb_ratio: Optional[float] = None
    ev_ebitda: Optional[float] = None


class NavInfo(BaseModel):
    nav_per_share: Optional[float] = None
    currency: Optional[str] = None
    as_of: Optional[str] = None
    # "metadata" or "reported_book_value"; None when no NAV applies.
    source: Optional[str] = None
    # (price / NAV) - 1: negative is a discount, positive a premium.
    premium_discount: Optional[float] = None
    # Calendar days between ``as_of`` and today; None when undated.
    age_days: Optional[int] = None
    # The age limit applied; a NAV older than this is "stale".
    max_age_days: Optional[int] = None
    # One of NAV_STATUSES; None when no NAV applies. Only a "current" NAV's
    # premium/discount is reliable.
    status: Optional[str] = None


class IncomeInfo(BaseModel):
    dividend_yield: Optional[float] = None
    # "provider", "stored_dividends" (trailing 12 months of stored dividends /
    # price, used when the provider has no positive yield), or None.
    dividend_yield_source: Optional[str] = None
    payout_ratio: Optional[float] = None
    # Earnings / dividends, i.e. 1 / payout_ratio.
    dividend_cover: Optional[float] = None


class BalanceSheetInfo(BaseModel):
    currency: Optional[str] = None
    total_debt: Optional[int] = None
    total_cash: Optional[int] = None
    net_debt: Optional[int] = None
    # Net debt / net assets.
    net_gearing: Optional[float] = None
    debt_to_equity: Optional[float] = None


class BenchmarkInfo(BaseModel):
    # None when there is no comparable benchmark (``note`` says why).
    ticker: Optional[str] = None
    name: Optional[str] = None
    # "metadata" when set on the instrument, "aic_sector" for a regional index
    # matching an investment trust's AIC sector, "exchange_default" for an equity
    # index chosen by listing exchange, or "none" when nothing comparable applies.
    source: str
    # "equity", "bond", "cash", "commodity", another recorded class, or None when unknown.
    asset_class: Optional[str] = None
    # What the asset class was inferred from, e.g. "name mentions 'gilt'".
    asset_class_basis: Optional[str] = None
    # Why there is no benchmark, or why the default is only assumed to fit.
    note: Optional[str] = None


class RiskInfo(BaseModel):
    volatility_1y: Optional[float] = None
    beta_3y: Optional[float] = None
    beta_weeks: Optional[int] = None
    # The provider's own beta (Yahoo: against the S&P 500), for comparison.
    beta_provider: Optional[float] = None
    max_drawdown: Optional[float] = None
    max_drawdown_peak: Optional[str] = None
    max_drawdown_trough: Optional[str] = None
    history_start: Optional[str] = None
    history_end: Optional[str] = None
    history_years: Optional[float] = None


class SuspectMove(BaseModel):
    date: str
    change: float


class DataQuality(BaseModel):
    price_last_date: Optional[str] = None
    price_stale: Optional[bool] = None
    suspect_moves: List[SuspectMove] = Field(default_factory=list)
    warnings: List[str] = Field(default_factory=list)


class InstrumentValuation(BaseModel):
    ticker: str
    name: Optional[str] = None
    instrument_type: Optional[str] = None
    is_closed_end_fund: bool = False
    price: Optional[float] = None
    price_currency: Optional[str] = None
    valuation: ValuationMultiples = Field(default_factory=ValuationMultiples)
    nav: NavInfo = Field(default_factory=NavInfo)
    income: IncomeInfo = Field(default_factory=IncomeInfo)
    balance_sheet: BalanceSheetInfo = Field(default_factory=BalanceSheetInfo)
    benchmark: BenchmarkInfo
    risk: RiskInfo = Field(default_factory=RiskInfo)
    data_quality: DataQuality = Field(default_factory=DataQuality)


# ───────────────────────────── helpers ──────────────────────────────


def _split_ticker(ticker: str) -> tuple[str, str]:
    base, sep, exchange = ticker.upper().rpartition(".")
    return (base, exchange) if sep and base else (ticker.upper(), "")


def _meta_str(meta: Dict[str, Any], *keys: str) -> Optional[str]:
    for key in keys:
        value = meta.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _meta_float(meta: Dict[str, Any], key: str) -> Optional[float]:
    value = meta.get(key)
    if isinstance(value, bool):
        return None
    try:
        parsed = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return parsed if np.isfinite(parsed) and parsed > 0 else None


def is_closed_end_fund(meta: Dict[str, Any]) -> bool:
    kind = _meta_str(meta, "instrument_type", "instrumentType")
    return bool(kind) and kind.casefold() in CLOSED_END_TYPES  # type: ignore[union-attr]


def to_major_units(price: Optional[float], currency: Optional[str]) -> tuple[Optional[float], Optional[str]]:
    """Convert a minor-unit quote (``GBp``/``GBX`` pence) to major units."""

    if price is None or not currency:
        return price, currency
    major = MINOR_CURRENCIES.get(currency)
    if major:
        return price / 100, major
    return price, currency.upper()


def _first_keyword(text: str, keywords: tuple) -> Optional[str]:
    for keyword in keywords:
        if re.search(rf"(?<![a-z]){re.escape(keyword)}(?![a-z])", text):
            return keyword
    return None


def classify_asset_class(meta: Dict[str, Any], ticker: str = "") -> tuple[Optional[str], str]:
    """``(asset_class, basis)`` from the instrument metadata (and the ticker's form).

    ``asset_class`` is ``"equity"``, ``"bond"``, ``"cash"``, ``"commodity"``,
    another recorded class (lowercased), or ``None`` when it cannot be told;
    ``basis`` says which signal decided it. Signals, strongest first: a recorded
    ``asset_class``; an instrument type naming a company share or the class
    itself (cash, ETC); keywords in the name; an equity-index marker in the
    name; a bond, cash or commodity sector. A trust without a contrary signal
    is an equity (it is a listed share),
    and so is an instrument with no type at all (an untyped ticker is almost
    always a share); an ETF or other fund without one is unknown.
    """

    recorded = (_meta_str(meta, "asset_class", "assetClass") or "").casefold()
    if recorded not in UNINFORMATIVE_ASSET_CLASSES:
        return ASSET_CLASS_ALIASES.get(recorded, recorded), "recorded asset_class"

    base, exchange = _split_ticker(ticker)
    if base == "CASH":
        return "cash", "cash ticker"
    if exchange == "FX":
        return "currency", "FX ticker"

    kind = (_meta_str(meta, "instrument_type", "instrumentType") or "").casefold()
    if kind in COMPANY_TYPES:
        return EQUITY, f"instrument type {kind!r}"
    if kind in TYPE_CLASSES:
        return TYPE_CLASSES[kind], f"instrument type {kind!r}"

    name = (_meta_str(meta, "name") or "").casefold()
    for asset_class, keywords in NAME_KEYWORDS:
        keyword = _first_keyword(name, keywords)
        if keyword:
            return asset_class, f"name mentions {keyword!r}"
    marker = _first_keyword(name, EQUITY_NAME_MARKERS)
    if marker:
        return EQUITY, f"name mentions {marker!r}"

    sector = (_meta_str(meta, "sector") or "").casefold()
    for fragment, asset_class in SECTOR_CLASSES:
        if fragment in sector:
            return asset_class, f"sector {sector!r}"
    if kind in CLOSED_END_TYPES:
        return EQUITY, f"instrument type {kind!r}"
    if kind and kind != "none":
        return None, f"instrument type {kind!r} with no asset-class signal in its name"
    return EQUITY, "assumed: no instrument type recorded"


def _aic_sector(meta: Dict[str, Any]) -> Optional[str]:
    aic = meta.get("aic")
    sector = aic.get("sector") if isinstance(aic, dict) else None
    return sector.strip() if isinstance(sector, str) and sector.strip() else None


def resolve_benchmark(ticker: str, meta: Dict[str, Any]) -> BenchmarkInfo:
    """The comparison benchmark for ``ticker``: metadata ``benchmark``, else an equity default.

    The defaults are equity indices, so they only apply to equities; any other
    or unknown asset class gets ``ticker=None`` and a ``note``. An equity with
    an ``aic.sector`` in :data:`AIC_SECTOR_BENCHMARKS` gets that regional index
    before the exchange default.
    """

    asset_class, basis = classify_asset_class(meta, ticker)
    override = _meta_str(meta, "benchmark")
    if override:
        return BenchmarkInfo(
            ticker=override.upper(),
            name=_meta_str(meta, "benchmark_name"),
            source="metadata",
            asset_class=asset_class,
            asset_class_basis=basis,
        )
    if asset_class != EQUITY:
        what = f"it is a {asset_class} instrument" if asset_class else "its asset class is unknown"
        return BenchmarkInfo(
            source="none",
            asset_class=asset_class,
            asset_class_basis=basis,
            note=(
                f"No comparable benchmark: {what} ({basis}) and the default benchmarks are equity "
                "indices, so beta and relative strength are not computed. Set 'benchmark' in its "
                "metadata to compare it with a suitable index."
            ),
        )
    sector = _aic_sector(meta)
    regional = AIC_SECTOR_BENCHMARKS.get(sector.casefold()) if sector else None
    if regional is not None:
        return BenchmarkInfo(
            ticker=regional["ticker"],
            name=regional["name"],
            source="aic_sector",
            asset_class=asset_class,
            asset_class_basis=basis,
            note=f"Chosen for its AIC sector {sector!r}; set 'benchmark' in its metadata to use the trust's own.",
        )
    exchange = (_meta_str(meta, "exchange") or _split_ticker(ticker)[1]).upper()
    default = DEFAULT_BENCHMARKS.get(exchange, GLOBAL_BENCHMARK)
    note = None
    if basis.startswith("assumed"):
        note = f"No instrument type recorded; compared with {default['name']} on the assumption that it is a share."
    return BenchmarkInfo(
        ticker=default["ticker"],
        name=default["name"],
        source="exchange_default",
        asset_class=asset_class,
        asset_class_basis=basis,
        note=note,
    )


def _yahoo_closes(ticker: str, days: int) -> pd.Series:
    history = yf.Ticker(_yahoo_symbol(ticker)).history(start=date.today() - timedelta(days=days), auto_adjust=False)
    if history is None or history.empty or "Close" not in history:
        return pd.Series(dtype=float)
    return _clean_series(history["Close"])


def default_price_loader(ticker: str, days: int) -> pd.Series:
    """Daily closes for ``ticker``, oldest first.

    Reads the app's timeseries cache, which also serves the instrument page's
    chart. That cache only fetches tickers the app tracks, so a series it does
    not have (typically a benchmark ETF) is read from Yahoo directly, unless
    the app is in offline mode.
    """

    from backend.timeseries.cache import load_meta_timeseries

    base, exchange = _split_ticker(ticker)
    df = load_meta_timeseries(base, exchange, days)
    if df is not None and not df.empty and "Close" in df and "Date" in df:
        series = pd.Series(pd.to_numeric(df["Close"], errors="coerce").to_numpy(), index=pd.to_datetime(df["Date"]))
        return _clean_series(series)
    if _current_config().offline_mode:
        return pd.Series(dtype=float)
    return _yahoo_closes(ticker, days)


def _clean_series(series: pd.Series) -> pd.Series:
    series = series.replace([np.inf, -np.inf], np.nan).dropna()
    series = series[series > 0]
    index = pd.to_datetime(series.index)
    series.index = index.tz_localize(None) if index.tz is not None else index
    return series[~series.index.duplicated(keep="last")].sort_index()


# ───────────────────────────── metrics ──────────────────────────────


def annualised_volatility(closes: pd.Series, *, days: int = VOLATILITY_DAYS) -> Optional[float]:
    """Annualised standard deviation of daily log returns over the last ``days``."""

    if closes.empty:
        return None
    window = closes[closes.index >= closes.index[-1] - pd.Timedelta(days=days)]
    returns = np.log(window).diff().dropna()
    if len(returns) < MIN_VOLATILITY_RETURNS:
        return None
    return round(float(returns.std(ddof=1) * np.sqrt(TRADING_DAYS_PER_YEAR)), 4)


def max_drawdown(closes: pd.Series) -> tuple[Optional[float], Optional[str], Optional[str]]:
    """Largest peak-to-trough fall as a negative fraction, with its peak and trough dates."""

    if len(closes) < 2:
        return None, None, None
    running_peak = closes.cummax()
    drawdowns = closes / running_peak - 1
    trough_at = drawdowns.idxmin()
    worst = float(drawdowns.loc[trough_at])
    if worst >= 0:
        return 0.0, None, None
    peak_at = closes.loc[:trough_at].idxmax()
    return round(worst, 4), peak_at.date().isoformat(), trough_at.date().isoformat()


def weekly_beta(closes: pd.Series, benchmark: pd.Series, *, years: int = BETA_YEARS) -> tuple[Optional[float], int]:
    """Beta of weekly returns against ``benchmark`` over the last ``years``.

    Weekly rather than daily returns, because thinly traded trusts often skip
    days and daily betas then understate co-movement.
    """

    if closes.empty or benchmark.empty:
        return None, 0
    start = closes.index[-1] - pd.Timedelta(days=365 * years)
    own = closes[closes.index >= start].resample("W-FRI").last().pct_change()
    ref = benchmark[benchmark.index >= start].resample("W-FRI").last().pct_change()
    joined = pd.concat([own, ref], axis=1, join="inner").dropna()
    weeks = len(joined)
    if weeks < MIN_BETA_WEEKS:
        return None, weeks
    variance = float(joined.iloc[:, 1].var(ddof=1))
    if variance == 0:
        return None, weeks
    covariance = float(joined.iloc[:, 0].cov(joined.iloc[:, 1]))
    return round(covariance / variance, 3), weeks


def suspect_moves(closes: pd.Series, *, threshold: float = SUSPECT_MOVE) -> List[SuspectMove]:
    """One-day moves of at least ``threshold`` (either way), newest first."""

    changes = closes.pct_change().dropna()
    flagged = changes[changes.abs() >= threshold]
    return [
        SuspectMove(date=ts.date().isoformat(), change=round(float(value), 4))
        for ts, value in flagged.sort_index(ascending=False).items()
    ]


def premium_discount(
    price: Optional[float], price_currency: Optional[str], nav: Optional[float], nav_currency: Optional[str]
) -> Optional[float]:
    """``price / nav - 1`` once both are in the same major currency, else ``None``."""

    major_price, price_ccy = to_major_units(price, price_currency)
    major_nav, nav_ccy = to_major_units(nav, nav_currency)
    if major_price is None or major_nav is None or major_nav <= 0 or not price_ccy or price_ccy != nav_ccy:
        return None
    return round(major_price / major_nav - 1, 4)


# ───────────────────────────── assembly ─────────────────────────────


def _nav_info(
    meta: Dict[str, Any],
    closed_end: bool,
    fundamentals: Optional[Fundamentals],
    price: Optional[float],
    price_currency: Optional[str],
    warnings: List[str],
    today: date,
    max_age_days: Optional[int] = None,
) -> NavInfo:
    meta_nav = _meta_float(meta, "nav_per_share")
    if meta_nav is not None:
        currency = _meta_str(meta, "nav_currency") or price_currency
        nav = NavInfo(
            nav_per_share=meta_nav,
            currency=currency,
            as_of=_meta_str(meta, "nav_as_of"),
            source="metadata",
        )
        nav.premium_discount = premium_discount(price, price_currency, meta_nav, currency)
    elif closed_end and fundamentals is not None and fundamentals.book_value and fundamentals.book_value > 0:
        nav = NavInfo(
            nav_per_share=fundamentals.book_value,
            currency=fundamentals.financial_currency,
            as_of=fundamentals.book_value_as_of,
            source="reported_book_value",
        )
        nav.premium_discount = premium_discount(price, price_currency, nav.nav_per_share, nav.currency)
        if nav.premium_discount is None and fundamentals.pb_ratio:
            # Currencies differ (e.g. a USD-reporting trust quoted in pence):
            # the provider's P/B is already FX-converted and is the same ratio.
            nav.premium_discount = round(fundamentals.pb_ratio - 1, 4)
    else:
        return NavInfo()

    if nav.premium_discount is None:
        warnings.append("NAV premium/discount unavailable: no price or NAV in a comparable currency.")
    _date_nav(nav, today, nav_max_age_days() if max_age_days is None else max_age_days, warnings)
    _drop_undated_book_value_premium(nav, warnings)
    return nav


def _drop_undated_book_value_premium(nav: NavInfo, warnings: List[str]) -> None:
    """Null the premium/discount from an undated provider book value, quoting it only in a warning.

    An undated book value can be a year old and has shown a premium for a trust
    trading at a discount (nestfeather-advanced#735), so it never gives a headline figure.
    """

    if nav.source != "reported_book_value" or nav.status != "undated" or nav.premium_discount is None:
        return
    warnings.append(
        f"No premium/discount given: the provider's book value is undated (price / book value - 1 would be "
        f"{nav.premium_discount:+.1%}, which can have the wrong sign). Record the trust's latest NAV in its metadata."
    )
    nav.premium_discount = None


def nav_max_age_days() -> int:
    """The configured ``nav_max_age_days``, or :data:`DEFAULT_NAV_MAX_AGE_DAYS`."""

    configured = getattr(_current_config(), "nav_max_age_days", None)
    if isinstance(configured, int) and not isinstance(configured, bool) and configured > 0:
        return configured
    return DEFAULT_NAV_MAX_AGE_DAYS


def _date_nav(nav: NavInfo, today: date, max_age_days: int, warnings: List[str]) -> None:
    """Set ``nav``'s age and status, warning when its premium/discount is unreliable."""

    nav.max_age_days = max_age_days
    check = "the premium/discount is unreliable; check the trust's latest NAV announcement."
    age: Optional[int] = None
    if nav.as_of is not None:
        try:
            age = (today - date.fromisoformat(nav.as_of)).days
        except ValueError:
            age = None
    if age is None or age < 0:
        nav.status = "undated"
        if nav.as_of is None:
            what = "provider book value" if nav.source == "reported_book_value" else "recorded NAV"
            warnings.append(f"NAV date unknown ({what}), so its age is unknown: {check}")
        else:
            warnings.append(f"NAV date {nav.as_of!r} is unreadable or in the future, so its age is unknown: {check}")
        return
    nav.age_days = age
    if age > max_age_days:
        nav.status = "stale"
        warnings.append(f"NAV is {age} days old (as of {nav.as_of}; limit {max_age_days} days): {check}")
    else:
        nav.status = "current"


def trailing_dividend_yield(
    ticker: str,
    price: Optional[float],
    price_currency: Optional[str],
    today: date,
    load_actions: Optional[ActionsLoader] = None,
) -> Optional[float]:
    """Stored dividends with an ex-date in the trailing year, divided by ``price``.

    ``None`` when there is no price, no stored dividend in the window, or any
    dividend in the window has no currency or one other than the price's (no
    FX estimate, and a partial sum would understate the yield).
    Pence and pounds are reconciled (``GBp``/``GBX`` dividends on a ``GBP`` price).
    """

    symbol, exchange = _split_ticker(ticker)
    if not symbol or not exchange or not price or price <= 0 or not price_currency:
        return None
    try:
        actions = (load_actions or load_corporate_actions)(symbol, exchange)
    except ValueError:  # an identifier the store refuses as a file name
        return None
    if actions is None or actions.empty:
        return None
    start = pd.Timestamp(today - timedelta(days=TRAILING_DIVIDEND_DAYS))
    dates = pd.to_datetime(actions["Date"])
    rows = actions.loc[(actions["Action"] == DIVIDEND) & (dates > start) & (dates <= pd.Timestamp(today))]
    if rows.empty:
        return None
    major_price, price_ccy = to_major_units(price, price_currency)
    total = 0.0
    for value, currency in zip(rows["Value"], rows["Currency"]):
        amount, ccy = to_major_units(float(value), currency if isinstance(currency, str) and currency else None)
        if ccy is None or ccy != price_ccy or amount is None:
            return None
        total += amount
    if total <= 0 or not major_price:
        return None
    return round(total / major_price, 4)


def _income_info(
    fundamentals: Optional[Fundamentals],
    warnings: List[str],
    stored_yield: Optional[float] = None,
) -> IncomeInfo:
    if fundamentals is None:
        if stored_yield is None:
            return IncomeInfo()
        return IncomeInfo(dividend_yield=stored_yield, dividend_yield_source="stored_dividends")
    payout = fundamentals.dividend_payout_ratio
    cover = round(1 / payout, 2) if payout and payout > 0 else None
    if payout is not None and payout > 3:
        warnings.append(
            f"Payout ratio {payout:.2f} (over 300% of earnings): earnings may be near zero or "
            "the provider may be mixing pence and pounds."
        )
    dividend_yield = fundamentals.dividend_yield
    if dividend_yield is not None and dividend_yield > 0.25:
        warnings.append(f"Dividend yield {dividend_yield:.1%} looks implausibly high.")
    elif dividend_yield is not None and 0 < dividend_yield < MIN_PLAUSIBLE_DIVIDEND_YIELD:
        warnings.append(
            f"Dividend yield {dividend_yield:.3%} looks implausibly low: the provider may be mixing pence and pounds."
        )
    source = "provider" if dividend_yield is not None else None
    if stored_yield is not None and (dividend_yield is None or dividend_yield <= 0):
        if dividend_yield is not None:
            warnings.append(
                f"Provider dividend yield is 0 but stored dividends in the last 12 months give "
                f"{stored_yield:.2%}; the stored figure is reported."
            )
        dividend_yield, source = stored_yield, "stored_dividends"
    return IncomeInfo(
        dividend_yield=dividend_yield, dividend_yield_source=source, payout_ratio=payout, dividend_cover=cover
    )


def _balance_sheet_info(fundamentals: Optional[Fundamentals]) -> BalanceSheetInfo:
    if fundamentals is None:
        return BalanceSheetInfo()
    gearing = None
    if fundamentals.net_debt is not None and fundamentals.book_value and fundamentals.shares_outstanding:
        net_assets = fundamentals.book_value * fundamentals.shares_outstanding
        if net_assets > 0:
            gearing = round(fundamentals.net_debt / net_assets, 4)
    return BalanceSheetInfo(
        currency=fundamentals.financial_currency,
        total_debt=fundamentals.total_debt,
        total_cash=fundamentals.total_cash,
        net_debt=fundamentals.net_debt,
        net_gearing=gearing,
        # Yahoo reports debt/equity as a percentage (45.4 = 45.4%).
        debt_to_equity=fundamentals.de_ratio,
    )


def _multiples(
    fundamentals: Optional[Fundamentals], warnings: List[str], closed_end: bool = False
) -> ValuationMultiples:
    if fundamentals is None:
        return ValuationMultiples()
    multiples = ValuationMultiples(
        pe_ratio=fundamentals.pe_ratio,
        forward_pe=fundamentals.forward_pe,
        pb_ratio=fundamentals.pb_ratio,
        ev_ebitda=fundamentals.ev_ebitda,
    )
    if closed_end:
        dropped = [
            f"{label} {value:.2f}"
            for label, value in (("P/E", multiples.pe_ratio), ("forward P/E", multiples.forward_pe))
            if value is not None
        ]
        multiples.pe_ratio = multiples.forward_pe = None
        if dropped:
            warnings.append(
                f"P/E not reported for a closed-end fund (provider gave {', '.join(dropped)}): its earnings "
                "include gains on its portfolio, so judge it by its NAV discount and yield instead."
            )
    for label, value in (("P/E", multiples.pe_ratio), ("Forward P/E", multiples.forward_pe)):
        if value is not None and 0 < value < 1:
            warnings.append(f"{label} {value:.2f} looks implausibly low (possible pence/pounds mix-up).")
    return multiples


def _risk_info(
    closes: pd.Series,
    benchmark: BenchmarkInfo,
    benchmark_closes: pd.Series,
    fundamentals: Optional[Fundamentals],
    warnings: List[str],
) -> RiskInfo:
    risk = RiskInfo(beta_provider=fundamentals.beta if fundamentals else None)
    if closes.empty:
        warnings.append("No price history available; risk metrics not computed.")
        return risk
    risk.history_start = closes.index[0].date().isoformat()
    risk.history_end = closes.index[-1].date().isoformat()
    risk.history_years = round((closes.index[-1] - closes.index[0]).days / 365.25, 1)
    risk.volatility_1y = annualised_volatility(closes)
    risk.max_drawdown, risk.max_drawdown_peak, risk.max_drawdown_trough = max_drawdown(closes)
    if benchmark.ticker is None:
        pass  # the benchmark note explains why there is no beta
    elif benchmark_closes.empty:
        warnings.append("No benchmark price history available; beta not computed.")
    else:
        risk.beta_3y, risk.beta_weeks = weekly_beta(closes, benchmark_closes)
    return risk


def _stored_yield(
    ticker: str,
    fundamentals: Optional[Fundamentals],
    price: Optional[float],
    price_currency: Optional[str],
    today: date,
    load_actions: Optional[ActionsLoader],
) -> Optional[float]:
    """The stored-dividend yield, computed only when the provider has no positive yield."""

    provider = fundamentals.dividend_yield if fundamentals else None
    if provider is not None and provider > 0:
        return None
    return trailing_dividend_yield(ticker, price, price_currency, today, load_actions)


def _safe_load(loader: PriceLoader, ticker: str, warnings: List[str]) -> pd.Series:
    try:
        return _clean_series(loader(ticker, HISTORY_DAYS))
    except Exception as exc:  # a missing series must not sink the rest of the profile
        warnings.append(f"Price history for {ticker} could not be loaded: {failure_reason(exc)}")
        return pd.Series(dtype=float)


def instrument_valuation(
    ticker: str,
    *,
    fetch: Callable[[str], Fundamentals] = fetch_fundamentals,
    load_prices: PriceLoader = default_price_loader,
    meta: Optional[Dict[str, Any]] = None,
    today: Optional[date] = None,
    load_actions: Optional[ActionsLoader] = None,
) -> InstrumentValuation:
    """Assemble the valuation profile for ``ticker``.

    A provider failure leaves its fields ``None`` and adds a warning rather
    than raising, so the price-based parts still come back.
    """

    ticker = canonical_ticker(ticker)
    if not ticker:
        raise ValueError("ticker is required")
    today = today or date.today()
    meta = get_instrument_meta(ticker) if meta is None else meta
    meta = meta or {}
    warnings: List[str] = []

    try:
        fundamentals: Optional[Fundamentals] = fetch(ticker)
    except Exception as exc:  # reported in data_quality instead
        fundamentals = None
        warnings.append(f"Fundamentals could not be fetched: {failure_reason(exc)}")

    closed_end = is_closed_end_fund(meta)
    benchmark = resolve_benchmark(ticker, meta)
    closes = _safe_load(load_prices, ticker, warnings)
    if benchmark.ticker is None:
        benchmark_closes = pd.Series(dtype=float)
    elif benchmark.ticker == ticker:
        benchmark_closes = closes
    else:
        benchmark_closes = _safe_load(load_prices, benchmark.ticker, warnings)

    price = fundamentals.price if fundamentals else None
    price_currency = fundamentals.currency if fundamentals else None
    if price is None and not closes.empty:
        price = float(closes.iloc[-1])
        price_currency = _meta_str(meta, "currency")

    quality = DataQuality()
    if not closes.empty:
        last = closes.index[-1].date()
        quality.price_last_date = last.isoformat()
        quality.price_stale = (today - last) > timedelta(days=STALE_PRICE_DAYS)
        if quality.price_stale:
            warnings.append(f"Latest close is from {last.isoformat()}; the price series is stale.")
        moves = suspect_moves(closes)
        quality.suspect_moves = moves[:MAX_SUSPECT_MOVES_LISTED]
        if moves:
            warnings.append(
                f"{len(moves)} one-day move(s) of {SUSPECT_MOVE:.0%} or more in the price history, "
                "likely data artefacts; drawdown and volatility may be distorted."
            )

    result = InstrumentValuation(
        ticker=ticker,
        name=(fundamentals.name if fundamentals else None) or _meta_str(meta, "name"),
        instrument_type=_meta_str(meta, "instrument_type", "instrumentType"),
        is_closed_end_fund=closed_end,
        price=price,
        price_currency=price_currency,
        valuation=_multiples(fundamentals, warnings, closed_end),
        nav=_nav_info(meta, closed_end, fundamentals, price, price_currency, warnings, today),
        income=_income_info(
            fundamentals,
            warnings,
            _stored_yield(ticker, fundamentals, price, price_currency, today, load_actions),
        ),
        balance_sheet=_balance_sheet_info(fundamentals),
        benchmark=benchmark,
        risk=_risk_info(closes, benchmark, benchmark_closes, fundamentals, warnings),
        data_quality=quality,
    )
    if benchmark.note:
        warnings.append(benchmark.note)
    result.data_quality.warnings = warnings
    return result
