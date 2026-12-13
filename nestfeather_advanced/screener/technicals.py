"""Per-instrument technical indicators from the app's daily closes.

Computed from closing prices only (the price cache holds no intraday high/low),
so range-based indicators such as ATR are not offered. Covers:

* **Trend**: 20/50/200-day simple moving averages, the price against each, the
  golden/death cross state of the 50 against the 200 and when it last crossed.
* **Momentum**: 14-day RSI (Wilder smoothing), MACD (12/26/9) with its last
  signal-line crossover, and 1/3/6/12-month total returns.
* **Range**: Bollinger bands (20 days, 2 standard deviations) and %B, the 52-week
  high/low and the price's position in that range.
* **Relative strength**: the instrument's return less its benchmark's (the same
  benchmark the valuation profile uses) over 3 and 12 months. Empty, with a
  warning, for a bond, cash, commodity or unclassifiable fund that has no
  ``benchmark`` in its metadata: the default benchmarks are equity indices.

Returns and relative strength are **total returns** -- the traded closes with
the instrument's stored dividends reinvested (leonarduk/NestFeather#9370) -- so an
income fund is not understated by its yield. ``return_basis`` (and the
benchmark's ``benchmark_return_basis``) is ``"price"`` instead when no dividend
history is stored for the ticker, with a warning. Every price-level reading
(averages, RSI, MACD, Bollinger bands, the 52-week range) stays on the traded
price.

``signals`` restates the readings in plain words -- descriptions of the chart,
not recommendations. An indicator without enough history is ``None``, never
estimated. Percentages are fractions (0.05 = 5%); price levels are in the
series' own units (pence for a ``GBX`` quote).
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd
from pydantic import BaseModel, Field

from backend.common.instruments import get_instrument_meta
from backend.common.ticker_utils import canonical_ticker
from backend.timeseries.total_return import PRICE_RETURN_BASIS, DividendLoader, total_return_closes_for

from nestfeather_advanced.screener import failure_reason
from nestfeather_advanced.screener.valuation import (
    STALE_PRICE_DAYS,
    BenchmarkInfo,
    PriceLoader,
    _clean_series,
    _meta_str,
    default_price_loader,
    resolve_benchmark,
)

# Two years: 200 trading days for the long average plus room to find its last cross.
HISTORY_DAYS = 2 * 365
SMA_WINDOWS = (20, 50, 200)
RSI_PERIOD = 14
RSI_OVERBOUGHT = 70.0
RSI_OVERSOLD = 30.0
MACD_FAST, MACD_SLOW, MACD_SIGNAL = 12, 26, 9
BOLLINGER_WINDOW, BOLLINGER_STDDEV = 20, 2.0
RANGE_DAYS = 365
# Calendar-day lookbacks for period returns.
RETURN_PERIODS = {"1m": 30, "3m": 91, "6m": 182, "1y": 365}
RELATIVE_PERIODS = ("3m", "1y")


class MovingAverages(BaseModel):
    sma_20: Optional[float] = None
    sma_50: Optional[float] = None
    sma_200: Optional[float] = None
    # price / SMA - 1
    vs_sma_20: Optional[float] = None
    vs_sma_50: Optional[float] = None
    vs_sma_200: Optional[float] = None
    # "uptrend" (price > SMA50 > SMA200), "downtrend" (price < SMA50 < SMA200) or "mixed".
    trend: Optional[str] = None
    # "golden" while SMA50 > SMA200, "death" while below.
    cross_state: Optional[str] = None
    last_cross: Optional[str] = None
    last_cross_date: Optional[str] = None


class Rsi(BaseModel):
    value: Optional[float] = None
    period: int = RSI_PERIOD
    # "overbought" (>= 70), "oversold" (<= 30) or "neutral".
    zone: Optional[str] = None


class Macd(BaseModel):
    macd: Optional[float] = None
    signal: Optional[float] = None
    histogram: Optional[float] = None
    # "bullish" (MACD crossed above signal) or "bearish"; with its date.
    last_crossover: Optional[str] = None
    last_crossover_date: Optional[str] = None


class Bollinger(BaseModel):
    upper: Optional[float] = None
    middle: Optional[float] = None
    lower: Optional[float] = None
    # (price - lower) / (upper - lower): 0 = lower band, 1 = upper band.
    percent_b: Optional[float] = None
    # (upper - lower) / middle
    bandwidth: Optional[float] = None


class Range52w(BaseModel):
    high: Optional[float] = None
    high_date: Optional[str] = None
    low: Optional[float] = None
    low_date: Optional[str] = None
    # (price - low) / (high - low): 0 = at the low, 1 = at the high.
    position: Optional[float] = None
    # price / high - 1
    from_high: Optional[float] = None


class RelativeStrength(BaseModel):
    benchmark: BenchmarkInfo
    # Instrument return less benchmark return over the period.
    excess_3m: Optional[float] = None
    excess_1y: Optional[float] = None
    # "total" or "price": the basis of the benchmark's returns; None without one.
    benchmark_return_basis: Optional[str] = None


class TechnicalsQuality(BaseModel):
    price_last_date: Optional[str] = None
    price_stale: Optional[bool] = None
    data_points: int = 0
    warnings: List[str] = Field(default_factory=list)


class InstrumentTechnicals(BaseModel):
    ticker: str
    name: Optional[str] = None
    price: Optional[float] = None
    price_currency: Optional[str] = None
    as_of: Optional[str] = None
    moving_averages: MovingAverages = Field(default_factory=MovingAverages)
    rsi: Rsi = Field(default_factory=Rsi)
    macd: Macd = Field(default_factory=Macd)
    bollinger: Bollinger = Field(default_factory=Bollinger)
    range_52w: Range52w = Field(default_factory=Range52w)
    returns: Dict[str, Optional[float]] = Field(default_factory=dict)
    # "total" (dividends reinvested) or "price" (no stored dividend history) for
    # ``returns`` and the instrument side of ``relative_strength``.
    return_basis: Optional[str] = None
    relative_strength: RelativeStrength
    signals: List[str] = Field(default_factory=list)
    data_quality: TechnicalsQuality = Field(default_factory=TechnicalsQuality)


# ───────────────────────────── indicators ──────────────────────────────


def _num(value: Any, digits: int = 4) -> Optional[float]:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return round(parsed, digits) if np.isfinite(parsed) else None


def _iso(ts: Any) -> str:
    return pd.Timestamp(ts).date().isoformat()


def sma(closes: pd.Series, window: int) -> Optional[float]:
    if len(closes) < window:
        return None
    return float(closes.iloc[-window:].mean())


def rsi(closes: pd.Series, period: int = RSI_PERIOD) -> Optional[float]:
    """Wilder's RSI: the first ``period`` changes are averaged, later ones smoothed by 1/period."""

    if len(closes) <= period:
        return None
    delta = closes.diff().to_numpy()[1:]
    gains, losses = np.clip(delta, 0, None), np.clip(-delta, 0, None)
    gain, loss = gains[:period].mean(), losses[:period].mean()
    for up, down in zip(gains[period:], losses[period:]):
        gain = (gain * (period - 1) + up) / period
        loss = (loss * (period - 1) + down) / period
    if loss == 0:
        return 100.0 if gain > 0 else 50.0
    return float(100 - 100 / (1 + gain / loss))


def _last_cross(fast: pd.Series, slow: pd.Series) -> tuple[Optional[str], Optional[str]]:
    """Direction ("up"/"down") and date of the last time ``fast`` crossed ``slow``.

    Days where the two are exactly equal are skipped: touching and turning back
    is not a cross, and a cross through an equal day is dated to the first day
    ``fast`` is on the new side.
    """

    diff = (fast - slow).dropna()
    sign = np.sign(diff)
    sign = sign[sign != 0]
    changes = sign[sign != sign.shift()].iloc[1:]
    if changes.empty:
        return None, None
    return ("up" if changes.iloc[-1] > 0 else "down"), _iso(changes.index[-1])


def macd(closes: pd.Series) -> Macd:
    if len(closes) < MACD_SLOW + MACD_SIGNAL:
        return Macd()
    line = closes.ewm(span=MACD_FAST, adjust=False).mean() - closes.ewm(span=MACD_SLOW, adjust=False).mean()
    signal = line.ewm(span=MACD_SIGNAL, adjust=False).mean()
    # Skip the warm-up so an early crossing of two unsettled averages is not reported.
    direction, when = _last_cross(line.iloc[MACD_SLOW:], signal.iloc[MACD_SLOW:])
    return Macd(
        macd=_num(line.iloc[-1]),
        signal=_num(signal.iloc[-1]),
        histogram=_num(line.iloc[-1] - signal.iloc[-1]),
        last_crossover={"up": "bullish", "down": "bearish"}.get(direction or ""),
        last_crossover_date=when,
    )


def bollinger(closes: pd.Series) -> Bollinger:
    if len(closes) < BOLLINGER_WINDOW:
        return Bollinger()
    window = closes.iloc[-BOLLINGER_WINDOW:]
    middle = float(window.mean())
    spread = BOLLINGER_STDDEV * float(window.std(ddof=0))
    upper, lower = middle + spread, middle - spread
    price = float(closes.iloc[-1])
    return Bollinger(
        upper=_num(upper),
        middle=_num(middle),
        lower=_num(lower),
        percent_b=_num((price - lower) / (upper - lower)) if upper > lower else None,
        bandwidth=_num((upper - lower) / middle) if middle else None,
    )


def range_52w(closes: pd.Series) -> Range52w:
    if closes.empty:
        return Range52w()
    window = closes[closes.index >= closes.index[-1] - pd.Timedelta(days=RANGE_DAYS)]
    high, low, price = float(window.max()), float(window.min()), float(closes.iloc[-1])
    return Range52w(
        high=_num(high),
        high_date=_iso(window.idxmax()),
        low=_num(low),
        low_date=_iso(window.idxmin()),
        position=_num((price - low) / (high - low)) if high > low else None,
        from_high=_num(price / high - 1),
    )


def period_return(closes: pd.Series, days: int) -> Optional[float]:
    """Return from the last close on or before ``days`` ago to the latest close.

    ``None`` when the history does not reach back that far.
    """

    if closes.empty:
        return None
    start = closes.index[-1] - pd.Timedelta(days=days)
    if closes.index[0] > start:
        return None
    base = closes[closes.index <= start].iloc[-1]
    return _num(closes.iloc[-1] / base - 1)


def moving_averages(closes: pd.Series) -> MovingAverages:
    result = MovingAverages()
    if closes.empty:
        return result
    price = float(closes.iloc[-1])
    for window in SMA_WINDOWS:
        value = sma(closes, window)
        setattr(result, f"sma_{window}", _num(value))
        setattr(result, f"vs_sma_{window}", _num(price / value - 1) if value else None)
    if result.sma_50 is not None and result.sma_200 is not None:
        if price > result.sma_50 > result.sma_200:
            result.trend = "uptrend"
        elif price < result.sma_50 < result.sma_200:
            result.trend = "downtrend"
        else:
            result.trend = "mixed"
        result.cross_state = "golden" if result.sma_50 > result.sma_200 else "death"
        fast = closes.rolling(50).mean()
        slow = closes.rolling(200).mean()
        direction, when = _last_cross(fast, slow)
        result.last_cross = {"up": "golden", "down": "death"}.get(direction or "")
        result.last_cross_date = when
    return result


def _signals(t: InstrumentTechnicals) -> List[str]:
    """Plain-language readings of the indicators: what the chart shows, not what to do."""

    out: List[str] = []
    ma = t.moving_averages
    if ma.trend == "uptrend":
        out.append("Price is above its 50-day and 200-day averages, with the 50 above the 200 (uptrend).")
    elif ma.trend == "downtrend":
        out.append("Price is below its 50-day and 200-day averages, with the 50 below the 200 (downtrend).")
    if ma.last_cross and ma.last_cross_date:
        out.append(f"Last {ma.last_cross} cross (50-day vs 200-day average) on {ma.last_cross_date}.")
    if t.rsi.zone == "overbought":
        out.append(f"RSI {t.rsi.value:.0f} is in overbought territory (70 or above).")
    elif t.rsi.zone == "oversold":
        out.append(f"RSI {t.rsi.value:.0f} is in oversold territory (30 or below).")
    if t.macd.last_crossover and t.macd.last_crossover_date:
        out.append(
            f"MACD last crossed {'above' if t.macd.last_crossover == 'bullish' else 'below'} "
            f"its signal line on {t.macd.last_crossover_date} ({t.macd.last_crossover})."
        )
    pb = t.bollinger.percent_b
    if pb is not None and pb > 1:
        out.append("Price closed above its upper Bollinger band.")
    elif pb is not None and pb < 0:
        out.append("Price closed below its lower Bollinger band.")
    r = t.range_52w
    if r.position is not None and r.position >= 0.95:
        out.append("Price is at or near its 52-week high.")
    elif r.position is not None and r.position <= 0.05:
        out.append("Price is at or near its 52-week low.")
    rs = t.relative_strength
    if rs.excess_1y is not None:
        word = "outperformed" if rs.excess_1y >= 0 else "underperformed"
        out.append(f"Over 12 months it {word} {rs.benchmark.name or rs.benchmark.ticker} by {abs(rs.excess_1y):.1%}.")
    return out


# ───────────────────────────── entry point ──────────────────────────────


def _safe_load(loader: PriceLoader, ticker: str, warnings: List[str]) -> pd.Series:
    try:
        return _clean_series(loader(ticker, HISTORY_DAYS))
    except Exception as exc:  # a missing benchmark must not sink the instrument's own readings
        warnings.append(f"Price history for {ticker} could not be loaded: {failure_reason(exc)}")
        return pd.Series(dtype=float)


def _total_return(
    closes: pd.Series, ticker: str, load_dividends: Optional[DividendLoader], warnings: List[str]
) -> tuple[pd.Series, str]:
    """``closes`` with stored dividends reinvested; price closes, with a warning, without a dividend history."""

    levels, basis = total_return_closes_for(closes, ticker, load_dividends=load_dividends)
    if basis == PRICE_RETURN_BASIS:
        warnings.append(
            f"No dividend history is stored for {ticker}, so its returns are price returns "
            "and leave out any income it pays."
        )
    return levels, basis


def _relative_strength(
    result: InstrumentTechnicals,
    own_levels: pd.Series,
    load_prices: PriceLoader,
    load_dividends: Optional[DividendLoader],
    warnings: List[str],
) -> None:
    """Fill ``result.relative_strength`` from total returns of the instrument and its benchmark."""

    rs = result.relative_strength
    bench_ticker = rs.benchmark.ticker
    if bench_ticker is None:
        return
    if bench_ticker == result.ticker:
        bench_levels, rs.benchmark_return_basis = own_levels, result.return_basis
    else:
        bench_closes = _safe_load(load_prices, bench_ticker, warnings)
        if bench_closes.empty:
            return
        bench_levels, rs.benchmark_return_basis = _total_return(bench_closes, bench_ticker, load_dividends, warnings)
    # Compare over the same end date so a staler benchmark series does not skew the gap.
    aligned = bench_levels[bench_levels.index <= own_levels.index[-1]]
    for label in RELATIVE_PERIODS:
        own = result.returns.get(label)
        bench = period_return(aligned, RETURN_PERIODS[label])
        if own is not None and bench is not None:
            setattr(rs, f"excess_{label}", _num(own - bench))


def _price_readings(result: InstrumentTechnicals, closes: pd.Series) -> None:
    """The traded-price indicators: averages, RSI, MACD, Bollinger bands and the 52-week range."""

    result.moving_averages = moving_averages(closes)
    rsi_value = rsi(closes)
    zone = None
    if rsi_value is not None:
        zone = "overbought" if rsi_value >= RSI_OVERBOUGHT else "oversold" if rsi_value <= RSI_OVERSOLD else "neutral"
    result.rsi = Rsi(value=_num(rsi_value, 2), zone=zone)
    result.macd = macd(closes)
    result.bollinger = bollinger(closes)
    result.range_52w = range_52w(closes)


def instrument_technicals(
    ticker: str,
    *,
    load_prices: PriceLoader = default_price_loader,
    meta: Optional[Dict[str, Any]] = None,
    today: Optional[date] = None,
    load_dividends: Optional[DividendLoader] = None,
) -> InstrumentTechnicals:
    """Assemble the technical indicators for ``ticker`` from its daily closes.

    ``load_dividends(symbol, exchange)`` overrides the app's stored dividends;
    ``None`` from it means "no dividend history" (price-return fallback).
    """

    ticker = canonical_ticker(ticker)
    if not ticker:
        raise ValueError("ticker is required")
    today = today or date.today()
    meta = get_instrument_meta(ticker) if meta is None else meta
    meta = meta or {}
    warnings: List[str] = []

    benchmark = resolve_benchmark(ticker, meta)
    closes = _safe_load(load_prices, ticker, warnings)
    result = InstrumentTechnicals(
        ticker=ticker,
        name=_meta_str(meta, "name"),
        price_currency=_meta_str(meta, "currency"),
        relative_strength=RelativeStrength(benchmark=benchmark),
    )
    quality = result.data_quality
    quality.data_points = len(closes)
    if closes.empty:
        warnings.append("No price history is available, so no indicators could be computed.")
        if benchmark.note:
            warnings.append(benchmark.note)
        quality.warnings = warnings
        return result

    last = closes.index[-1].date()
    result.price = _num(closes.iloc[-1])
    result.as_of = last.isoformat()
    quality.price_last_date = last.isoformat()
    quality.price_stale = (today - last) > timedelta(days=STALE_PRICE_DAYS)
    if quality.price_stale:
        warnings.append(f"Latest close is from {last.isoformat()}; the indicators describe that date.")
    if len(closes) < max(SMA_WINDOWS):
        warnings.append(
            f"Only {len(closes)} closes available; indicators needing more history (such as the "
            "200-day average) are left empty."
        )

    _price_readings(result, closes)
    levels, result.return_basis = _total_return(closes, ticker, load_dividends, warnings)
    result.returns = {label: period_return(levels, days) for label, days in RETURN_PERIODS.items()}
    _relative_strength(result, levels, load_prices, load_dividends, warnings)

    result.signals = _signals(result)
    if benchmark.note:
        warnings.append(benchmark.note)
    quality.warnings = warnings
    return result
