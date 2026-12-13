"""Stored series for ``backtest_portfolio`` (#411): GBP total-return indexes on a business-day grid.

Everything here reads files the nestfeather backend already stores in the data root and
never fetches:

- instrument prices: ``timeseries/meta/<SYM>_<EX>.parquet`` through
  ``load_cached_meta_timeseries_full`` (raw traded closes, split- but not
  dividend-adjusted, leonarduk/NestFeather#9340);
- dividends: ``timeseries/corporate_actions/<SYM>_<EX>.parquet`` through
  ``load_dividends``, reinvested on their ex-dates by ``total_return_index``,
  plus the date that file is confirmed complete from (``dividends_confirmed_from``,
  leonarduk/NestFeather#9567): a file with no dividends confirmed from before a
  span is a genuine non-payer there, not missing data;
- FX: ``timeseries/fx/<CCY>.parquet`` (GBP per unit) through ``load_fx_history``;
- Bank Rate and par gilt yields: ``timeseries/boe/<CODE>.parquet`` through
  ``load_boe_series`` (Bank Rate from 1970, par yields from 1993/2000);
- static long-history proxies, not refreshed (leonarduk/NestFeather#9879):
  ``timeseries/long_history/daily/<NAME>.parquet`` -- BoE zero-coupon gilt
  yields (``IUD{S,M,L}NZC``) and the interpolated monthly 10y gilt yield
  (``GILT10Y_MONTHLY``), read like a BoE series, and index closes (``SPGSCI``,
  ``GOLD``, ``GOLD_FRANKFURT``, ``US_MARKET``, ``US_SMALL_VALUE``) with no dividends.

A price series and its dividends share units (Yahoo reports both in the quote
units), and a backtest only uses ratios of one series, so pence vs pounds does not
change a return. What does matter is a pence/pound switch *inside* a history: a
~100x day-on-day step is undone here and reported, as is a one-day spike that
reverts. Values in another currency are converted to GBP with the stored FX rate.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
from typing import Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
from backend.timeseries import cache as ts_cache
from backend.timeseries.boe_rates import BOE_SERIES, load_boe_series
from backend.timeseries.cache import load_cached_meta_timeseries_full, load_fx_history
from backend.timeseries.corporate_actions import dividends_confirmed_from, load_dividends
from backend.timeseries.total_return import total_return_index

# The grid starts where the stored Bank Rate starts (1970, from the BoE's Bank Rate history).
GRID_START = pd.Timestamp("1970-01-01")
# An index file that stops (GOLD_FRANKFURT ends in 1998) is not carried forward past this
# many business days after its last close: a gap in a chain stays a gap.
INDEX_END_GRACE = 10
# A series starting this many business days after a date still counts as covering it.
GRACE_DAYS = 5
BUSINESS_DAYS_PER_YEAR = 252
# A day-on-day ratio in these bands is a pence/pound switch, not a market move.
_UNIT_SWITCH_BANDS = ((0.008, 0.012), (80.0, 125.0))
# A one-day move this big that the next day reverses is a bad print: the next move has the
# opposite sign, is itself large, and leaves the two-day change small.
_SPIKE_MOVE, _SPIKE_REVERT, _SPIKE_NET = 0.40, 0.28, 0.20
# A dividend this large relative to the last close before its ex-date is a unit
# mismatch, not income. A pence/pound mismatch is ~100x, so a 1-10% payment shows up
# as 100-1000%; a genuine return of capital paid as a special dividend alongside a
# share consolidation (3IN.L 2018 ~21%, AV.L 2022 ~25% of the cum price) stays below.
# Residual risk: a unit mismatch on a payment under 0.5% of the price stays under 50% and is kept as income.
_MAX_DIVIDEND_YIELD = 0.5
# A dividend-paying series whose first stored dividend is this long after a span
# starts is missing dividends for the start of that span.
DIVIDEND_LAG = pd.Timedelta(days=400)
NO_FX_CURRENCIES = {"GBP", "GBX", "GBp"}

PRICE, SYNTHETIC_GILT, CASH, INDEX = "price", "synthetic_gilt", "cash", "index"


@dataclasses.dataclass(frozen=True)
class SeriesSpec:
    """One stored or derived series a block or holding can run on."""

    key: str
    label: str
    kind: str = PRICE
    currency: str = "GBP"
    income: bool = True
    proxy: bool = False
    boe_code: Optional[str] = None
    duration: Optional[float] = None
    # Shortest horizon (calendar days) the series can answer: an interpolated monthly
    # series carries the level, not the daily moves, so shorter returns from it are noise.
    min_horizon_days: int = 0
    # A synthetic index-linked gilt: the stored monthly price index (``RPI``) whose change,
    # lagged this many months as the pre-2005 index-linked gilts were, accrues on top.
    inflation_code: Optional[str] = None
    inflation_lag_months: int = 8


@dataclasses.dataclass
class Loaded:
    """A series as a GBP total-return index on its own dates, plus what is known about its basis."""

    spec: SeriesSpec
    index: pd.Series
    first_dividend: Optional[pd.Timestamp]
    notes: List[str]
    # The stored dividends are complete from this date (None: not known).
    confirmed_from: Optional[pd.Timestamp] = None


def _dates(values) -> pd.DatetimeIndex:
    """``values`` as a time-zone-naive DatetimeIndex (cheap when they already are datetimes)."""
    index = values if isinstance(values, pd.DatetimeIndex) else pd.DatetimeIndex(values)
    return index.tz_localize(None) if index.tz is not None else index


def _empty() -> pd.Series:
    return pd.Series(dtype=float, index=pd.DatetimeIndex([]))


# -- loaders (the only functions that touch the data root; tests replace them) --


def load_closes(symbol: str, exchange: str) -> pd.Series:
    """Stored closes by date, oldest first; empty when nothing is stored."""
    frame = load_cached_meta_timeseries_full(symbol, exchange)
    if frame is None or frame.empty or "Close" not in frame.columns:
        return _empty()
    closes = pd.Series(pd.to_numeric(frame["Close"], errors="coerce").to_numpy(), index=_dates(frame["Date"]))
    return closes


def load_dividend_series(symbol: str, exchange: str) -> pd.Series:
    """Stored cash dividends per share by ex-date (quote units)."""
    return load_dividends(symbol, exchange)


def load_dividends_confirmed_from(symbol: str, exchange: str) -> Optional[pd.Timestamp]:
    """Date the stored dividends are complete from; ``None`` when no file records it."""
    return dividends_confirmed_from(symbol, exchange)


def load_fx(currency: str) -> pd.Series:
    """Stored GBP per unit of ``currency`` by date; empty when not stored."""
    frame = load_fx_history(currency)
    if frame.empty:
        return _empty()
    return pd.Series(frame["Rate"].to_numpy(dtype=float), index=_dates(frame["Date"]))


def _long_history(name: str) -> pd.DataFrame:
    """A static ``timeseries/long_history/daily/<name>.parquet`` file; empty when absent."""
    try:
        return pd.read_parquet(ts_cache._cache_path("long_history", "daily", f"{name}.parquet"))
    except FileNotFoundError:
        return pd.DataFrame(columns=["Date"])


def load_boe(code: str) -> pd.Series:
    """A stored Bank of England series (percent) by date: a refreshed one, else a long-history file."""
    frame = load_boe_series(code) if code in BOE_SERIES else _long_history(code)
    if frame.empty or "Value" not in frame.columns:
        return _empty()
    return pd.Series(pd.to_numeric(frame["Value"], errors="coerce").to_numpy(), index=_dates(frame["Date"]))


def load_index_closes(name: str) -> pd.Series:
    """Closes of a long-history index file by date (no dividends); empty when not stored."""
    frame = _long_history(name)
    if frame.empty or "Close" not in frame.columns:
        return _empty()
    return pd.Series(pd.to_numeric(frame["Close"], errors="coerce").to_numpy(), index=_dates(frame["Date"]))


# -- cleaning --


def _dedupe(series: pd.Series) -> pd.Series:
    series = series.dropna()
    series.index = _dates(series.index).normalize()
    series = series[~series.index.duplicated(keep="last")]
    return series.sort_index().astype(float)


def _repair_unit_switches(closes: pd.Series, key: str) -> Tuple[pd.Series, List[str]]:
    """Undo ~100x day-on-day steps (pence <-> pounds).

    Each switch rescales every close before it to the level after it. Ratios are
    taken from the raw series, so several switches compose correctly only if they
    are independent unit steps (e.g. pence -> pounds -> pence); more than one is
    unusual enough that it is reported for a manual check.
    """
    ratio = closes / closes.shift(1)
    in_band = np.zeros(len(closes), dtype=bool)
    for low, high in _UNIT_SWITCH_BANDS:
        in_band |= ratio.between(low, high).to_numpy()
    notes = []
    closes = closes.copy()
    for day in closes.index[in_band]:
        factor = float(ratio.loc[day])
        closes.loc[closes.index < day] *= factor
        notes.append(f"{key}: rescaled closes before {day.date()} by {factor:.4g} (pence/pound switch)")
    if len(notes) > 1:
        notes.append(f"{key}: {len(notes)} unit switches repaired; check this series by hand")
    return closes, notes


def _drop_spikes(closes: pd.Series, key: str) -> Tuple[pd.Series, List[str]]:
    move = closes.pct_change()
    after = move.shift(-1)
    net = (1 + move) * (1 + after) - 1
    spike = (
        (move.abs() > _SPIKE_MOVE)
        & (after.abs() > _SPIKE_REVERT)
        & (np.sign(move) != np.sign(after))
        & (net.abs() < _SPIKE_NET)
    )
    if not spike.any():
        return closes, []
    days = ", ".join(str(d.date()) for d in closes.index[spike][:5])
    return closes[~spike], [f"{key}: dropped {int(spike.sum())} one-day spike(s) that reverted ({days})"]


def clean_closes(raw: pd.Series, key: str) -> Tuple[pd.Series, List[str]]:
    """Positive, de-duplicated closes with unit switches undone and reverting spikes dropped."""
    closes = _dedupe(raw)
    closes = closes[closes > 0]
    closes, switch_notes = _repair_unit_switches(closes, key)
    closes, spike_notes = _drop_spikes(closes, key)
    return closes, switch_notes + spike_notes


def _plausible_dividends(dividends: pd.Series, closes: pd.Series, key: str) -> Tuple[pd.Series, List[str]]:
    if dividends is None or dividends.empty:
        return _empty(), []
    dividends = _dedupe(dividends)
    dividends = dividends[dividends > 0]
    # The cum-dividend price: on the ex-date itself the close has already fallen by
    # the payment, which overstates a large special dividend's share of the price.
    positions = closes.index.searchsorted(dividends.index, side="left")
    # A dividend on or before the first close has no prior close to check it against
    # (and is outside the series), so it is dropped rather than kept unchecked.
    checkable = positions > 0
    dividends, positions = dividends[checkable], positions[checkable]
    cum_close = pd.Series([float(closes.iloc[pos - 1]) for pos in positions], index=dividends.index, dtype=float)
    bad = dividends > _MAX_DIVIDEND_YIELD * cum_close
    if not bad.any():
        return dividends, []
    note = (
        f"{key}: ignored {int(bad.sum())} dividend(s) over {_MAX_DIVIDEND_YIELD:.0%} of the prior close (unit mismatch)"
    )
    return dividends[~bad], [note]


# -- series builders --


def to_gbp(index: pd.Series, currency: str, key: str) -> Tuple[pd.Series, List[str]]:
    if currency in NO_FX_CURRENCIES:
        return index, []
    fx = _dedupe(load_fx(currency))
    if fx.empty:
        raise ValueError(f"{key} is quoted in {currency} but no {currency} FX history is stored")
    rate = fx.reindex(fx.index.union(index.index)).ffill().reindex(index.index)
    converted = (index * rate).dropna()
    return converted, [f"{key}: converted from {currency} with the stored {currency}->GBP rate"]


def price_series(spec: SeriesSpec) -> Optional[Loaded]:
    """A stored instrument as a GBP total-return index; ``None`` when no closes are stored."""
    symbol, exchange = spec.key.rsplit(".", 1)
    closes, notes = clean_closes(load_closes(symbol, exchange), spec.key)
    if closes.empty:
        return None
    dividends, div_notes = _plausible_dividends(load_dividend_series(symbol, exchange), closes, spec.key)
    in_range = dividends[dividends.index > closes.index[0]]
    index = total_return_index(closes, in_range, base=1.0)
    index, fx_notes = to_gbp(index, spec.currency, spec.key)
    first_dividend = in_range.index[0] if not in_range.empty else None
    # Only an income series' basis depends on it (``backtest_tools.series_basis``): skip the read otherwise.
    confirmed_from = load_dividends_confirmed_from(symbol, exchange) if spec.income else None
    return Loaded(spec, index, first_dividend, notes + div_notes + fx_notes, confirmed_from)


def index_series(spec: SeriesSpec) -> Optional[Loaded]:
    """A long-history index as a GBP index; no dividends are stored, so an income one is price only."""
    closes, notes = clean_closes(load_index_closes(spec.key), spec.key)
    if closes.empty:
        return None
    index, fx_notes = to_gbp(closes / closes.iloc[0], spec.currency, spec.key)
    return Loaded(spec, index, None, notes + fx_notes)


def business_days(start: pd.Timestamp, end: pd.Timestamp) -> pd.DatetimeIndex:
    return pd.bdate_range(start, end)


def _on_days(series: pd.Series, days: pd.DatetimeIndex) -> pd.Series:
    """``series`` carried forward onto ``days`` (NaN before its first value)."""
    series = _dedupe(series)
    return series.reindex(series.index.union(days)).ffill().reindex(days)


def synthetic_gilt(spec: SeriesSpec) -> Optional[Loaded]:
    """Constant-maturity par gilt total-return index from a stored BoE par yield.

    Each business day returns ``-duration * (yield change) + yesterday's yield / 252``:
    the price move of a bond of that modified duration plus a day of carry.
    Convexity is ignored, which slightly understates large rallies and overstates
    large sell-offs. With ``inflation_code`` the yield is a real yield and the
    lagged price index's growth is added each day (an index-linked gilt).
    """
    raw = _dedupe(load_boe(spec.boe_code or ""))
    if raw.empty:
        return None
    days = business_days(max(GRID_START, raw.index[0]), raw.index[-1])
    yields = _on_days(raw, days) / 100.0
    daily = -(spec.duration or 0.0) * yields.diff() + yields.shift(1) / BUSINESS_DAYS_PER_YEAR
    index = (1.0 + daily.fillna(0.0)).cumprod()
    note = f"{spec.key}: synthetic from BoE {spec.boe_code} (duration {spec.duration}, carry yield/252 a day)"
    notes = [note]
    if spec.inflation_code:
        index = index * _inflation_growth(spec.inflation_code, spec.inflation_lag_months, days)
        notes.append(f"{spec.key}: plus {spec.inflation_code} growth lagged {spec.inflation_lag_months} months")
    return Loaded(spec, index.dropna(), None, notes)


def _inflation_growth(code: str, lag_months: int, days: pd.DatetimeIndex) -> pd.Series:
    """Growth of a monthly price index, lagged ``lag_months``, on ``days`` (log-linear within a month).

    Each month's value is placed at the start of the month ``lag_months`` later; after
    the last stored month the index is held (no inflation assumed). NaN before the first.
    """
    monthly = _dedupe(load_boe(code))
    if monthly.empty:
        raise ValueError(f"no {code} price index is stored for the index-linked proxy")
    monthly.index = monthly.index + pd.DateOffset(months=lag_months)
    logs = np.log(monthly)
    daily = logs.reindex(logs.index.union(days)).interpolate(method="time", limit_area="inside").ffill()
    growth = np.exp(daily.reindex(days))
    return growth / growth.dropna().iloc[0]


def bank_rate_percent(days: pd.DatetimeIndex) -> pd.Series:
    """Bank Rate (percent) on each of ``days``, carried forward; NaN before the stored history."""
    raw = load_boe("IUDBEDR")
    if raw.empty:
        raise ValueError("no Bank Rate (IUDBEDR) history is stored; pass a fixed cash_rate instead")
    return _on_days(raw, days)


def cash_index(days: pd.DatetimeIndex, fixed_rate: Optional[float]) -> pd.Series:
    """Cash growth index: each day accrues the previous day's rate, actual/365."""
    rate = pd.Series(float(fixed_rate), index=days) if fixed_rate is not None else bank_rate_percent(days)
    gap = pd.Series(days, index=days).diff().dt.days.fillna(0.0)
    growth = 1.0 + rate.shift(1).fillna(rate) / 100.0 * gap / 365.0
    return growth.cumprod()


# -- per-call store --


class SeriesStore:
    """Loads each series once per call and aligns it to one business-day grid."""

    def __init__(self, fixed_cash_rate: Optional[float]) -> None:
        self.fixed_cash_rate = fixed_cash_rate
        self._loaded: Dict[str, Optional[Loaded]] = {}
        self.grid: Optional[pd.DatetimeIndex] = None
        self._aligned: Dict[str, np.ndarray] = {}
        self._firsts: Dict[str, Optional[int]] = {}

    def load(self, spec: SeriesSpec) -> Optional[Loaded]:
        if spec.key not in self._loaded:
            self._loaded[spec.key] = self._build(spec)
        return self._loaded[spec.key]

    def _build(self, spec: SeriesSpec) -> Optional[Loaded]:
        if spec.kind == PRICE:
            return price_series(spec)
        if spec.kind == SYNTHETIC_GILT:
            return synthetic_gilt(spec)
        if spec.kind == INDEX:
            return index_series(spec)
        return None  # cash is built on the grid in fix_grid

    def last_date(self) -> pd.Timestamp:
        """The latest date any loaded series (or Bank Rate, when used) has a value for."""
        ends = [s.index.index[-1] for s in self._loaded.values() if s is not None and not s.index.empty]
        if self.fixed_cash_rate is None:
            bank_rate = _dedupe(load_boe("IUDBEDR"))
            if bank_rate.empty:
                raise ValueError("no Bank Rate (IUDBEDR) history is stored; pass a fixed cash_rate instead")
            ends.append(bank_rate.index[-1])
        # Only cash at a fixed rate: nothing stored bounds the run, so it may run to today.
        return max(ends) if ends else pd.Timestamp.today().normalize()

    def fix_grid(self, end: pd.Timestamp) -> pd.DatetimeIndex:
        self.grid = business_days(GRID_START, end)
        for key, loaded in self._loaded.items():
            if loaded is not None:
                self._aligned[key] = self._align(loaded)
        self._cash = cash_index(self.grid, self.fixed_cash_rate).to_numpy()
        return self.grid

    def _align(self, loaded: Loaded) -> np.ndarray:
        assert self.grid is not None
        values = np.array(_on_days(loaded.index, self.grid), dtype=float)
        if loaded.spec.kind == INDEX and not loaded.index.empty:
            stop = loaded.index.index[-1] + pd.offsets.BDay(INDEX_END_GRACE)
            values[self.grid > stop] = np.nan
        return values

    def values(self, spec: SeriesSpec) -> Optional[np.ndarray]:
        """``spec`` on the grid (NaN where it has no history yet), or ``None`` if not stored."""
        if spec.kind == CASH:
            return self._cash
        return self._aligned.get(spec.key)

    def loaded(self, spec: SeriesSpec) -> Optional[Loaded]:
        return self._loaded.get(spec.key)

    def first(self, spec: SeriesSpec) -> Optional[int]:
        """Grid position of the first value of ``spec`` (cached)."""
        if spec.key not in self._firsts:
            values = self.values(spec)
            self._firsts[spec.key] = None if values is None else first_valid(values)
        return self._firsts[spec.key]

    def loaded_key(self, key: str) -> Optional[Loaded]:
        return self._loaded.get(key)


def first_valid(values: np.ndarray) -> Optional[int]:
    valid = np.flatnonzero(~np.isnan(values))
    return int(valid[0]) if valid.size else None


def effective_firsts(firsts: List[Optional[int]], start: int) -> List[Optional[int]]:
    """First positions, counting one within ``GRACE_DAYS`` after ``start`` as ``start``."""
    return [start if f is not None and start < f <= start + GRACE_DAYS else f for f in firsts]


def chain_window(
    arrays: List[np.ndarray],
    firsts: List[Optional[int]],
    start: int,
    end: int,
    bridge_gaps: bool = True,
    carry_back: bool = True,
) -> np.ndarray:
    """Splice ``arrays`` over ``start``..``end``: each takes over from its (effective) first value.

    Later arrays win: from its first value an array replaces the running chain,
    rescaled to join it, so the chain's returns are that array's from then on.
    When the chain has a gap before an array starts (an earlier series stopped,
    e.g. gold between 1999 and 2000-08), ``bridge_gaps`` holds the last value flat
    across it so a long backtest can run; without it the gap and everything after
    stay NaN, for callers that must not report a return across missing data.
    A bridged gap also covers a window that starts or ends inside it: the last
    value stored before the window, or before the window's end, is held flat
    (leonarduk/NestFeather#685). So a bridged chain has no NaN after its first
    value, including a series that stops with nothing after it.
    ``carry_back=False`` also drops the ``GRACE_DAYS`` carry-back, so the chain
    starts only on a value that is actually stored (a base price never comes
    from a later close).
    """
    out = np.full(end - start + 1, np.nan)
    chained = effective_firsts(firsts, start) if carry_back else firsts
    for values, first, stored_first in zip(arrays, chained, firsts):
        if first is None or first > end:
            continue
        piece = values[start : end + 1].copy()
        pos = max(first - start, 0)
        if bridge_gaps and stored_first is not None and stored_first < start and np.isnan(piece[0]):
            # The window starts inside a gap after this array stopped: hold its last stored value
            # (``stored_first < start`` means there is one, so the index is never None).
            piece[0] = values[_last_valid_before(values, start)]
        if np.isnan(piece[pos]) and not carry_back:  # stopped before the window: nothing to chain
            continue
        if np.isnan(piece[pos]):  # started within the grace days: carry its first value back
            begins = first_valid(piece)
            if begins is None:
                continue  # nothing stored in this window after all
            piece[:begins] = piece[begins]
        last = _last_valid_before(out, pos)
        if np.isnan(out[pos]) and last is not None:  # a gap after an earlier series stopped
            if not bridge_gaps:
                continue
            out[last + 1 : pos + 1] = out[last]
        scale = out[pos] / piece[pos] if not np.isnan(out[pos]) else 1.0
        out[pos:] = piece[pos:] * scale
    if bridge_gaps:  # the window ends inside a gap: hold the last value to the end
        out = pd.Series(out).ffill().to_numpy()
    return out


def _last_valid_before(values: np.ndarray, pos: int) -> Optional[int]:
    valid = np.flatnonzero(~np.isnan(values[:pos]))
    return int(valid[-1]) if valid.size else None


def to_date(value: pd.Timestamp) -> dt.date:
    return pd.Timestamp(value).date()
