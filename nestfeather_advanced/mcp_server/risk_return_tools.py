"""MCP ``screen_risk_adjusted`` tool: rank instruments by return per unit of risk (leonarduk/NestFeather#724).

The engine is :mod:`nestfeather_advanced.screener.risk_return`. It reads stored prices and dividends
only, unless the caller sets ``fetch_missing``. Like every tool it is on by default and can be
switched off in the admin config, or with the rest of the ``market`` toolset (see
``tool_switches``).
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from mcp.server.mcpserver.exceptions import ToolError

from nestfeather_advanced.screener.risk_return import screen_risk_return


def screen_risk_adjusted(
    tickers: Optional[List[str]] = None,
    universe: Optional[str] = None,
    years: Optional[List[int]] = None,
    currency: str = "GBP",
    rank_by: str = "min",
    min_sharpe: Optional[float] = None,
    max_drawdown: Optional[float] = None,
    limit: int = 25,
    fetch_missing: bool = False,
    max_fetch: int = 25,
) -> Dict[str, Any]:
    """Rank instruments by Sharpe ratio (return per unit of volatility) over trailing 3/5/10-year windows.

    Use it for "which stocks/ETFs paid best for the risk taken". Pass exactly one of
    ``tickers`` (``SYMBOL.EXCHANGE``, e.g. ``["VUSA.L", "SPY.N"]``, at most 600) or
    ``universe``: ``sp500``, ``ftse100``, ``ftse250``, ``ftse350`` or ``etfs_core`` (~170
    widely held US and London-listed ETFs). Held or not: any ticker with stored prices works.

    ``years`` are the windows (default ``[3, 5, 10]``). ``rank_by`` is ``"min"`` (default: the
    lowest Sharpe across all windows, so only consistently good instruments rank high, and an
    instrument without enough history for every window is left out) or one window such as
    ``"10"``. ``currency`` is ``"GBP"`` (default; non-GBP listings converted with stored FX) or
    ``"local"``. ``min_sharpe`` drops results whose ranking value is lower; ``max_drawdown``
    (a fraction, e.g. -0.3) drops results that fell further than that. ``limit`` (default 25,
    max 200) caps the results.

    Method: total return with dividends reinvested where stored; volatility from weekly returns
    (daily FX timing would inflate it for converted series); Sharpe = (annualised return - mean
    Bank Rate over the window) / volatility; max drawdown on the daily index.

    Read-only by default: tickers with no stored prices are listed in ``missing``.
    ``fetch_missing=true`` fetches up to ``max_fetch`` (default 25, max 50) of them from the
    price provider and stores them, so repeated calls fill a universe in batches; a fetch that
    fails is explained in ``notes``. A bare symbol in ``tickers`` is taken as a US listing.

    Returns ``{as_of, currency, rank_by, metrics_window, risk_free, method, screened, matched,
    not_covered, results, missing, pending, fetched, notes}``; ``pending`` counts ``missing``.
    Each result has ``ticker``, ``name``,
    ``rank_value``, ``sharpe`` per window (e.g. ``{"3y": 1.2, "5y": 0.9, "10y": 0.8}``) and
    ``return``, ``volatility`` and ``max_drawdown`` for ``metrics_window`` (the ranked window,
    or the longest for ``"min"``), all fractions, plus ``currency``, ``return_basis``
    (``total``, ``partial`` or ``price``) and ``notes`` (FX conversion, cleaning applied, and
    any daily move over 40% left after cleaning, to check by hand). These are past figures, not forecasts
    or recommendations; present them as such and quote ``return_basis`` and the window. Index
    universes are today's members, so past failures are missing (survivorship bias).
    """

    try:
        return screen_risk_return(
            tickers=tickers,
            universe=universe,
            years=years,
            currency=currency,
            rank_by=rank_by,
            min_sharpe_value=min_sharpe,
            max_drawdown=max_drawdown,
            limit=limit,
            fetch_missing=fetch_missing,
            max_fetch=max_fetch,
        )
    except ValueError as exc:
        raise ToolError(f"screen_risk_adjusted failed: {exc}") from exc


def register_risk_return_tools(server: Any) -> None:
    """Register ``screen_risk_adjusted`` on ``server``."""

    server.tool()(screen_risk_adjusted)
