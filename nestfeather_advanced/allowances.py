"""Allowance tracking utilities.

Usage per tax year is derived from the owner's transaction ledger by
:func:`ledger_contributions` (#737):

- pension: gross contributions (personal contributions plus relief-at-source
  top-ups plus employer money) into pension accounts, as classified by
  ``nestfeather_advanced.mcp_server.transaction_summary.pension_contributions_by_tax_year``,
  the same figures ``carry_forward_view`` and the nestfeather allowance guardian
  use. Transfers in never count.
- ISA: GBP DEPOSITs into ISA accounts, summed signed (a negative DEPOSIT is a
  reversal) and clamped at zero, excluding transfers between ISAs: a row's
  ``kind`` decides when it is ``isa_subscription`` or ``isa_transfer_in``,
  otherwise any comment mentioning a transfer is one. This is the rule
  nestfeather's ``allowance_guardian.projection.isa_subscribed_minor`` applies.

An optional manual override can be kept under ``data/allowances/<owner>.json``;
any account it gives for a year replaces the ledger figure::

    {
        "2024-2025": {"ISA": 5000, "pension": 10000},
        "2025-2026": {"ISA": 0, "pension": 0}
    }

Allowance limits come from :data:`ANNUAL_ALLOWANCE_GBP`, one dated table per
account type keyed by UK tax year. It is the single source for these figures:
``nestfeather_advanced.mcp_server.pension_tools`` reads the pension column from here.

Not modelled: the tapered pension annual allowance (adjusted income over
£260,000), the money purchase annual allowance (£10,000 once flexible benefits
have been taken) and pension carry-forward of unused allowance from the three
previous years (``get_pension_forecast`` models carry-forward separately). The
pension figure is the standard annual allowance only.

A missing or malformed override file is ignored, but a ledger that cannot be
read raises rather than reporting zero used (#737).
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import warnings
from pathlib import Path
from typing import Any, Dict, Iterable, Optional

from backend.common import cash_kind
from backend.common.path_utils import safe_join
from backend.config import config

logger = logging.getLogger(__name__)


def _year_range(first: int, last: int, amount: float) -> Dict[str, float]:
    return {f"{year}-{year + 1}": amount for year in range(first, last + 1)}


# Standard UK annual limits (GBP) per tax year ("YYYY-YYYY", 6 April to 5 April).
#
# pension: the standard (untapered) annual allowance. HMRC Pensions Tax Manual
#   PTM051100 / Finance Act 2023: 50,000 for 2011-12 to 2013-14; 40,000 from
#   2014-15 (the 2015-16 transitional pension input periods are not modelled);
#   60,000 from 6 April 2023.
# ISA: the overall ISA subscription limit. 2014-15 is the NISA limit of 15,000
#   that applied from 1 July 2014 (11,880 applied before then and counted towards
#   it); 15,240 for 2015-16 and 2016-17; 20,000 from 2017-18.
#
# Years after the last entry reuse the last figure and are reported as assumed;
# years before the first entry are unknown and raise ``ValueError``.
ANNUAL_ALLOWANCE_GBP: Dict[str, Dict[str, float]] = {
    "ISA": {
        "2011-2012": 10_680.0,
        "2012-2013": 11_280.0,
        "2013-2014": 11_520.0,
        "2014-2015": 15_000.0,
        **_year_range(2015, 2016, 15_240.0),
        **_year_range(2017, 2026, 20_000.0),
    },
    "pension": {
        **_year_range(2011, 2013, 50_000.0),
        **_year_range(2014, 2022, 40_000.0),
        **_year_range(2023, 2026, 60_000.0),
    },
}

PENSION_ANNUAL_ALLOWANCE_GBP: Dict[str, float] = ANNUAL_ALLOWANCE_GBP["pension"]


def _tax_year_start(tax_year: str) -> int:
    """Start year of a ``"YYYY-YYYY"`` tax year label; ``ValueError`` if malformed."""
    start, sep, end = tax_year.partition("-")
    if not (sep and start.isdigit() and end.isdigit() and int(end) == int(start) + 1):
        raise ValueError(f"tax year must look like '2025-2026', got {tax_year!r}")
    return int(start)


def annual_allowance_info(account: str, tax_year: str) -> Dict[str, Any]:
    """Standard annual limit for ``account`` (``"ISA"`` or ``"pension"``) in ``tax_year``.

    Returns ``{"limit_gbp": float, "assumed": bool}``. ``assumed`` is true when
    ``tax_year`` is later than the table's last year and the last known figure is
    reused. Raises ``KeyError`` for an unknown account and ``ValueError`` for a
    malformed tax year or one earlier than the table covers.
    """
    table = ANNUAL_ALLOWANCE_GBP[account]
    start = _tax_year_start(tax_year)
    if tax_year in table:
        return {"limit_gbp": table[tax_year], "assumed": False}
    first, last = min(table), max(table)
    if start > _tax_year_start(last):
        return {"limit_gbp": table[last], "assumed": True}
    raise ValueError(f"no {account} allowance figure for tax year {tax_year}; earliest known is {first}")


def annual_allowance(account: str, tax_year: str) -> float:
    """Standard annual limit (GBP) for ``account`` in ``tax_year``; see :func:`annual_allowance_info`."""
    return float(annual_allowance_info(account, tax_year)["limit_gbp"])


def allowance_limits(tax_year: str) -> Dict[str, float]:
    """Standard annual limit for every supported account type in ``tax_year``."""
    return {account: annual_allowance(account, tax_year) for account in ANNUAL_ALLOWANCE_GBP}


def _data_root(root: Optional[Path | str] = None) -> Path:
    base = (
        Path(root)
        if root is not None
        else Path(config.data_root) if config.data_root else Path(__file__).resolve().parents[2] / "data"
    )
    return base / "allowances"


def current_tax_year(today: Optional[dt.date] = None) -> str:
    """Return the UK tax year string for ``today``.

    The UK tax year runs from 6 April to 5 April the following year. The result
    is formatted as ``"YYYY-YYYY"`` representing the start and end years.
    """

    today = today or dt.date.today()
    start_year = today.year if (today.month, today.day) >= (4, 6) else today.year - 1
    return f"{start_year}-{start_year + 1}"


def __getattr__(name: str) -> Any:
    """``ALLOWANCE_LIMITS``: deprecated, kept so ``from ... import ALLOWANCE_LIMITS`` still works (#563, #566).

    It used to be a snapshot taken at import, which went stale in a long-running
    process; it is now worked out for the current tax year on each access. Use
    ``allowance_limits(tax_year)`` instead.
    """

    if name == "ALLOWANCE_LIMITS":
        warnings.warn(
            "ALLOWANCE_LIMITS is deprecated; use allowance_limits(tax_year)",
            DeprecationWarning,
            stacklevel=2,
        )
        return allowance_limits(current_tax_year())
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def load_yearly_contributions(
    owner: str,
    tax_year: str,
    root: Optional[Path | str] = None,
) -> Dict[str, float]:
    """Load contribution totals for ``owner`` and ``tax_year``.

    Missing files or malformed data result in an empty mapping.
    """

    try:
        path = safe_join(_data_root(root), f"{owner}.json")
    except ValueError:
        logger.warning("Path traversal blocked in load_yearly_contributions")
        return {}
    try:
        raw = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return {}
    year_data = raw.get(tax_year, {})
    results: Dict[str, float] = {}
    for key, value in year_data.items():
        try:
            results[key] = float(value)
        except (TypeError, ValueError):
            continue
    return results


def is_isa_account(account: Optional[str]) -> bool:
    """Whether ``account`` is an ISA, by name (matches the allowance guardian's rule)."""
    return "isa" in (account or "").lower()


def _owner_transactions(owner: str) -> list:
    from backend.routes.transactions import load_all_transactions

    return [tx for tx in load_all_transactions() if (tx.owner or "").lower() == owner.lower()]


# ``Transaction.kind`` values, imported from nestfeather's ``backend.common.cash_kind``
# (#10797), which also sets them on import and which the allowance guardian
# (``projection._is_isa_transfer``) reads, so the three cannot drift (#779, #780).
ISA_SUBSCRIPTION_KIND = cash_kind.ISA_SUBSCRIPTION
ISA_TRANSFER_IN_KIND = cash_kind.ISA_TRANSFER_IN


def _is_isa_transfer(tx: Any) -> bool:
    """Whether an ISA DEPOSIT is a transfer from another ISA: ``kind`` when set, else the comment (#746)."""
    kind = getattr(tx, "kind", None)
    if kind == ISA_TRANSFER_IN_KIND:
        return True
    if kind == ISA_SUBSCRIPTION_KIND:
        return False
    return "transfer" in (tx.comments or "").lower()


def _isa_subscription_rows(transactions: Iterable[Any], tax_year: str) -> list:
    # Same rule as nestfeather's allowance_guardian.projection.isa_subscribed_minor;
    # tests pin the two together. ``kind`` decides subscription vs ISA transfer
    # when set (#746).
    from nestfeather_advanced.mcp_server.transaction_summary import tax_year_of

    counted = []
    for tx in transactions:
        if (tx.type or "").strip().upper() != "DEPOSIT" or tx.amount_minor is None or not tx.date:
            continue
        if not is_isa_account(tx.account) or _is_isa_transfer(tx):
            continue
        if (tx.currency or "GBP").strip().upper() != "GBP":
            continue
        if tax_year_of(dt.date.fromisoformat(str(tx.date)[:10])) == tax_year:
            counted.append(tx)
    return counted


def _isa_subscriptions_gbp(transactions: Iterable[Any], tax_year: str) -> float:
    # A negative DEPOSIT is a reversed subscription: the year's deposits are
    # summed signed and clamped at zero (#745, nestfeather #10794).
    pence = sum(int(round(tx.amount_minor)) for tx in _isa_subscription_rows(transactions, tax_year))
    return round(max(pence, 0) / 100, 2)


def _counted_row(tx: Any, kind: str) -> Dict[str, Any]:
    return {
        "date": str(tx.date)[:10],
        "account": tx.account,
        "type": (tx.type or "").strip().upper(),
        "kind": kind,
        "amount_gbp": round(tx.amount_minor / 100, 2),
        "comments": tx.comments,
    }


def counted_ledger_rows(transactions: Iterable[Any], tax_year: str) -> Dict[str, list]:
    """The rows :func:`ledger_contributions` adds up for each account, oldest first.

    Each row is ``{date, account, type, kind, amount_gbp, comments}``. Both use the
    same filters, so the rows' amounts add up to the usage figure (the ISA figure
    additionally clamps a negative total at zero).
    """
    from nestfeather_advanced.mcp_server.transaction_summary import gross_contribution_rows

    rows = list(transactions)
    isa = [_counted_row(tx, ISA_SUBSCRIPTION_KIND) for tx in _isa_subscription_rows(rows, tax_year)]
    pension = [_counted_row(tx, kind) for tx, kind in gross_contribution_rows(rows, tax_year)]
    return {
        "ISA": sorted(isa, key=lambda row: row["date"]),
        "pension": sorted(pension, key=lambda row: row["date"]),
    }


def ledger_contributions(
    owner: str,
    tax_year: str,
    transactions: Optional[Iterable[Any]] = None,
) -> Dict[str, float]:
    """ISA and pension usage for ``owner`` in ``tax_year`` from the transaction ledger.

    ``transactions`` are ``Transaction``-like rows for this owner; when omitted
    they are loaded with ``backend.routes.transactions.load_all_transactions``
    (read-only). See the module docstring for what counts.
    """
    from nestfeather_advanced.mcp_server.transaction_summary import pension_contributions_by_tax_year

    rows = list(transactions) if transactions is not None else _owner_transactions(owner)
    pension = pension_contributions_by_tax_year(rows).get(tax_year, {})
    return {
        "ISA": _isa_subscriptions_gbp(rows, tax_year),
        "pension": float(pension.get("gross_contributions_gbp", 0.0)),
    }


def remaining_allowances(
    owner: str,
    tax_year: str,
    limits: Optional[Dict[str, float]] = None,
    root: Optional[Path | str] = None,
    transactions: Optional[Iterable[Any]] = None,
) -> Dict[str, Dict[str, Any]]:
    """Return allowance usage and remaining amounts for ``owner`` in ``tax_year``.

    Usage comes from the ledger (:func:`ledger_contributions`), with any account
    given in the optional ``allowances/<owner>.json`` override replacing it. A
    ledger that cannot be read or parsed raises rather than reporting 0 used.
    Limits are the standard figures for ``tax_year`` from
    :data:`ANNUAL_ALLOWANCE_GBP` (see the module docstring for what is not
    modelled); ``limits`` may override them.

    Each account is ``{used, limit, remaining}``. When ``tax_year`` is past the
    table and the last known standard figure is reused, the account also has
    ``limit_assumed: True`` (the same flag ``annual_allowance_info`` gives), so
    a reader can tell the limit is not yet confirmed. The key is absent
    otherwise, including for caller-supplied ``limits``.

    An account whose usage comes from the ledger also has ``counted_rows``: the
    rows that were added up (:func:`counted_ledger_rows`), so a caller can show
    the working. One whose usage comes from the override file has
    ``manual_override: True`` instead.
    """

    assumed = set() if limits else {acct for acct in ANNUAL_ALLOWANCE_GBP if _limit_assumed(acct, tax_year)}
    limits = limits or allowance_limits(tax_year)
    # No fallback on a ledger error: reporting 0 used would show full headroom (#737).
    rows = list(transactions) if transactions is not None else _owner_transactions(owner)
    contribs = ledger_contributions(owner, tax_year, rows)
    counted = counted_ledger_rows(rows, tax_year)
    overrides = load_yearly_contributions(owner, tax_year, root)
    for acct, value in overrides.items():
        logger.info(
            "allowances/%s.json overrides %s %s usage: %.2f (ledger %.2f)",
            owner,
            tax_year,
            acct,
            value,
            contribs.get(acct, 0.0),
        )
    contribs.update(overrides)
    results: Dict[str, Dict[str, Any]] = {}
    for acct, limit in limits.items():
        used = float(contribs.get(acct, 0.0))
        remaining = max(0.0, float(limit) - used)
        results[acct] = {
            "used": round(used, 2),
            "limit": float(limit),
            "remaining": round(remaining, 2),
        }
        if acct in assumed:
            results[acct]["limit_assumed"] = True
        if acct in overrides:
            results[acct]["manual_override"] = True
        elif acct in counted:
            results[acct]["counted_rows"] = counted[acct]
    return results


def _limit_assumed(account: str, tax_year: str) -> bool:
    return bool(annual_allowance_info(account, tax_year)["assumed"])


__all__ = [
    "ANNUAL_ALLOWANCE_GBP",
    "PENSION_ANNUAL_ALLOWANCE_GBP",
    "allowance_limits",
    "annual_allowance",
    "annual_allowance_info",
    "counted_ledger_rows",
    "current_tax_year",
    "is_isa_account",
    "ledger_contributions",
    "load_yearly_contributions",
    "remaining_allowances",
]
