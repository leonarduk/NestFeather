"""MCP ``summarise_transactions`` tool: GBP totals over an owner's full transaction history.

``get_transactions`` returns raw rows with ``amount_minor`` in pence, capped per
call, which leaves totals to client-side paging and arithmetic and invites a 100x
unit misread (leonarduk/NestFeather#406). This tool aggregates server-side over
every matching row and reports money only in GBP (``_gbp`` fields).

Pension money is split per UK tax year (6 April to 5 April) into personal
contributions, tax relief, employer (including salary sacrifice) contributions and
transfers-in by
:func:`pension_contributions_by_tax_year`, which is importable on its own so
allowance and carry-forward calculations can reuse it. Transfers are never
counted as contributions.

Read-only: rows come from ``backend.routes.transactions.load_all_transactions``,
never ``account_scaffold.load_transactions``, which scaffolds missing owner files
(#163).
"""

from __future__ import annotations

import datetime as dt
import functools
import re
from collections import defaultdict
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Tuple, TypeVar

from backend.common import cash_kind
from backend.common.pension import is_defined_contribution_account
from backend.routes.transactions import load_all_transactions
from mcp.server.mcpserver.exceptions import ToolError

from nestfeather_advanced.allowances import current_tax_year

GROUP_DIMENSIONS = ("type", "account", "tax_year")
DEFAULT_GROUP_BY = list(GROUP_DIMENSIONS)
UNDATED = "undated"

# Pension movement kinds, as returned by classify_pension_movement. All but
# OTHER_DEPOSIT are nestfeather's ``Transaction.kind`` values, imported from
# ``backend.common.cash_kind`` so the ledger's structured kind and this
# classifier cannot drift (#779).
PERSONAL_CONTRIBUTION = cash_kind.PERSONAL_CONTRIBUTION
TAX_RELIEF = cash_kind.TAX_RELIEF
EMPLOYER_CONTRIBUTION = cash_kind.EMPLOYER_CONTRIBUTION
TRANSFER_IN = cash_kind.TRANSFER_IN
OTHER_DEPOSIT = "other_deposit"
# ``Transaction.kind`` values that name a pension movement.
_PENSION_KINDS = frozenset({PERSONAL_CONTRIBUTION, TAX_RELIEF, EMPLOYER_CONTRIBUTION, TRANSFER_IN})

# Comment tags (whole words) marking a DEPOSIT as an employer contribution. Salary
# sacrifice is paid by the employer, so it counts as an employer contribution for the
# annual allowance. A tagged comment that also names a transfer, refund, reversal,
# repayment or correction is not a contribution and stays ``other_deposit``.
EMPLOYER_COMMENT_TAGS = ("employer", "salary sacrifice", "salary exchange")
_EMPLOYER_TAG_RE = re.compile(r"\b(?:" + "|".join(EMPLOYER_COMMENT_TAGS) + r")\b")
_NOT_A_CONTRIBUTION_RE = re.compile(
    r"\b(?:transfer(?:s|red)?|refund(?:s|ed)?|reversal|reversed|repayment|correction)\b"
)

_F = TypeVar("_F", bound=Callable[..., Any])


def _tool_errors(func: _F) -> _F:
    """Re-raise bad input (e.g. a malformed date) as ``ToolError`` so its message reaches the client."""

    @functools.wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return func(*args, **kwargs)
        except (ValueError, FileNotFoundError, RuntimeError) as exc:
            raise ToolError(f"{func.__name__} failed: {exc}") from exc

    return wrapper  # type: ignore[return-value]


def _gbp(pence: float) -> float:
    return round(pence / 100, 2)


def _row_type(tx: Any) -> str:
    return (tx.type or "").strip().upper() or "UNKNOWN"


def _row_date(tx: Any) -> Optional[dt.date]:
    """A row's date; None when undated, ValueError when present but malformed."""
    return dt.date.fromisoformat(str(tx.date)[:10]) if tx.date else None


def _is_gbp(tx: Any) -> bool:
    # A missing currency is GBP: the loaders only store it for cash rows, all GBP today.
    return (tx.currency or "GBP").strip().upper() == "GBP"


def tax_year_of(date: Optional[dt.date]) -> str:
    """UK tax year label (``"2025-2026"``, 6 Apr to 5 Apr) for ``date``; ``"undated"`` for None."""
    return current_tax_year(date) if date is not None else UNDATED


def is_pension_account(account: Optional[str]) -> bool:
    """Whether ``account`` is a defined contribution pension (e.g. ``sipp``).

    Delegates to the backend's ``is_defined_contribution_account`` and inherits its
    contract: case-folding, whitespace handling and empty-string handling are the
    backend's responsibility, not re-implemented here, so callers should not assume
    any local normalisation. Only ``None`` is coerced here (to ``""``).
    """
    # The ``or ""`` guard only maps None to the backend's empty-string behaviour.
    return is_defined_contribution_account(account or "")


def classify_pension_movement(tx: Any) -> Optional[str]:
    """Kind of money a pension-account row brings in, or None when it brings none in.

    Based on the stored types and comments (HL statements): a TRANSFER_IN row, or a
    DEPOSIT commented "... transfer in ..." (e.g. "SIPP transfer in (BACS)"), is a
    transfer from another scheme; a DEPOSIT mentioning "tax relief" (e.g. "SIPP tax
    relief claim (relief at source)") is basic-rate relief added by the provider; a
    DEPOSIT tagged with one of :data:`EMPLOYER_COMMENT_TAGS` as a whole word (e.g.
    "Employer contribution" or "Salary sacrifice contribution") is an employer
    contribution, unless it also names a transfer, refund, reversal, repayment or
    correction, in which case it is ``other_deposit``; any
    other DEPOSIT mentioning "contribution" is a personal contribution. A DEPOSIT
    matching none of these is ``other_deposit`` rather than being guessed into one.
    Only meaningful for rows in a pension account (see :func:`is_pension_account`).
    """
    row_type = _row_type(tx)
    comment = (tx.comments or "").lower()
    if row_type == "TRANSFER_IN":
        return TRANSFER_IN
    if row_type != "DEPOSIT":
        return None
    # A structured ``kind`` (nestfeather #10797) wins over the comment text (#746);
    # a null or non-pension kind falls back to the comment rules below.
    kind = getattr(tx, "kind", None)
    if kind in _PENSION_KINDS:
        return kind
    if "transfer in" in comment:
        return TRANSFER_IN
    if "tax relief" in comment:
        return TAX_RELIEF
    if _EMPLOYER_TAG_RE.search(comment):
        return OTHER_DEPOSIT if _NOT_A_CONTRIBUTION_RE.search(comment) else EMPLOYER_CONTRIBUTION
    if "contribution" in comment:
        return PERSONAL_CONTRIBUTION
    return OTHER_DEPOSIT


def _empty_year() -> Dict[str, Any]:
    return {
        "personal_contributions_gbp": 0.0,
        "personal_contributions_count": 0,
        "tax_relief_gbp": 0.0,
        "tax_relief_count": 0,
        "employer_contributions_gbp": 0.0,
        "employer_contributions_count": 0,
        "gross_contributions_gbp": 0.0,
        "transfers_in_gbp": 0.0,
        "transfers_in_count": 0,
        "transfers_in_unvalued_count": 0,
        "other_deposits_gbp": 0.0,
        "other_deposits_count": 0,
    }


# Fields whose money counts towards the pension annual allowance (gross contributions).
GROSS_FIELDS = ("personal_contributions", "tax_relief", "employer_contributions")

_KIND_FIELDS = {
    PERSONAL_CONTRIBUTION: "personal_contributions",
    TAX_RELIEF: "tax_relief",
    EMPLOYER_CONTRIBUTION: "employer_contributions",
    TRANSFER_IN: "transfers_in",
    OTHER_DEPOSIT: "other_deposits",
}


def _pension_movements(transactions: Iterable[Any]) -> Iterator[Tuple[Any, str]]:
    """``(row, kind)`` for each GBP pension-account row that brings money in."""
    for tx in transactions:
        if not is_pension_account(tx.account) or not _is_gbp(tx):
            continue
        kind = classify_pension_movement(tx)
        if kind is not None:
            yield tx, kind


def gross_contribution_rows(transactions: Iterable[Any], tax_year: str) -> List[Tuple[Any, str]]:
    """``(row, kind)`` for the rows :func:`pension_contributions_by_tax_year` adds into
    ``gross_contributions_gbp`` for ``tax_year``."""
    return [
        (tx, kind)
        for tx, kind in _pension_movements(transactions)
        if _KIND_FIELDS[kind] in GROSS_FIELDS and tx.amount_minor is not None and tax_year_of(_row_date(tx)) == tax_year
    ]


def pension_contributions_by_tax_year(transactions: Iterable[Any]) -> Dict[str, Dict[str, Any]]:
    """Pension money in, per UK tax year, with contributions, relief, employer money and transfers kept apart.

    ``transactions`` are ``backend.routes.transactions.Transaction``-like rows (``type``,
    ``account``, ``date``, ``amount_minor`` in pence, ``currency``, ``comments``); rows
    outside a pension account, non-GBP rows and rows that bring no money in are
    ignored. Filter by owner first: the result does not separate owners.

    Returns ``{tax_year: {personal_contributions_gbp, tax_relief_gbp,
    employer_contributions_gbp, gross_contributions_gbp, transfers_in_gbp,
    other_deposits_gbp, ...}}`` sorted by tax year, each amount with a matching
    ``_count``. ``gross_contributions_gbp`` is personal contributions plus tax relief
    plus employer (including salary sacrifice) contributions, i.e. what counts towards
    the annual allowance; transfers are never part of it.
    ``transfers_in_unvalued_count`` counts in-specie transfers stored as units with
    no cash amount. Undated rows fall under ``"undated"``.
    """
    pence: Dict[str, Dict[str, float]] = defaultdict(lambda: defaultdict(float))
    years: Dict[str, Dict[str, Any]] = defaultdict(_empty_year)
    for tx, kind in _pension_movements(transactions):
        year = tax_year_of(_row_date(tx))
        field = _KIND_FIELDS[kind]
        years[year][f"{field}_count"] += 1
        if tx.amount_minor is None:
            if kind == TRANSFER_IN:
                years[year]["transfers_in_unvalued_count"] += 1
            continue
        pence[year][field] += tx.amount_minor
    for year, totals in pence.items():
        for field, amount in totals.items():
            years[year][f"{field}_gbp"] = _gbp(amount)
        gross = sum(totals.get(field, 0.0) for field in GROSS_FIELDS)
        years[year]["gross_contributions_gbp"] = _gbp(gross)
    return {year: years[year] for year in sorted(years)}


def _normalise_group_by(group_by: Optional[List[str]]) -> List[str]:
    if group_by is None:
        return list(DEFAULT_GROUP_BY)
    bad = [g for g in group_by if not isinstance(g, str) or g.strip().lower() not in GROUP_DIMENSIONS]
    if bad:
        raise ValueError(f"group_by entries must be drawn from {list(GROUP_DIMENSIONS)}, got: {bad!r}")
    wanted = {g.strip().lower() for g in group_by}
    return [g for g in GROUP_DIMENSIONS if g in wanted]


def _select_rows(owner: str, account: Optional[str], start: Optional[dt.date], end: Optional[dt.date]) -> List[Any]:
    """Every row for ``owner`` matching the filters, without any row limit.

    Raises ValueError when the owner has no transactions at all, so a misspelt owner
    is not reported as an empty history.
    """
    owner_rows = [tx for tx in load_all_transactions() if (tx.owner or "").lower() == owner.lower()]
    if not owner_rows:
        raise ValueError(f"no transactions found for owner {owner!r}; owners come from list_owners")
    selected = []
    for tx in owner_rows:
        tx_date = _row_date(tx)
        if account and (tx.account or "").lower() != account.lower():
            continue
        if start is not None and (tx_date is None or tx_date < start):
            continue
        if end is not None and (tx_date is None or tx_date > end):
            continue
        selected.append(tx)
    return selected


def _group_key(tx: Any, dimensions: List[str]) -> Tuple[str, ...]:
    values = {"type": _row_type(tx), "account": (tx.account or "").lower(), "tax_year": tax_year_of(_row_date(tx))}
    return tuple(values[d] for d in dimensions)


def _grouped_totals(rows: Iterable[Any], dimensions: List[str]) -> List[Dict[str, Any]]:
    counts: Dict[Tuple[str, ...], List[float]] = defaultdict(lambda: [0, 0, 0.0])  # count, unvalued, pence
    for tx in rows:
        entry = counts[_group_key(tx, dimensions)]
        entry[0] += 1
        if tx.amount_minor is None:
            entry[1] += 1
        else:
            entry[2] += tx.amount_minor
    return [
        {**dict(zip(dimensions, key)), "count": count, "unvalued_count": unvalued, "total_gbp": _gbp(pence)}
        for key, (count, unvalued, pence) in sorted(counts.items())
    ]


def sells_with_unknown_cost_basis(rows: Iterable[Any]) -> Dict[str, Any]:
    """SELLs whose realised gain can't be computed because acquisitions are missing.

    ``count``/``proceeds_gbp`` cover sells with no matched cost at all
    (``cost_basis_gbp`` 0 and ``unmatched_units`` > 0); ``partially_matched_*``
    cover sells where only some units were matched. Either way the stored
    ``realised_gain_gbp`` is absent, so realised gains are understated.
    """
    unknown = [0, 0.0]
    partial = [0, 0.0]
    for tx in rows:
        if _row_type(tx) != "SELL" or not (tx.unmatched_units or 0) > 0:
            continue
        bucket = unknown if not tx.cost_basis_gbp else partial
        bucket[0] += 1
        bucket[1] += tx.proceeds_gbp if tx.proceeds_gbp is not None else (tx.amount_minor or 0) / 100
    return {
        "count": unknown[0],
        "proceeds_gbp": round(unknown[1], 2),
        "partially_matched_count": partial[0],
        "partially_matched_proceeds_gbp": round(partial[1], 2),
    }


@_tool_errors
def summarise_transactions(
    owner: str,
    account: Optional[str] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    group_by: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """GBP totals and counts over ALL of an owner's matching transactions; use it for any sum.

    Prefer it to adding up get_transactions rows, whose ``amount_minor`` is in
    pence and which returns at most 200 rows. ``owner`` from list_owners;
    optional ``account`` (e.g. ``sipp``) and inclusive ``start_date``/``end_date``
    (YYYY-MM-DD). ``group_by`` is any of ``type``, ``account``, ``tax_year``
    (UK, 6 Apr to 5 Apr, e.g. ``2025-2026``); default all three, ``[]`` for one
    grand total. Every money field is GBP (``_gbp``), never pence.

    Returns ``{owner, account, start_date, end_date, group_by, row_count,
    groups, pension_contributions_by_tax_year, sells_with_unknown_cost_basis,
    excluded_non_gbp_count}``. Each group has its dimension values plus
    ``count``, ``total_gbp`` and ``unvalued_count`` (rows with no cash amount,
    e.g. in-specie transfers). ``pension_contributions_by_tax_year`` splits
    pension money in into personal contributions, tax relief, employer
    contributions (incl. salary sacrifice; gross = personal + relief +
    employer) and transfers-in; transfers are not contributions.
    ``sells_with_unknown_cost_basis`` counts SELLs whose cost is missing, so
    realised gains are understated. Non-GBP rows are left out of all totals.
    """

    owner = (owner or "").strip()
    if not owner:
        raise ValueError("owner is required; owners come from list_owners")
    start = dt.date.fromisoformat(start_date) if start_date else None
    end = dt.date.fromisoformat(end_date) if end_date else None
    dimensions = _normalise_group_by(group_by)
    account = (account or "").strip() or None
    rows = _select_rows(owner, account, start, end)
    gbp_rows = [tx for tx in rows if _is_gbp(tx)]
    return {
        "owner": owner,
        "account": account,
        "start_date": start.isoformat() if start else None,
        "end_date": end.isoformat() if end else None,
        "group_by": dimensions,
        "row_count": len(rows),
        "groups": _grouped_totals(gbp_rows, dimensions),
        "pension_contributions_by_tax_year": pension_contributions_by_tax_year(gbp_rows),
        "sells_with_unknown_cost_basis": sells_with_unknown_cost_basis(gbp_rows),
        "excluded_non_gbp_count": len(rows) - len(gbp_rows),
    }


def register_transaction_summary_tool(server: Any) -> None:
    """Register ``summarise_transactions`` on ``server``."""

    server.tool()(summarise_transactions)
