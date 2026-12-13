"""Re-export of the tax-allowance engine from ``nestfeather_advanced`` (merged in-tree, #12273)."""

from __future__ import annotations

from nestfeather_advanced.allowances import (  # noqa: F401
    current_tax_year,
    load_yearly_contributions,
    remaining_allowances,
)
