"""Running-balance register for a cash or savings account (#12331).

Built from the account's own ledger rows. Only cash movements count: DEPOSIT,
WITHDRAWAL, INTEREST, FEES and the like, in whole pence (``amount_minor``), so
the balance is exact integer arithmetic. Trades and transfers of instruments
are not cash movements here and are skipped. Rows flagged as bot estimates
(``estimated``, ``attribution_only``, ``attributed_sweep``) are not real money
and are skipped too, as the holdings rebuild does.
"""

from __future__ import annotations

from typing import Any, Dict, List, Mapping, Sequence

# Sign of each cash movement type on the account's balance.
CASH_SIGNS: Dict[str, int] = {
    "DEPOSIT": 1,
    "WITHDRAWAL": -1,
    "DIVIDEND": 1,
    "DIVIDENDS": 1,
    "INTEREST": 1,
    "FEES": -1,
    "FEE": -1,
    "FEES_REFUND": 1,
    "INTEREST_CHARGE": -1,
}
_NOT_MONEY_FLAGS = ("estimated", "attribution_only", "attributed_sweep")


def _pence(value: Any) -> int | None:
    """``value`` as whole pence, or ``None`` for a missing, non-numeric or part-penny amount."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value != value or value in (float("inf"), float("-inf")) or value != int(value):
        return None
    return abs(int(value))


def build_register(rows: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    """Entries in date order, each with the balance after it, plus the closing balance.

    ``skipped`` counts cash-type rows that could not be used (no whole-pence
    ``amount_minor``), so the page can say the balance may be incomplete.
    Rows of the same date keep their ledger order.
    """
    indexed = sorted(enumerate(rows), key=lambda item: (str(item[1].get("date") or "")[:10] or "9999-99-99", item[0]))
    entries: List[Dict[str, Any]] = []
    balance = 0
    skipped = 0
    for index, row in indexed:
        tx_type = str(row.get("type") or "").upper()
        sign = CASH_SIGNS.get(tx_type)
        if sign is None or any(row.get(flag) is True for flag in _NOT_MONEY_FLAGS):
            continue
        pence = _pence(row.get("amount_minor"))
        if pence is None:
            skipped += 1
            continue
        change = sign * pence
        balance += change
        entries.append(
            {
                "index": index,
                "id": row.get("id"),
                "date": str(row.get("date") or "")[:10] or None,
                "type": tx_type,
                "description": row.get("comments") or row.get("reason") or "",
                "change_minor": change,
                "balance_minor": balance,
            }
        )
    return {"entries": entries, "balance_minor": balance, "balance_gbp": balance / 100, "skipped": skipped}
