"""Sleeve returns for the strategy stress test from the backtest blocks (leonarduk/NestFeather#9879).

The free app's ``backend.common.strategy_stress`` replays each asset class of a
strategy on stand-in funds and, when this module is installed, asks
:func:`sleeve_forward_returns` for the horizons those funds cannot cover. The
answer comes from the ``backtest_portfolio`` block table
(:data:`~nestfeather_advanced.mcp_server.backtest_tools.BLOCKS`): the block's first route
with history at the pre-event close, chained oldest first, so synthetic gilts, Bank
Rate cash and the long-history proxies reach back to 1970.

Two rules keep a proxy from inventing a figure: a chain with a gap (gold has no
daily series from 1999 to 2000-08) gives no return across it, and a series with
``min_horizon_days`` (gilt yields interpolated from monthly data) gives none for a
shorter horizon.

Stored data only; nothing is fetched.
"""

from __future__ import annotations

import datetime as dt
import logging
from typing import Dict, List, Mapping, Optional, Tuple

import numpy as np
import pandas as pd

from nestfeather_advanced.mcp_server.backtest_series import SeriesStore, chain_window
from nestfeather_advanced.mcp_server.backtest_tools import (
    BLOCKS,
    Component,
    Span,
    Universe,
    _disclose,
    _window_spans,
)

logger = logging.getLogger(__name__)

#: Allocation-policy keys that name a backtest block differently (the rest match).
SLEEVE_BLOCKS: Dict[str, str] = {
    "broad_equity": "equity",
    "bond": "intermediate_gilts",
    "commodity": "commodities",
}
#: A close this many calendar days after a horizon's date still counts for it.
MAX_GAP_DAYS = 7

SleeveResult = Tuple[Dict[str, Optional[float]], str, str]


def _block(sleeve: str) -> Optional[str]:
    block = SLEEVE_BLOCKS.get(sleeve, sleeve)
    return block if block in BLOCKS else None


def _universe(block: str) -> Universe:
    """The block's series loaded on one business-day grid, as ``backtest_portfolio`` loads them."""
    component = Component(block, block, 1.0)
    store = SeriesStore(None)
    for route in component.routes():
        for spec in route:
            store.load(spec)
    store.fix_grid(store.last_date())
    return Universe(store, [component])


def _label_and_basis(universe: Universe, spans: List[List[Span]]) -> Tuple[str, str]:
    """The series used, oldest first, and ``"price"`` when any span is not total return."""
    row = _disclose(universe, spans)[0]
    label = " -> ".join(segment["series"] for segment in row["series"])
    basis = "total" if row["basis"] == "total_return" else "price"
    return label, basis


def _route_with_base(universe: Universe, start: int) -> Optional[int]:
    """The first route with a value stored on grid position ``start`` itself.

    No grace days: a series that starts after ``start`` or stopped before it
    does not count, the same test ``chain_window(carry_back=False)`` applies.
    """
    for ri in range(len(universe.components[0].routes())):
        pairs = zip(universe._arrays(0, ri), universe._firsts(0, ri))
        if any(first is not None and first <= start and not np.isnan(values[start]) for values, first in pairs):
            return ri
    return None


def _too_short(spans: List[Span], start: int, pos: int, days: int) -> bool:
    """True when a series used between ``start`` and ``pos`` cannot answer a ``days`` horizon."""
    return any(spec.min_horizon_days > days for spec, begin, stop in spans if begin <= pos and stop >= start)


def _returns(
    column: np.ndarray,
    grid: pd.DatetimeIndex,
    start: int,
    event: pd.Timestamp,
    horizons: Mapping[str, int],
    spans: List[Span],
) -> Dict[str, Optional[float]]:
    out: Dict[str, Optional[float]] = {}
    for label, days in horizons.items():
        target = event + pd.Timedelta(days=days)
        pos = int(grid.searchsorted(target, side="left"))
        within = pos - start < len(column) and grid[pos] <= target + pd.Timedelta(days=MAX_GAP_DAYS)
        within = within and not _too_short(spans, start, pos, days)
        value = column[pos - start] if within else np.nan
        out[label] = None if np.isnan(value) else float(value / column[0] - 1.0)
    return out


def sleeve_forward_returns(sleeve: str, event_date: dt.date, horizons: Mapping[str, int]) -> Optional[SleeveResult]:
    """``({horizon: return}, basis, series)`` for ``sleeve`` through ``event_date``, or ``None``.

    Each return runs from the pre-event close -- the last grid day strictly
    before ``event_date``, so the event day's own move is included -- to the
    first grid day on or after ``event_date + days``. This is the base rule of
    the free app's ``backend.utils.scenario_tester._forward_returns``
    (leonarduk/NestFeather#9950), which owns this hook's contract.

    ``basis`` is ``"total"`` or ``"price"`` (some span has no stored dividends);
    ``series`` names the chained series, oldest first. ``None`` when the sleeve
    has no block, the block has no pre-event close, or its data cannot be
    loaded (e.g. no FX history for a USD series).
    """
    block = _block(sleeve)
    if block is None or not horizons:
        return None
    try:
        universe = _universe(block)
    except ValueError as exc:
        logger.warning("No backtest series for %s: %s", block, exc)
        return None
    grid = universe.store.grid
    assert grid is not None
    event = pd.Timestamp(event_date)
    # The base is the pre-event close: the last grid day before the event. An
    # event on or before the grid's first day (1970) has none, so no answer.
    start = int(grid.searchsorted(event, side="left")) - 1
    if start < 0 or grid[start] < event - pd.Timedelta(days=MAX_GAP_DAYS):
        return None
    route = _route_with_base(universe, start)
    if route is None:
        return None
    end_day = event + pd.Timedelta(days=max(horizons.values()) + MAX_GAP_DAYS)
    end = min(int(grid.searchsorted(end_day, side="right")) - 1, len(grid) - 1)
    arrays, firsts = universe._arrays(0, route), universe._firsts(0, route)
    column = chain_window(arrays, firsts, start, end, bridge_gaps=False, carry_back=False)
    if column.size == 0 or np.isnan(column[0]):
        return None
    spans = _window_spans(universe, start, end)
    label, basis = _label_and_basis(universe, spans)
    return _returns(column, grid, start, event, horizons, spans[0]), basis, label
