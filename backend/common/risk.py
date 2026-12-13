"""Re-export of the VaR/Sharpe risk engine from ``nestfeather_advanced`` (merged in-tree, #12273)."""

from __future__ import annotations

from nestfeather_advanced.risk import (  # noqa: F401
    compute_portfolio_var,
    compute_portfolio_var_breakdown,
    compute_portfolio_var_scenarios,
    compute_sharpe_ratio,
)
