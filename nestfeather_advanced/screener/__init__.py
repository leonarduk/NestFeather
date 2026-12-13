from __future__ import annotations

"""Utilities for fetching basic valuation metrics from external APIs.

Results from :func:`fetch_fundamentals` are cached in memory keyed by
the requested ticker and the current date. Cached entries expire after a
configurable time-to-live (TTL) controlled by the ``fundamentals_cache_ttl_seconds``
setting in :mod:`backend.config`. The TTL is capped between one and seven days.
"""

import logging
import math
from datetime import UTC, date, datetime, timedelta
from typing import Any, Dict, List, Literal, Optional, Tuple

import pandas as pd
import requests
import yfinance as yf
from pydantic import BaseModel

from backend import config_module
from backend.common.ticker_utils import canonical_cache_ticker, canonical_ticker


def _current_config():
    """Return the most up-to-date backend configuration instance."""

    return getattr(config_module, "settings", config_module.config)


logger = logging.getLogger(__name__)

cfg = _current_config()
config = cfg

ALPHA_VANTAGE_URL = "https://www.alphavantage.co/query"
# Alpha Vantage's public "demo" key answers OVERVIEW for IBM only; any other
# symbol gets an "Information" message. It is never used for a real lookup.
ALPHA_VANTAGE_DEMO_KEY = "demo"
# Keys of an Alpha Vantage payload that mean "no data" (rate limit, bad key,
# unknown symbol) rather than a company overview.
_ALPHA_VANTAGE_NOTICE_KEYS = ("Note", "Information", "Error Message")
# Cache configuration
_MIN_TTL = 24 * 60 * 60  # one day
ttl_cfg = cfg.fundamentals_cache_ttl_seconds or _MIN_TTL
_CACHE_TTL_SECONDS = max(
    _MIN_TTL,
    min(ttl_cfg, 7 * 24 * 60 * 60),
)
_CACHE_OFFLINE: Dict[Tuple[str, str], bool] = {}
# Minor-unit quote currencies and the major currency they divide into (by 100).
MINOR_CURRENCIES = {"GBX": "GBP", "GBp": "GBP", "ZAc": "ZAR", "ILA": "ILS"}
# A provider 52-week high/low further than this from the stored closes' range
# is replaced by that range; intraday extremes sit well inside it.
_RANGE_52W_TOLERANCE = 0.10
# How far the stored closes may fall short of a full trailing year at either
# end, or gap within it, and still stand in for the 52-week range.
_RANGE_52W_COVERAGE_SLACK_DAYS = 14
# Most the stored last close may differ from the provider's price, once both
# are in the same units, for the two to be compared at all.
_RANGE_52W_PRICE_TOLERANCE = 0.25


class _CacheDict(dict):
    def clear(self) -> None:  # type: ignore[override]
        super().clear()
        _CACHE_OFFLINE.clear()

    def pop(self, key, default=None):  # type: ignore[override]
        _CACHE_OFFLINE.pop(key, None)
        return super().pop(key, default)

    def __delitem__(self, key) -> None:  # type: ignore[override]
        _CACHE_OFFLINE.pop(key, None)
        super().__delitem__(key)


_CACHE: Dict[Tuple[str, str], Tuple[datetime, "Fundamentals"]] = _CacheDict()


FundamentalsSource = Literal["yahoo", "alpha_vantage"]

# Fields that do not count as fundamentals on their own: identity, provenance
# and a bare quote (e.g. a fund Yahoo has a price but no ratios for).
_NON_FUNDAMENTAL_FIELDS = {
    "ticker",
    "name",
    "source",
    "as_of",
    "statements_as_of",
    "price",
    "currency",
    "financial_currency",
}


class Fundamentals(BaseModel):
    ticker: str
    name: Optional[str] = None
    # Which provider supplied the values; None when no provider had any data
    # (every other value is then None too).
    source: Optional[FundamentalsSource] = None
    # ISO date the values were fetched from ``source``. ``book_value_as_of`` is
    # the provider's reporting date, which is usually older.
    as_of: Optional[str] = None
    peg_ratio: Optional[float] = None
    # Trailing P/E only; forward P/E is its own field and is never substituted.
    pe_ratio: Optional[float] = None
    forward_pe: Optional[float] = None
    de_ratio: Optional[float] = None
    lt_de_ratio: Optional[float] = None
    interest_coverage: Optional[float] = None
    current_ratio: Optional[float] = None
    quick_ratio: Optional[float] = None
    fcf: Optional[float] = None
    eps: Optional[float] = None
    gross_margin: Optional[float] = None
    operating_margin: Optional[float] = None
    net_margin: Optional[float] = None
    ebitda_margin: Optional[float] = None
    roa: Optional[float] = None
    roe: Optional[float] = None
    roi: Optional[float] = None
    # Fraction (0.05 = 5%), whichever provider supplied it.
    dividend_yield: Optional[float] = None
    dividend_payout_ratio: Optional[float] = None
    beta: Optional[float] = None
    shares_outstanding: Optional[int] = None
    float_shares: Optional[int] = None
    market_cap: Optional[int] = None
    high_52w: Optional[float] = None
    low_52w: Optional[float] = None
    avg_volume: Optional[int] = None
    pb_ratio: Optional[float] = None
    ps_ratio: Optional[float] = None
    ev_ebitda: Optional[float] = None
    # Net assets per share in ``financial_currency`` (major units) at
    # ``book_value_as_of``. For an investment trust this is its last reported NAV.
    book_value: Optional[float] = None
    book_value_as_of: Optional[str] = None
    total_debt: Optional[int] = None
    total_cash: Optional[int] = None
    # total_debt - total_cash, in ``financial_currency``; null unless both are known.
    net_debt: Optional[int] = None
    # Trailing EBITDA in ``financial_currency``, and net_debt / ebitda (null
    # unless both are known and EBITDA is positive).
    ebitda: Optional[int] = None
    net_debt_to_ebitda: Optional[float] = None
    # Last price in ``currency`` as quoted, e.g. pence when currency is ``GBp``.
    price: Optional[float] = None
    currency: Optional[str] = None
    financial_currency: Optional[str] = None
    revenue: Optional[int] = None
    revenue_growth: Optional[float] = None
    earnings_growth: Optional[float] = None
    # From the latest annual income statement and balance sheet, in
    # ``financial_currency``, for the fiscal period ending ``statements_as_of``.
    ebit: Optional[int] = None
    total_assets: Optional[int] = None
    total_liabilities: Optional[int] = None
    retained_earnings: Optional[int] = None
    working_capital: Optional[int] = None
    statements_as_of: Optional[str] = None
    # Original public-company Altman Z; null when an input is missing or
    # ``market_cap`` cannot be put in ``financial_currency`` from stored FX.
    altman_z: Optional[float] = None
    # Units of ``financial_currency`` per unit of the quote's major currency
    # used to convert ``market_cap`` for ``altman_z``; null when no conversion
    # was needed or none was possible, and whenever ``altman_z`` is null (even
    # if a rate was found, another input was missing).
    market_cap_fx_rate: Optional[float] = None


# Rows of Yahoo's annual statements read into ``Fundamentals``.
_INCOME_ROWS = {"ebit": "EBIT", "interest_expense": "Interest Expense", "sales": "Total Revenue"}
_BALANCE_ROWS = {
    "total_assets": "Total Assets",
    "total_liabilities": "Total Liabilities Net Minority Interest",
    "retained_earnings": "Retained Earnings",
    "working_capital": "Working Capital",
}


# Exchange suffixes nestfeather uses for US listings (e.g. ``AAPL.N``) that Yahoo
# does not recognise; Yahoo quotes US stocks with no suffix. Other suffixes in
# use (``.L``, ``.DE``, ``.TO``...) already match Yahoo's and pass through.
_US_EXCHANGE_SUFFIXES = {"N", "NYSE", "NASDAQ", "O", "OQ", "US"}


def _yahoo_symbol(ticker: str) -> str:
    """Return the Yahoo Finance symbol for an nestfeather ``ticker``.

    A padded LSE EPIC such as ``AV.`` is canonicalised to ``AV.L`` first;
    Yahoo has no symbol for the bare trailing-dot form.
    """

    ticker = canonical_ticker(ticker) or ticker.upper()
    base, sep, suffix = ticker.rpartition(".")
    if sep and base and suffix in _US_EXCHANGE_SUFFIXES:
        return base
    return ticker


def _parse_float(value: Optional[str]) -> Optional[float]:
    """Return ``value`` as a finite float, or ``None``.

    Yahoo reports e.g. a loss-making company's trailing P/E as ``"Infinity"``;
    that is "no meaningful value", not a number to screen on.
    """

    try:
        parsed = float(value) if value not in (None, "None", "") else None
    except (TypeError, ValueError):
        return None
    if parsed is None or not math.isfinite(parsed):
        return None
    return parsed


def failure_reason(exc: Exception) -> str:
    """A provider failure, without the request URL (it can carry an API key, e.g. Alpha Vantage's ``apikey``)."""

    if isinstance(exc, requests.HTTPError) and exc.response is not None:
        return f"provider request failed (HTTP {exc.response.status_code})"
    if isinstance(exc, requests.RequestException):
        return f"provider request failed ({type(exc).__name__})"
    return str(exc) or type(exc).__name__


def _ratio(numerator: Optional[float], denominator: Optional[float]) -> Optional[float]:
    """``numerator / denominator``, or ``None`` when either is missing or the denominator is 0."""

    if numerator is None or not denominator:
        return None
    return numerator / denominator


def _parse_int(value: Optional[str]) -> Optional[int]:
    try:
        return int(value) if value not in (None, "None", "") else None
    except ValueError:
        return None


def _parse_str(value: Optional[str]) -> Optional[str]:
    return value if value not in (None, "None", "") else None


def _percent_to_fraction(value: Optional[float]) -> Optional[float]:
    return value / 100 if value is not None else None


def _epoch_to_date(value: object) -> Optional[str]:
    """ISO date for a Yahoo epoch-seconds timestamp, or ``None``."""

    seconds = _parse_float(value)  # type: ignore[arg-type]
    if seconds is None or seconds <= 0:
        return None
    return datetime.fromtimestamp(seconds, UTC).date().isoformat()


def _has_fundamentals(result: Fundamentals) -> bool:
    return any(key not in _NON_FUNDAMENTAL_FIELDS for key in result.model_dump(exclude_none=True))


def _closer_reading(raw: float, reference: float) -> float:
    """``raw`` as a fraction or ``raw / 100``, whichever is nearer ``reference`` (a fraction)."""

    as_percent = raw / 100
    if reference <= 0 or raw <= 0:
        return as_percent
    return raw if abs(math.log(raw / reference)) < abs(math.log(as_percent / reference)) else as_percent


def _yahoo_price(info: Dict[str, Any]) -> Optional[float]:
    return _parse_float(info.get("regularMarketPrice") or info.get("currentPrice") or info.get("previousClose"))


def _trailing_dividend_yield(info: Dict[str, Any]) -> Optional[float]:
    """Yahoo's trailing yield as a fraction, corrected for minor-unit quotes.

    For a pence (``GBp``) quote Yahoo divides ``trailingAnnualDividendRate``,
    in pounds, by the price in pence, so ``trailingAnnualDividendYield`` is
    100x too small (HICL.L: 0.084 / 131.2). The yield is then recomputed from
    the rate and the price in major units. A rate in another currency
    (``financialCurrency`` EUR for a pence quote) would need FX, so it gives
    ``None`` rather than an estimate.
    """

    trailing = _parse_float(info.get("trailingAnnualDividendYield"))
    major = MINOR_CURRENCIES.get(_parse_str(info.get("currency")) or "")
    if not major:
        return trailing
    rate = _parse_float(info.get("trailingAnnualDividendRate"))
    price = _yahoo_price(info)
    rate_currency = (_parse_str(info.get("financialCurrency")) or major).upper()
    if rate is None or not price or price <= 0 or rate_currency != major:
        return None
    return rate / (price / 100)


def _yahoo_dividend_yield(info: Dict[str, Any]) -> Optional[float]:
    """Yahoo's dividend yield as a fraction (0.05 = 5%).

    Yahoo's ``dividendYield`` changed in 2025 from a fraction (0.034) to a
    percentage (3.4), and which one comes back depends on the response, not on
    the installed yfinance. The trailing yield is a fraction, so it decides the
    reading: a stock's trailing and forward yields differ by far less than the
    factor of 100 between the two units. Without it, ``dividendYield`` is taken
    as the current percentage form. When ``dividendYield`` is missing the
    trailing yield is used on its own.
    """

    raw = _parse_float(info.get("dividendYield"))
    trailing = _trailing_dividend_yield(info)
    if raw is None:
        return trailing
    if trailing is None:
        return _percent_to_fraction(raw)
    return _closer_reading(raw, trailing)


def _net_debt(total_debt: Optional[int], total_cash: Optional[int]) -> Optional[int]:
    if total_debt is None or total_cash is None:
        return None
    return total_debt - total_cash


def _net_debt_to_ebitda(net_debt: Optional[int], ebitda: Optional[int]) -> Optional[float]:
    if net_debt is None or ebitda is None or ebitda <= 0:
        return None
    return round(net_debt / ebitda, 4)


def _statement_period(income: pd.DataFrame, balance: pd.DataFrame) -> Optional[pd.Timestamp]:
    """The newest fiscal period both statements report, or the only non-empty one's newest.

    Two statements with no period in common are not mixed: ``None``.
    """

    periods = [set(frame.columns) for frame in (income, balance) if not frame.empty]
    if not periods:
        return None
    common = set.intersection(*periods)
    return max(common) if common else None


def _statement_value(frame: pd.DataFrame, row: str, period: pd.Timestamp) -> Optional[float]:
    if row not in frame.index or period not in frame.columns:
        return None
    return _parse_float(frame.loc[row, period])


def _as_int(value: Optional[float]) -> Optional[int]:
    return int(round(value)) if value is not None else None


def _interest_coverage(ebit: Optional[float], interest_expense: Optional[float]) -> Optional[float]:
    """EBIT / |interest expense|; ``None`` when either is missing or there is no interest."""

    if ebit is None or not interest_expense:
        return None
    return round(ebit / abs(interest_expense), 4)


def _gbp_per_unit(currency: str) -> Optional[float]:
    """Latest stored GBP per unit of ``currency`` (1.0 for GBP), or ``None``; never fetched."""

    if currency == "GBP":
        return 1.0
    try:
        # Deferred so importing the screener does not pull in the cache stack.
        from backend.timeseries.cache import load_fx_history

        history = load_fx_history(currency, None, date.today())
    except Exception:  # noqa: BLE001 - a cache problem must not fail the fundamentals call
        logger.debug("No stored FX for %s", currency, exc_info=True)
        return None
    if history.empty:
        return None
    rate = _parse_float(history["Rate"].iloc[-1])
    return rate if rate is not None and rate > 0 else None


def _fx_rate(from_currency: str, to_currency: str) -> Optional[float]:
    """Units of ``to_currency`` per unit of ``from_currency`` from stored rates via GBP, or ``None``."""

    from_gbp, to_gbp = _gbp_per_unit(from_currency), _gbp_per_unit(to_currency)
    if from_gbp is None or to_gbp is None:
        return None
    return from_gbp / to_gbp


def _market_cap_in_financial_currency(result: Fundamentals) -> Tuple[Optional[int], Optional[float]]:
    """``(market_cap in financial_currency, fx rate used)``; ``(None, None)`` when it cannot be had.

    Yahoo's market cap is in the quote's major currency (GBP for a ``GBp``
    line). A different reporting currency is converted with the latest stored
    FX rate; the rate is ``None`` when no conversion was needed.
    """

    if result.market_cap is None or not result.currency or not result.financial_currency:
        return None, None
    major = MINOR_CURRENCIES.get(result.currency, result.currency).upper()
    reporting = result.financial_currency.upper()
    if major == reporting:
        return result.market_cap, None
    rate = _fx_rate(major, reporting)
    if rate is None:
        return None, None
    return _as_int(result.market_cap * rate), round(rate, 6)


def _altman_z(values: Dict[str, Optional[float]], market_cap: Optional[int]) -> Optional[float]:
    """Original public-company Altman Z from statement ``values``; ``None`` if any input is missing."""

    inputs = [values[k] for k in ("working_capital", "retained_earnings", "ebit", "sales")]
    total_assets, total_liabilities = values["total_assets"], values["total_liabilities"]
    # A zero or negative market cap is bad provider data, not equity worth
    # nothing: the Z it gives would read as distress (nestfeather-advanced#695).
    if any(v is None for v in inputs) or market_cap is None or market_cap <= 0:
        return None
    if total_assets is None or total_assets <= 0 or total_liabilities is None or total_liabilities <= 0:
        return None
    working_capital, retained_earnings, ebit, sales = inputs
    z = (
        1.2 * working_capital / total_assets
        + 1.4 * retained_earnings / total_assets
        + 3.3 * ebit / total_assets
        + 0.6 * market_cap / total_liabilities
        + 1.0 * sales / total_assets
    )
    return round(z, 4)


def _statement_fields(income: pd.DataFrame, balance: pd.DataFrame, result: Fundamentals) -> Dict[str, Any]:
    """``Fundamentals`` updates derived from Yahoo's annual statements; empty when they have no data."""

    period = _statement_period(income, balance)
    if period is None:
        return {}
    values = {key: _statement_value(income, row, period) for key, row in _INCOME_ROWS.items()}
    values.update({key: _statement_value(balance, row, period) for key, row in _BALANCE_ROWS.items()})
    market_cap, fx_rate = _market_cap_in_financial_currency(result)
    altman_z = _altman_z(values, market_cap)
    return {
        **{key: _as_int(values[key]) for key in ("ebit", *_BALANCE_ROWS)},
        "statements_as_of": period.date().isoformat(),
        "interest_coverage": _interest_coverage(values["ebit"], values["interest_expense"]),
        "altman_z": altman_z,
        "market_cap_fx_rate": fx_rate if altman_z is not None else None,
    }


def _with_yahoo_statements(stock: Any, result: Fundamentals) -> Fundamentals:
    """``result`` updated from ``stock``'s latest annual statements.

    A failed fetch is logged and ``result`` returned unchanged, so the
    ``info``-based fields are never lost to it.
    """

    try:
        income, balance = (
            f if isinstance(f, pd.DataFrame) else pd.DataFrame() for f in (stock.income_stmt, stock.balance_sheet)
        )
        update = _statement_fields(income, balance, result)
    except Exception:  # noqa: BLE001 - statements are optional extras on top of info
        logger.warning("Yahoo annual statements unavailable for %s", result.ticker, exc_info=True)
        return result
    return result.model_copy(update=update) if update else result


def _fetch_fundamentals_from_yahoo(ticker: str) -> Optional[Fundamentals]:
    """Return fundamentals sourced from Yahoo Finance or ``None`` if unavailable.

    ``info`` supplies the ratios and quote; the latest annual income statement
    and balance sheet add EBIT, interest cover, the balance-sheet totals and
    the Altman Z-score.
    """

    stock = yf.Ticker(_yahoo_symbol(ticker))
    info = stock.info or {}
    total_debt = _parse_int(info.get("totalDebt"))
    total_cash = _parse_int(info.get("totalCash"))
    net_debt = _net_debt(total_debt, total_cash)
    ebitda = _parse_int(info.get("ebitda"))

    result = Fundamentals(
        ticker=ticker.upper(),
        name=_parse_str(info.get("shortName") or info.get("longName")),
        source="yahoo",
        peg_ratio=_parse_float(info.get("pegRatio")),
        pe_ratio=_parse_float(info.get("trailingPE")),
        forward_pe=_parse_float(info.get("forwardPE")),
        de_ratio=_parse_float(info.get("debtToEquity")),
        lt_de_ratio=_parse_float(info.get("longTermDebtToEquity")),
        current_ratio=_parse_float(info.get("currentRatio")),
        quick_ratio=_parse_float(info.get("quickRatio")),
        fcf=_parse_float(info.get("freeCashflow")),
        eps=_parse_float(info.get("trailingEps") or info.get("forwardEps")),
        gross_margin=_parse_float(info.get("grossMargins")),
        operating_margin=_parse_float(info.get("operatingMargins")),
        net_margin=_parse_float(info.get("profitMargins")),
        ebitda_margin=_parse_float(info.get("ebitdaMargins")),
        roa=_parse_float(info.get("returnOnAssets")),
        roe=_parse_float(info.get("returnOnEquity")),
        roi=_parse_float(info.get("returnOnInvestment")),
        dividend_yield=_yahoo_dividend_yield(info),
        dividend_payout_ratio=_parse_float(info.get("payoutRatio")),
        beta=_parse_float(info.get("beta")),
        shares_outstanding=_parse_int(info.get("sharesOutstanding")),
        float_shares=_parse_int(info.get("floatShares")),
        market_cap=_parse_int(info.get("marketCap")),
        high_52w=_parse_float(info.get("fiftyTwoWeekHigh")),
        low_52w=_parse_float(info.get("fiftyTwoWeekLow")),
        avg_volume=_parse_int(info.get("averageDailyVolume10Day") or info.get("averageVolume")),
        pb_ratio=_parse_float(info.get("priceToBook")),
        ps_ratio=_parse_float(info.get("priceToSalesTrailing12Months")),
        ev_ebitda=_parse_float(info.get("enterpriseToEbitda")),
        book_value=_parse_float(info.get("bookValue")),
        book_value_as_of=_epoch_to_date(info.get("mostRecentQuarter")),
        total_debt=total_debt,
        total_cash=total_cash,
        net_debt=net_debt,
        ebitda=ebitda,
        net_debt_to_ebitda=_net_debt_to_ebitda(net_debt, ebitda),
        price=_yahoo_price(info),
        currency=_parse_str(info.get("currency")),
        financial_currency=_parse_str(info.get("financialCurrency")),
        revenue=_parse_int(info.get("totalRevenue")),
        revenue_growth=_parse_float(info.get("revenueGrowth")),
        earnings_growth=_parse_float(info.get("earningsGrowth")),
    )

    # Price and currency alone (e.g. a fund Yahoo has no ratios for) do not
    # count as fundamentals; fall through to the next provider instead, without
    # fetching statements a fund does not have.
    return _with_yahoo_statements(stock, result) if _has_fundamentals(result) else None


def _fetch_fundamentals_from_alpha_vantage(ticker: str, api_key: str) -> Optional[Fundamentals]:
    """Return Alpha Vantage OVERVIEW fundamentals, or ``None`` when it has none.

    OVERVIEW covers US listings; for others, and when rate-limited, Alpha
    Vantage answers 200 with a ``Note``/``Information``/``Error Message``
    payload instead of data.
    """

    params = {"function": "OVERVIEW", "symbol": ticker, "apikey": api_key}
    resp = requests.get(ALPHA_VANTAGE_URL, params=params, timeout=10)
    resp.raise_for_status()
    data = resp.json()
    if not isinstance(data, dict) or any(key in data for key in _ALPHA_VANTAGE_NOTICE_KEYS):
        return None

    ebitda = _parse_int(data.get("EBITDA"))
    result = Fundamentals(
        ticker=ticker.upper(),
        name=_parse_str(data.get("Name")),
        source="alpha_vantage",
        peg_ratio=_parse_float(data.get("PEG")),
        pe_ratio=_parse_float(data.get("TrailingPE") or data.get("PERatio")),
        forward_pe=_parse_float(data.get("ForwardPE")),
        de_ratio=_parse_float(data.get("DebtToEquityTTM")),
        lt_de_ratio=_parse_float(data.get("LongTermDebtToEquity")),
        interest_coverage=_parse_float(data.get("InterestCoverage")),
        current_ratio=_parse_float(data.get("CurrentRatio")),
        quick_ratio=_parse_float(data.get("QuickRatio")),
        fcf=_parse_float(data.get("FreeCashFlowTTM")),
        eps=_parse_float(data.get("EPS")),
        # GrossProfitTTM is an amount; every other source gives the margin as a fraction.
        gross_margin=_ratio(_parse_float(data.get("GrossProfitTTM")), _parse_float(data.get("RevenueTTM"))),
        operating_margin=_parse_float(data.get("OperatingMarginTTM")),
        net_margin=_parse_float(data.get("NetProfitMarginTTM")),
        ebitda_margin=_parse_float(data.get("EbitdaMarginTTM") or data.get("EBITDAMarginTTM")),
        roa=_parse_float(data.get("ReturnOnAssetsTTM")),
        roe=_parse_float(data.get("ReturnOnEquityTTM")),
        roi=_parse_float(data.get("ReturnOnInvestmentTTM")),
        # Alpha Vantage already reports DividendYield as a fraction.
        dividend_yield=_parse_float(data.get("DividendYield")),
        dividend_payout_ratio=_parse_float(data.get("PayoutRatio")),
        beta=_parse_float(data.get("Beta")),
        shares_outstanding=_parse_int(data.get("SharesOutstanding")),
        float_shares=_parse_int(data.get("SharesFloat")),
        market_cap=_parse_int(data.get("MarketCapitalization")),
        high_52w=_parse_float(data.get("52WeekHigh")),
        low_52w=_parse_float(data.get("52WeekLow")),
        avg_volume=_parse_int(data.get("AverageDailyVolume10Day")),
        pb_ratio=_parse_float(data.get("PriceToBookRatio")),
        ps_ratio=_parse_float(data.get("PriceToSalesRatioTTM")),
        ev_ebitda=_parse_float(data.get("EVToEBITDA")),
        ebitda=ebitda,
        book_value=_parse_float(data.get("BookValue")),
        book_value_as_of=_parse_str(data.get("LatestQuarter")),
        financial_currency=_parse_str(data.get("Currency")),
        revenue=_parse_int(data.get("RevenueTTM")),
        revenue_growth=_parse_float(data.get("QuarterlyRevenueGrowthYOY")),
        earnings_growth=_parse_float(data.get("QuarterlyEarningsGrowthYOY")),
    )
    return result if _has_fundamentals(result) else None


def _stored_closes(ticker: str) -> pd.Series:
    """Daily closes for ``ticker`` from the timeseries cache, oldest first; never fetched.

    Empty when the ticker has no exchange suffix, nothing is cached, or the
    cache cannot be read. Isolated zero-volume spikes are dropped, as the
    instrument chart does.
    """

    base, sep, exchange = ticker.upper().rpartition(".")
    if not sep or not base or not exchange:
        return pd.Series(dtype=float)
    try:
        # Deferred so importing the screener does not pull in the cache stack.
        from backend.timeseries.cache import load_cached_meta_timeseries_full
        from backend.timeseries.outlier_guard import drop_zero_volume_spikes

        df = load_cached_meta_timeseries_full(base, exchange)
        df = drop_zero_volume_spikes(df, ticker=base, exchange=exchange)
    except Exception:  # noqa: BLE001 - a cache problem must not fail the fundamentals call
        logger.debug("No stored closes for %s", ticker, exc_info=True)
        return pd.Series(dtype=float)
    if df.empty or "Close" not in df or "Date" not in df:
        return pd.Series(dtype=float)
    closes = pd.Series(pd.to_numeric(df["Close"], errors="coerce").to_numpy(), index=pd.to_datetime(df["Date"]))
    closes = closes[closes > 0].dropna()
    return closes.sort_index()


def _stored_range_52w(ticker: str, reference: Optional[float]) -> Optional[Tuple[float, float]]:
    """``(high, low)`` of the trailing year's stored closes in the units of ``reference``.

    ``reference`` is a provider price for the instrument. ``None`` unless the
    stored closes cover the whole trailing year without a gap longer than
    ``_RANGE_52W_COVERAGE_SLACK_DAYS``, and their last close matches
    ``reference`` (as is, or after a pence/pounds x100 rescale), so the stored
    and provider values are known to be in the same units.
    """

    if reference is None or reference <= 0:
        return None
    closes = _stored_closes(ticker)
    if closes.empty:
        return None
    today = pd.Timestamp(date.today())
    slack = pd.Timedelta(days=_RANGE_52W_COVERAGE_SLACK_DAYS)
    year_ago = today - pd.Timedelta(days=365)
    if closes.index[0] > year_ago + slack or closes.index[-1] < today - slack:
        return None
    window = closes[closes.index >= year_ago]
    if window.index.to_series().diff().max() > slack:
        return None
    last = float(window.iloc[-1])
    scale = min((1.0, 100.0, 0.01), key=lambda f: abs(math.log(last * f / reference)))
    if abs(math.log(last * scale / reference)) > math.log1p(_RANGE_52W_PRICE_TOLERANCE):
        return None
    return round(float(window.max()) * scale, 6), round(float(window.min()) * scale, 6)


def _unit_reference(result: Fundamentals) -> Optional[float]:
    """A price in the units of ``result``'s 52-week range: its price, else the range's midpoint.

    Alpha Vantage supplies no price; the geometric midpoint of its own range
    still tells pence from pounds, which differ by a factor of 100.
    """

    if result.price is not None and result.price > 0:
        return result.price
    bounds = [v for v in (result.high_52w, result.low_52w) if v is not None and v > 0]
    return math.prod(bounds) ** (1 / len(bounds)) if bounds else None


def _checked_range_52w(result: Fundamentals) -> Fundamentals:
    """``result`` with a 52-week high/low the stored closes contradict replaced by theirs.

    Providers' summary fields can be far off (Yahoo gave ERNS.L, an ultrashort
    bond ETF, a 52-week high of 122.84 against closes of 98-102.5). A value is
    kept when it is within ``_RANGE_52W_TOLERANCE`` of the stored range, and
    whenever there is no usable stored history. A value the provider did not
    supply stays ``None``.
    """

    if result.high_52w is None and result.low_52w is None:
        return result
    stored = _stored_range_52w(result.ticker, _unit_reference(result))
    if stored is None:
        return result
    update: Dict[str, float] = {}
    for field, provided, reference in (
        ("high_52w", result.high_52w, stored[0]),
        ("low_52w", result.low_52w, stored[1]),
    ):
        if provided is not None and abs(provided - reference) > _RANGE_52W_TOLERANCE * reference:
            logger.warning(
                "%s %s %s from %s disagrees with stored closes; using %s",
                result.ticker,
                field,
                provided,
                result.source,
                reference,
            )
            update[field] = reference
    return result.model_copy(update=update) if update else result


def _alpha_vantage_key(cfg) -> Optional[str]:
    """The configured Alpha Vantage key, or ``None`` when there is no real one (unset or "demo")."""

    key = (cfg.alpha_vantage_key or "").strip()
    return key if key and key.lower() != ALPHA_VANTAGE_DEMO_KEY else None


def fetch_fundamentals(ticker: str) -> Fundamentals:
    """Return key metrics for ``ticker`` using Yahoo Finance with Alpha Vantage
    fallback, utilising a simple in-memory cache.

    The result's ``source`` names the provider and ``as_of`` the fetch date.
    When neither provider has data (Alpha Vantage is skipped without a real
    key) every value is ``None`` with ``source=None``; that result is not
    cached, so a transient provider failure is retried on the next call.
    Alpha Vantage HTTP errors still raise.
    """

    cfg = _current_config()
    api_key = _alpha_vantage_key(cfg)

    # "AV." and "AV.L" are one instrument: fetch, cache and report it as "AV.L".
    ticker = canonical_ticker(ticker) or ticker
    fallback = getattr(cfg, "offline_fundamentals_ticker", None)
    canonical = canonical_cache_ticker(
        ticker,
        offline_mode=bool(cfg.offline_mode),
        fallback=fallback,
    )
    key = (canonical, date.today().isoformat())
    offline_flag = bool(cfg.offline_mode)
    now = datetime.now(UTC)

    cached_entry = _CACHE.get(key)
    cached_offline = _CACHE_OFFLINE.get(key)
    if cached_entry is not None:
        if cached_offline == offline_flag:
            cached_at, cached_value = cached_entry
            if now - cached_at < timedelta(seconds=_CACHE_TTL_SECONDS):
                return cached_value
        else:
            _CACHE.pop(key, None)

    yahoo_result = None
    if not cfg.offline_mode:
        try:
            yahoo_result = _fetch_fundamentals_from_yahoo(ticker)
        except Exception:
            yahoo_result = None

    result = yahoo_result
    if result is None and api_key is not None:
        result = _fetch_fundamentals_from_alpha_vantage(ticker, api_key)
    if result is None:
        return Fundamentals(ticker=canonical)

    result = _checked_range_52w(result.model_copy(update={"ticker": canonical, "as_of": key[1]}))
    _CACHE[key] = (datetime.now(UTC), result)
    _CACHE_OFFLINE[key] = offline_flag
    return result


def screen(
    tickers: List[str],
    *,
    peg_max: Optional[float] = None,
    pe_max: Optional[float] = None,
    de_max: Optional[float] = None,
    lt_de_max: Optional[float] = None,
    interest_coverage_min: Optional[float] = None,
    current_ratio_min: Optional[float] = None,
    quick_ratio_min: Optional[float] = None,
    fcf_min: Optional[float] = None,
    eps_min: Optional[float] = None,
    gross_margin_min: Optional[float] = None,
    operating_margin_min: Optional[float] = None,
    net_margin_min: Optional[float] = None,
    ebitda_margin_min: Optional[float] = None,
    roa_min: Optional[float] = None,
    roe_min: Optional[float] = None,
    roi_min: Optional[float] = None,
    dividend_yield_min: Optional[float] = None,
    dividend_payout_ratio_max: Optional[float] = None,
    beta_max: Optional[float] = None,
    shares_outstanding_min: Optional[int] = None,
    float_shares_min: Optional[int] = None,
    market_cap_min: Optional[int] = None,
    high_52w_max: Optional[float] = None,
    low_52w_min: Optional[float] = None,
    avg_volume_min: Optional[int] = None,
    pb_max: Optional[float] = None,
    ps_max: Optional[float] = None,
    ev_ebitda_max: Optional[float] = None,
    revenue_growth_min: Optional[float] = None,
    earnings_growth_min: Optional[float] = None,
) -> List[Fundamentals]:
    """Fetch fundamentals for multiple tickers and filter based on thresholds."""

    results: List[Fundamentals] = []
    for tkr in tickers:
        try:
            f = fetch_fundamentals(tkr)
        except Exception:
            # Skip tickers that fail to fetch; continue with others
            continue

        if peg_max is not None and (f.peg_ratio is None or f.peg_ratio > peg_max):
            continue
        if pe_max is not None and (f.pe_ratio is None or f.pe_ratio > pe_max):
            continue
        if de_max is not None and (f.de_ratio is None or f.de_ratio > de_max):
            continue
        if lt_de_max is not None and (f.lt_de_ratio is None or f.lt_de_ratio > lt_de_max):
            continue
        if interest_coverage_min is not None and (
            f.interest_coverage is None or f.interest_coverage < interest_coverage_min
        ):
            continue
        if current_ratio_min is not None and (f.current_ratio is None or f.current_ratio < current_ratio_min):
            continue
        if quick_ratio_min is not None and (f.quick_ratio is None or f.quick_ratio < quick_ratio_min):
            continue
        if fcf_min is not None and (f.fcf is None or f.fcf < fcf_min):
            continue
        if eps_min is not None and (f.eps is None or f.eps < eps_min):
            continue
        if gross_margin_min is not None and (f.gross_margin is None or f.gross_margin < gross_margin_min):
            continue
        if operating_margin_min is not None and (
            f.operating_margin is None or f.operating_margin < operating_margin_min
        ):
            continue
        if net_margin_min is not None and (f.net_margin is None or f.net_margin < net_margin_min):
            continue
        if ebitda_margin_min is not None and (f.ebitda_margin is None or f.ebitda_margin < ebitda_margin_min):
            continue
        if roa_min is not None and (f.roa is None or f.roa < roa_min):
            continue
        if roe_min is not None and (f.roe is None or f.roe < roe_min):
            continue
        if roi_min is not None and (f.roi is None or f.roi < roi_min):
            continue
        if dividend_yield_min is not None and (f.dividend_yield is None or f.dividend_yield < dividend_yield_min):
            continue
        if dividend_payout_ratio_max is not None and (
            f.dividend_payout_ratio is None or f.dividend_payout_ratio > dividend_payout_ratio_max
        ):
            continue
        if beta_max is not None and (f.beta is None or f.beta > beta_max):
            continue
        if shares_outstanding_min is not None and (
            f.shares_outstanding is None or f.shares_outstanding < shares_outstanding_min
        ):
            continue
        if float_shares_min is not None and (f.float_shares is None or f.float_shares < float_shares_min):
            continue
        if market_cap_min is not None and (f.market_cap is None or f.market_cap < market_cap_min):
            continue
        if high_52w_max is not None and (f.high_52w is None or f.high_52w > high_52w_max):
            continue
        if low_52w_min is not None and (f.low_52w is None or f.low_52w < low_52w_min):
            continue
        if avg_volume_min is not None and (f.avg_volume is None or f.avg_volume < avg_volume_min):
            continue
        if pb_max is not None and (f.pb_ratio is None or f.pb_ratio > pb_max):
            continue
        if ps_max is not None and (f.ps_ratio is None or f.ps_ratio > ps_max):
            continue
        if ev_ebitda_max is not None and (f.ev_ebitda is None or f.ev_ebitda > ev_ebitda_max):
            continue
        if revenue_growth_min is not None and (f.revenue_growth is None or f.revenue_growth < revenue_growth_min):
            continue
        if earnings_growth_min is not None and (f.earnings_growth is None or f.earnings_growth < earnings_growth_min):
            continue
        results.append(f)

    return results
