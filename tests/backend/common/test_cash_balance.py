"""Running-balance register for a cash account (#12331). Made-up data only."""

from backend.common.cash_balance import build_register


def test_running_balance_in_date_order_with_exact_pence():
    rows = [
        {"date": "2024-02-01", "type": "WITHDRAWAL", "amount_minor": 2050},
        {"date": "2024-01-01", "type": "DEPOSIT", "amount_minor": 100000},
        {"date": "2024-03-01", "type": "INTEREST", "amount_minor": 1},
        {"date": "2024-03-02", "type": "FEES", "amount_minor": 1},
    ]
    result = build_register(rows)
    assert [e["balance_minor"] for e in result["entries"]] == [100000, 97950, 97951, 97950]
    assert result["balance_minor"] == 97950
    assert result["balance_gbp"] == 979.5
    assert result["skipped"] == 0


def test_same_day_rows_keep_ledger_order():
    rows = [
        {"date": "2024-01-01", "type": "DEPOSIT", "amount_minor": 500},
        {"date": "2024-01-01", "type": "WITHDRAWAL", "amount_minor": 200},
    ]
    assert [e["type"] for e in build_register(rows)["entries"]] == ["DEPOSIT", "WITHDRAWAL"]


def test_ignores_trades_and_bot_estimates_and_counts_unusable_rows():
    rows = [
        {"date": "2024-01-01", "type": "BUY", "ticker": "AAA.L", "units": 1, "amount_minor": 999},
        {"date": "2024-01-01", "type": "INTEREST", "amount_minor": 700, "estimated": True},
        {"date": "2024-01-02", "type": "DEPOSIT", "amount_minor": 12.5},
        {"date": "2024-01-03", "type": "DEPOSIT"},
        {"date": "2024-01-04", "type": "DEPOSIT", "amount_minor": 300},
    ]
    result = build_register(rows)
    assert result["balance_minor"] == 300
    assert result["skipped"] == 2


def test_negative_stored_amounts_use_the_type_for_direction():
    rows = [{"date": "2024-01-01", "type": "WITHDRAWAL", "amount_minor": -500}]
    assert build_register(rows)["balance_minor"] == -500


def test_empty_ledger():
    assert build_register([]) == {"entries": [], "balance_minor": 0, "balance_gbp": 0.0, "skipped": 0}


def test_unusable_amounts_are_skipped_not_counted():
    rows = [
        {"date": "2024-01-01", "type": "DEPOSIT", "amount_minor": True},
        {"date": "2024-01-02", "type": "DEPOSIT", "amount_minor": float("nan")},
        {"date": "2024-01-03", "type": "DEPOSIT", "amount_minor": float("inf")},
    ]
    result = build_register(rows)
    assert result["balance_minor"] == 0 and result["skipped"] == 3


def test_amount_direction_comes_from_the_type_as_in_the_holdings_rebuild():
    # holdings_rebuild applies abs(amount_minor) * sign, so a negative DEPOSIT adds.
    rows = [{"date": "2024-01-01", "type": "DEPOSIT", "amount_minor": -500}]
    assert build_register(rows)["balance_minor"] == 500
