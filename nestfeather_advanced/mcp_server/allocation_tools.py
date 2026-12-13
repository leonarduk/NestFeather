"""MCP tool for portfolio allocation: GBP totals and weights per bucket (#405).

``get_allocation`` buckets the priced holdings of ``get_portfolio`` by asset
class, sector, region and currency, per account and combined. It does not
classify anything itself: each holding already carries the ``asset_class``,
``sector``, ``region`` and ``currency`` that nestfeather's holding enrichment
assigned (``backend.common.holding_utils.enrich_holding``, which applies the
#9196 classification and the #8530 label normalisation), and cash is detected
with nestfeather's ``is_cash_instrument``.

It sums each holding's own ``market_value_gbp`` rather than calling
``aggregate_by_sector``/``aggregate_by_region``: those re-price every ticker
from the live price snapshot, so their totals drift from
``get_portfolio``'s ``total_value_estimate_gbp``, which this tool must match
to the penny.
"""

from __future__ import annotations

import datetime as dt
import functools
import math
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple, TypeVar

from backend.common.group_portfolio import build_group_portfolio
from backend.common.instrument_classification import ASSET_CLASS_LABELS, CASH
from backend.common.portfolio import build_owner_portfolio
from backend.common.portfolio_utils import _normalize_currency_code
from backend.common.sector_labels import CASH_SECTOR_LABEL, is_cash_instrument
from mcp.server.mcpserver.exceptions import ToolError

DIMENSIONS: Tuple[str, ...] = ("asset_class", "sector", "region", "currency")
UNKNOWN = "Unknown"
# nestfeather's region is the fund's domicile/listing, not its look-through
# exposure (leonarduk/NestFeather#9296); say so in every response.
REGION_BASIS = "domicile"
# A holding's currency is its listing (quote) currency, not underlying exposure.
CURRENCY_BASIS = "listing"

_F = TypeVar("_F", bound=Callable[..., Any])


def _tool_errors(func: _F) -> _F:
    """Re-raise bad input and missing data as ``ToolError`` so the message reaches the client.

    Under mcp 2.x only a ``ToolError``'s message is shown to the client; anything
    else is reduced to a generic "Error executing tool".
    """

    @functools.wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return func(*args, **kwargs)
        except (FileNotFoundError, ValueError, RuntimeError) as exc:
            raise ToolError(f"{func.__name__} failed: {exc}") from exc

    return wrapper  # type: ignore[return-value]


def _clean_by(by: Optional[Sequence[str]]) -> List[str]:
    if by is None:
        return list(DIMENSIONS)
    if not isinstance(by, list) or not all(isinstance(d, str) for d in by):
        raise ValueError("by must be an array of strings")
    cleaned = list(dict.fromkeys(d.strip().lower() for d in by if d.strip()))
    unknown = [d for d in cleaned if d not in DIMENSIONS]
    if unknown:
        raise ValueError(f"unknown by {unknown}; allowed: {', '.join(DIMENSIONS)}")
    if not cleaned:
        raise ValueError(f"by must name at least one of: {', '.join(DIMENSIONS)}")
    return cleaned


def _label(value: Any) -> Optional[str]:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _currency(value: Any) -> Optional[str]:
    code = _label(value)
    if code is None:
        return None
    normalised = _normalize_currency_code(code)
    return "GBP" if normalised == "GBX" else normalised  # pence are sterling


def _bucket(holding: Dict[str, Any], dimension: str) -> str:
    """The bucket ``holding`` falls in for ``dimension``; cash is its own bucket except by currency."""
    is_cash = is_cash_instrument(holding.get("ticker"), holding.get("instrument_type"))
    if dimension == "currency":
        return _currency(holding.get("currency")) or UNKNOWN
    if is_cash:
        return ASSET_CLASS_LABELS[CASH] if dimension == "asset_class" else CASH_SECTOR_LABEL
    value = _label(holding.get(dimension))
    if value is None:
        return UNKNOWN
    if dimension == "asset_class":
        return ASSET_CLASS_LABELS.get(value.lower(), value)
    return value


def _value_gbp(holding: Dict[str, Any]) -> float:
    # The same coercion build_owner_portfolio uses for value_estimate_gbp.
    return float(holding.get("market_value_gbp") or 0.0)


def _to_pence(values: Dict[str, float], total_pence: int) -> Dict[str, int]:
    """Round ``values`` to whole pence so they sum to exactly ``total_pence`` (largest remainder)."""
    floors = {key: math.floor(value * 100) for key, value in values.items()}
    shortfall = total_pence - sum(floors.values())
    by_remainder = sorted(values, key=lambda key: values[key] * 100 - floors[key], reverse=True)
    for key in by_remainder[: max(shortfall, 0)]:
        floors[key] += 1
    return floors


def _buckets(holdings: List[Dict[str, Any]], dimension: str, total_gbp: float) -> List[Dict[str, Any]]:
    raw: Dict[str, float] = {}
    counts: Dict[str, int] = {}
    for holding in holdings:
        key = _bucket(holding, dimension)
        raw[key] = raw.get(key, 0.0) + _value_gbp(holding)
        counts[key] = counts.get(key, 0) + 1
    pence = _to_pence(raw, round(total_gbp * 100))
    rows = [
        {
            dimension: key,
            "value_gbp": pence[key] / 100,
            "weight_pct": round(raw[key] / total_gbp * 100, 2) if total_gbp else None,
            "holdings": counts[key],
        }
        for key in raw
    ]
    return sorted(rows, key=lambda row: (-row["value_gbp"], row[dimension]))


def _allocation(holdings: List[Dict[str, Any]], dimensions: Iterable[str]) -> Dict[str, Any]:
    total = sum(_value_gbp(h) for h in holdings)
    return {
        "value_gbp": round(total, 2),
        "allocation": {dimension: _buckets(holdings, dimension, total) for dimension in dimensions},
    }


def _select_accounts(accounts: List[Dict[str, Any]], wanted: Optional[List[str]]) -> List[Dict[str, Any]]:
    if wanted is None:
        return accounts
    if not isinstance(wanted, list) or not all(isinstance(a, str) for a in wanted):
        raise ValueError("accounts must be an array of account types, e.g. ['ISA', 'SIPP']")
    names = {a.strip().lower() for a in wanted if a.strip()}
    if not names:
        raise ValueError("accounts must name at least one account type")
    available = {str(a.get("account_type") or "").strip().lower() for a in accounts}
    missing = sorted(names - available)
    if missing:
        raise ValueError(f"no account of type {missing}; available: {', '.join(sorted(available - {''}))}")
    return [a for a in accounts if str(a.get("account_type") or "").strip().lower() in names]


def _account_view(account: Dict[str, Any], dimensions: List[str]) -> Dict[str, Any]:
    view: Dict[str, Any] = {"account_type": account.get("account_type")}
    if account.get("owner") is not None:  # group portfolios tag each account with its owner
        view["owner"] = account["owner"]
    return {**view, **_allocation(account.get("holdings") or [], dimensions)}


@_tool_errors
def get_allocation(
    owner: Optional[str] = None,
    *,
    group: Optional[str] = None,
    by: Optional[List[str]] = None,
    accounts: Optional[List[str]] = None,
    as_of: Optional[str] = None,
) -> Dict[str, Any]:
    """Allocation of one owner's or one group's portfolio: GBP value and weight per bucket, per account and combined.

    Use it for "what is my split by asset class / sector / region / currency?"
    instead of bucketing get_portfolio holdings by hand. Pass exactly one of
    ``owner`` (from list_owners) or ``group`` (a slug from
    ``list_owners(include_groups=true)``). ``by`` lists the dimensions from
    ``asset_class``, ``sector``, ``region``, ``currency`` (default all four).
    ``accounts`` optionally limits it to account types such as
    ``["ISA", "SIPP"]`` (case-insensitive). ``as_of`` is an optional pricing
    date (YYYY-MM-DD; default latest), as in get_portfolio.

    Returns ``{owner|group, as_of, by, region_basis, currency_basis,
    total_value_gbp, combined, accounts}``. ``combined`` and each entry of
    ``accounts`` (``account_type``, plus ``owner`` for a group) hold
    ``value_gbp`` and ``allocation``: per dimension, a list of
    ``{<dimension>, value_gbp, weight_pct, holdings}`` sorted by value.
    Classification is nestfeather's; a holding without one is ``Unknown``. Cash
    is its own ``Cash`` bucket by asset class, sector and region, and counts
    under its own currency. Bucket values are rounded to the penny so they sum
    exactly to ``value_gbp``; without ``accounts``, ``total_value_gbp`` equals
    get_portfolio's ``total_value_estimate_gbp``.

    ``region_basis`` is ``domicile``: region is where a fund is domiciled or
    listed, not its look-through exposure (an Irish-domiciled world tracker
    counts as Ireland). ``currency_basis`` is ``listing``: the currency the
    holding is quoted in, not the currencies of its underlying assets.
    """

    owner = (owner or "").strip() or None
    group = (group or "").strip() or None
    if bool(owner) == bool(group):
        raise ValueError(
            f"needs exactly one of owner or group, got owner={owner!r}, group={group!r}. "
            "Owner slugs come from list_owners, group slugs from list_owners(include_groups=true)."
        )
    dimensions = _clean_by(by)
    pricing_date = dt.date.fromisoformat(as_of) if as_of else None
    if owner:
        portfolio = build_owner_portfolio(owner, pricing_date=pricing_date)
    else:
        portfolio = build_group_portfolio(group, pricing_date=pricing_date)
    selected = _select_accounts(portfolio.get("accounts") or [], accounts)
    combined = _allocation([h for a in selected for h in a.get("holdings") or []], dimensions)
    return {
        **({"owner": owner} if owner else {"group": group}),
        "as_of": portfolio.get("as_of"),
        "by": dimensions,
        "region_basis": REGION_BASIS,
        "currency_basis": CURRENCY_BASIS,
        "total_value_gbp": combined["value_gbp"],
        "combined": combined,
        "accounts": [_account_view(a, dimensions) for a in selected],
    }


def register_allocation_tools(server: Any) -> None:
    """Register the allocation tool on ``server``."""

    server.tool()(get_allocation)
