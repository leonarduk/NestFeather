"""Path arithmetic for ``backtest_portfolio`` (#411): phasing, contributions, rebalancing, metrics.

The engine works on one matrix of GBP total-return indexes (one column per block or
holding) over business days, a cash index for money waiting to be phased in, and
target weights. Holdings are tracked as units of each index, so between events the
value is a single matrix-vector product. Events are applied at that day's close:
an annual rebalance, then a phasing tranche, then a monthly contribution.

Drawdowns and horizon returns use a unitised value (NAV per unit): a contribution
buys units at the day's NAV, so new money never looks like a gain or hides a fall.
"""

from __future__ import annotations

import dataclasses
from typing import Any, Dict, List, Optional, Sequence

import numpy as np
import pandas as pd

DAYS_PER_MONTH = 30.4375
MAX_PATH_POINTS = 120
HORIZON_YEARS = (1, 3, 5)


@dataclasses.dataclass(frozen=True)
class Plan:
    amount: float
    over_months: int = 0
    contribution: float = 0.0
    rebalance: bool = False


@dataclasses.dataclass
class Run:
    dates: pd.DatetimeIndex
    values: np.ndarray
    nav: np.ndarray
    invested: float


def month_positions(dates: pd.DatetimeIndex, months: Sequence[int]) -> List[int]:
    """Position of the first date on or after ``dates[0] + k months`` for each k, within ``dates``."""
    targets = pd.DatetimeIndex([dates[0] + pd.DateOffset(months=int(k)) for k in months])
    positions = dates.searchsorted(targets, side="left")
    return sorted({int(p) for p in positions if p < len(dates)})


def _months_spanned(dates: pd.DatetimeIndex) -> int:
    return int((dates[-1] - dates[0]).days / DAYS_PER_MONTH) + 1


def _schedule(dates: pd.DatetimeIndex, plan: Plan) -> Dict[str, List[int]]:
    span = _months_spanned(dates)
    phased = plan.over_months > 1
    return {
        "tranche": month_positions(dates, range(plan.over_months)) if phased else [],
        "contribution": month_positions(dates, range(1, span + 1)) if plan.contribution > 0 else [],
        "rebalance": month_positions(dates, range(12, span + 1, 12)) if plan.rebalance else [],
    }


class _Book:
    """Units held of each index plus cash waiting to be phased in."""

    def __init__(self, matrix: np.ndarray, cash: np.ndarray, weights: np.ndarray, plan: Plan, tranches: int) -> None:
        self.m, self.cash, self.w, self.plan = matrix, cash, weights, plan
        self.q = np.zeros(matrix.shape[1])
        self.cash_units = 0.0
        self.units = plan.amount
        self.invested = plan.amount
        self.tranches_left = tranches
        if tranches:
            self.cash_units = plan.amount / cash[0]
        else:
            self.q = weights * plan.amount / matrix[0]

    def value(self, pos: int) -> float:
        return float(self.m[pos] @ self.q + self.cash_units * self.cash[pos])

    def rebalance(self, pos: int) -> None:
        invested = float(self.m[pos] @ self.q)
        self.q = self.w * invested / self.m[pos]

    def tranche(self, pos: int) -> None:
        move = self.cash_units * self.cash[pos] / self.tranches_left
        # The last tranche moves everything left, so rounding never strands cash.
        self.cash_units = 0.0 if self.tranches_left == 1 else self.cash_units - move / self.cash[pos]
        self.q = self.q + self.w * move / self.m[pos]
        self.tranches_left -= 1

    def contribute(self, pos: int) -> None:
        amount = self.plan.contribution
        nav = self.value(pos) / self.units
        self.units += amount / nav
        self.invested += amount
        self.q = self.q + self.w * amount / self.m[pos]


def simulate(dates: pd.DatetimeIndex, matrix: np.ndarray, cash: np.ndarray, weights: np.ndarray, plan: Plan) -> Run:
    """Value and NAV paths over ``dates`` (matrix rows) for ``plan`` into ``weights``."""
    schedule = _schedule(dates, plan)
    book = _Book(matrix, cash, weights, plan, len(schedule["tranche"]))
    events = sorted({0, *schedule["tranche"], *schedule["contribution"], *schedule["rebalance"]})
    sets = {name: set(positions) for name, positions in schedule.items()}
    values = np.empty(len(dates))
    nav = np.empty(len(dates))
    for i, pos in enumerate(events):
        _apply_events(book, pos, sets)
        seg = slice(pos, events[i + 1] if i + 1 < len(events) else len(dates))
        values[seg] = matrix[seg] @ book.q + book.cash_units * cash[seg]
        nav[seg] = values[seg] / book.units
    return Run(dates, values, nav, book.invested)


def _apply_events(book: _Book, pos: int, sets: Dict[str, set]) -> None:
    if pos in sets["rebalance"]:
        book.rebalance(pos)
    if pos in sets["tranche"]:
        book.tranche(pos)
    if pos in sets["contribution"]:
        book.contribute(pos)


# -- metrics --


def _iso(dates: pd.DatetimeIndex, pos: Optional[int]) -> Optional[str]:
    return None if pos is None else dates[pos].date().isoformat()


def _months_between(dates: pd.DatetimeIndex, a: int, b: int) -> float:
    return round((dates[b] - dates[a]).days / DAYS_PER_MONTH, 1)


def worst_fall(run: Run) -> Dict[str, Any]:
    """Deepest peak-to-trough fall of NAV, with dates and months from the peak to recovery."""
    nav = run.nav
    peaks = np.maximum.accumulate(nav)
    drawdown = nav / peaks - 1.0
    trough = int(np.argmin(drawdown))
    if drawdown[trough] >= 0:
        return {"pct": 0.0, "peak_date": None, "trough_date": None, "recovery_date": None, "months_to_recover": None}
    peak = int(np.flatnonzero(nav[: trough + 1] >= peaks[trough])[0])
    after = np.flatnonzero(nav[trough:] >= peaks[trough])
    recovery = trough + int(after[0]) if after.size else None
    return {
        "pct": round(float(drawdown[trough]) * 100, 2),
        "peak_date": _iso(run.dates, peak),
        "trough_date": _iso(run.dates, trough),
        "recovery_date": _iso(run.dates, recovery),
        "months_to_recover": None if recovery is None else _months_between(run.dates, peak, recovery),
        "months_peak_to_trough": _months_between(run.dates, peak, trough),
    }


def _point(run: Run, pos: int) -> Dict[str, Any]:
    return {
        "date": _iso(run.dates, pos),
        "value_gbp": round(float(run.values[pos]), 2),
        "return_pct": round((float(run.nav[pos]) - 1.0) * 100, 2),
    }


def horizons(run: Run) -> Dict[str, Optional[Dict[str, Any]]]:
    """Value at 1, 3 and 5 years (null when the run is shorter) and at the end."""
    out: Dict[str, Optional[Dict[str, Any]]] = {}
    for years in HORIZON_YEARS:
        target = run.dates[0] + pd.DateOffset(years=years)
        if target > run.dates[-1]:
            out[f"{years}y"] = None
            continue
        out[f"{years}y"] = _point(run, int(run.dates.searchsorted(target, side="right")) - 1)
    out["end"] = _point(run, len(run.dates) - 1)
    return out


def downsample(run: Run, max_points: int = MAX_PATH_POINTS) -> List[Dict[str, Any]]:
    """At most ``max_points`` evenly spaced ``{date, value_gbp}``, always with the first and last day."""
    count = len(run.dates)
    positions = np.unique(np.linspace(0, count - 1, num=min(count, max_points)).round().astype(int))
    return [{"date": _iso(run.dates, int(p)), "value_gbp": round(float(run.values[p]), 2)} for p in positions]


def summary(run: Run) -> Dict[str, Any]:
    return {
        "invested_gbp": round(run.invested, 2),
        "final_value_gbp": round(float(run.values[-1]), 2),
        "worst_fall": worst_fall(run),
        "horizons": horizons(run),
    }


def value_at_months(run: Run, months: int) -> Optional[float]:
    """Value on the last day on or before ``months`` after the start, or None past the end."""
    target = run.dates[0] + pd.DateOffset(months=months)
    if target > run.dates[-1] + pd.Timedelta(days=4):
        return None
    return float(run.values[int(run.dates.searchsorted(target, side="right")) - 1])
