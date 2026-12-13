"""Tax-year-aware allowance limits (#454)."""

import datetime as dt
import json
from types import SimpleNamespace

import pytest

from nestfeather_advanced import allowances
from nestfeather_advanced.allowances import (
    ANNUAL_ALLOWANCE_GBP,
    allowance_limits,
    annual_allowance,
    annual_allowance_info,
    current_tax_year,
    ledger_contributions,
    remaining_allowances,
)
from nestfeather_advanced.mcp_server import pension_tools


@pytest.mark.parametrize(
    ("tax_year", "expected"),
    [
        ("2011-2012", 50_000.0),
        ("2013-2014", 50_000.0),
        ("2014-2015", 40_000.0),
        ("2022-2023", 40_000.0),
        ("2023-2024", 60_000.0),
        ("2026-2027", 60_000.0),
    ],
)
def test_pension_allowance_by_tax_year(tax_year, expected):
    assert annual_allowance("pension", tax_year) == expected


@pytest.mark.parametrize(
    ("tax_year", "expected"),
    [
        ("2013-2014", 11_520.0),
        ("2014-2015", 15_000.0),
        ("2016-2017", 15_240.0),
        ("2017-2018", 20_000.0),
        ("2026-2027", 20_000.0),
    ],
)
def test_isa_allowance_by_tax_year(tax_year, expected):
    assert annual_allowance("ISA", tax_year) == expected


def test_years_after_the_table_reuse_the_last_figure_and_are_assumed():
    assert annual_allowance_info("pension", "2031-2032") == {"limit_gbp": 60_000.0, "assumed": True}
    assert annual_allowance_info("ISA", "2031-2032") == {"limit_gbp": 20_000.0, "assumed": True}
    assert annual_allowance_info("pension", "2025-2026") == {"limit_gbp": 60_000.0, "assumed": False}


@pytest.mark.parametrize("tax_year", ["2005-2006", "2025", "2025-2027", "abcd-efgh", ""])
def test_unknown_or_malformed_years_raise(tax_year):
    with pytest.raises(ValueError):
        annual_allowance("pension", tax_year)


def test_unknown_account_raises():
    with pytest.raises(KeyError):
        annual_allowance("LISA", "2025-2026")


def test_remaining_allowances_uses_the_tax_year_it_is_given(tmp_path):
    current = remaining_allowances("nobody", "2026-2027", root=tmp_path)
    assert current["pension"]["limit"] == 60_000.0
    assert current["ISA"]["limit"] == 20_000.0
    older = remaining_allowances("nobody", "2022-2023", root=tmp_path)
    assert older["pension"]["limit"] == 40_000.0
    assert older["ISA"]["limit"] == 20_000.0


def test_remaining_allowances_shape_and_clamping(tmp_path):
    (tmp_path / "allowances").mkdir()
    (tmp_path / "allowances" / "dave.json").write_text(json.dumps({"2023-2024": {"pension": 45_000, "ISA": 25_000}}))
    res = remaining_allowances("dave", "2023-2024", root=tmp_path)
    manual = {"manual_override": True}
    assert res == {
        "ISA": {"used": 25_000.0, "limit": 20_000.0, "remaining": 0.0, **manual},
        "pension": {"used": 45_000.0, "limit": 60_000.0, "remaining": 15_000.0, **manual},
    }
    custom = remaining_allowances("dave", "2023-2024", limits={"pension": 50_000}, root=tmp_path)
    assert custom == {"pension": {"used": 45_000.0, "limit": 50_000.0, "remaining": 5_000.0, **manual}}


def test_allowance_limits_cover_every_account_type():
    limits = allowance_limits(current_tax_year())
    assert limits["pension"] == 60_000.0
    assert set(limits) == {"ISA", "pension"}


def test_remaining_allowances_flags_a_reused_limit(tmp_path):
    last = max(max(table) for table in ANNUAL_ALLOWANCE_GBP.values())
    start = int(last.split("-")[0]) + 1
    later = f"{start}-{start + 1}"

    known = remaining_allowances("nobody", last, root=tmp_path)
    assumed = remaining_allowances("nobody", later, root=tmp_path)
    custom = remaining_allowances("nobody", later, limits={"pension": 50_000}, root=tmp_path)

    assert all("limit_assumed" not in entry for entry in known.values())
    assert assumed["pension"] == {**known["pension"], "limit_assumed": True}
    assert assumed["ISA"] == {**known["ISA"], "limit_assumed": True}
    assert custom == {"pension": {"used": 0.0, "limit": 50_000.0, "remaining": 50_000.0, "counted_rows": []}}


def test_current_tax_year_boundary():
    assert current_tax_year(dt.date(2023, 4, 5)) == "2022-2023"
    assert current_tax_year(dt.date(2023, 4, 6)) == "2023-2024"


def test_pension_tools_shares_the_single_table():
    assert pension_tools.PENSION_ANNUAL_ALLOWANCE_GBP is ANNUAL_ALLOWANCE_GBP["pension"]
    for tax_year in ("2013-2014", "2020-2021", "2024-2025", "2031-2032"):
        info = annual_allowance_info("pension", tax_year)
        assert pension_tools.annual_allowance_for(tax_year) == {
            "annual_allowance_gbp": info["limit_gbp"],
            "annual_allowance_assumed": info["assumed"],
        }
    assert allowances.PENSION_ANNUAL_ALLOWANCE_GBP is ANNUAL_ALLOWANCE_GBP["pension"]


# --- Usage derived from the transaction ledger (#737) ---


def _tx(account, amount_gbp, comments, date="2026-05-01", type_="DEPOSIT", currency="GBP", kind=None):
    return SimpleNamespace(
        owner="steve",
        account=account,
        type=type_,
        date=date,
        amount_minor=None if amount_gbp is None else round(amount_gbp * 100),
        currency=currency,
        comments=comments,
        kind=kind,
    )


STEVE_SIPP_2026_27 = (
    [_tx("SIPP", 72.0, "Regular saver contribution from bank account", f"2026-0{m}-10") for m in (4, 5, 6, 7)]
    + [_tx("SIPP", 18.0, "SIPP tax relief claim (relief at source)", f"2026-0{m}-20") for m in (4, 5, 6, 7, 8, 9)]
    + [_tx("SIPP", 264_936.97, "SIPP transfer in (BACS)", "2026-06-01")]
)


def test_pension_usage_counts_contributions_and_relief_but_not_transfers_in(tmp_path):
    res = remaining_allowances("steve", "2026-2027", root=tmp_path, transactions=STEVE_SIPP_2026_27)
    pension, isa = res["pension"], res["ISA"]
    assert len(pension.pop("counted_rows")) == 10
    assert pension == {"used": 396.0, "limit": 60_000.0, "remaining": 59_604.0}
    assert isa == {"used": 0.0, "limit": 20_000.0, "remaining": 20_000.0, "counted_rows": []}


def test_pension_contribution_alone_counts():
    rows = [_tx("SIPP", 72.0, "Regular saver contribution from bank account")]
    assert ledger_contributions("steve", "2026-2027", rows)["pension"] == 72.0


def test_relief_at_source_top_up_counts():
    rows = [_tx("SIPP", 18.0, "SIPP tax relief claim (relief at source)")]
    assert ledger_contributions("steve", "2026-2027", rows)["pension"] == 18.0


def test_pension_transfer_in_never_counts():
    rows = [
        _tx("SIPP", 264_936.97, "SIPP transfer in (BACS)"),
        _tx("SIPP", None, "In specie transfer", type_="TRANSFER_IN"),
    ]
    assert ledger_contributions("steve", "2026-2027", rows)["pension"] == 0.0


def test_isa_subscriptions_count_but_isa_transfers_and_other_years_do_not():
    rows = [
        _tx("ISA", 5_000.0, "Debit card subscription"),
        _tx("ISA", 1_000.0, "Lifetime ISA top-up", date="2027-04-05"),
        _tx("ISA", 30_000.0, "ISA transfer in from Vanguard"),
        _tx("ISA", 2_000.0, "Subscription", date="2026-04-05"),  # previous tax year
        _tx("ISA", 500.0, "Subscription", type_="BUY"),
        _tx("SIPP", 72.0, "Regular saver contribution from bank account"),
    ]
    assert ledger_contributions("steve", "2026-2027", rows) == {"ISA": 6_000.0, "pension": 72.0}


def test_json_override_replaces_ledger_figure_per_account(tmp_path):
    (tmp_path / "allowances").mkdir()
    (tmp_path / "allowances" / "steve.json").write_text(json.dumps({"2026-2027": {"ISA": 1_234}}))
    res = remaining_allowances("steve", "2026-2027", root=tmp_path, transactions=STEVE_SIPP_2026_27)
    assert res["ISA"]["used"] == 1_234.0
    assert res["pension"]["used"] == 396.0


def test_ledger_errors_raise_rather_than_report_zero_used(tmp_path):
    rows = [_tx("SIPP", 72.0, "Regular saver contribution from bank account", date="not-a-date")]
    with pytest.raises(ValueError):
        remaining_allowances("steve", "2026-2027", root=tmp_path, transactions=rows)


def test_isa_rule_matches_the_allowance_guardian():
    from backend.allowance_guardian import projection

    rows = [
        _tx("ISA", 5_000.0, "Debit card subscription"),
        _tx("ISA", 1_000.0, "Lifetime ISA top-up", date="2027-04-05"),
        _tx("ISA", 30_000.0, "ISA transfer in from Vanguard"),
        _tx("ISA", 2_000.0, "Subscription", date="2026-04-05"),
        _tx("ISA", 500.0, "Subscription", type_="BUY"),
        _tx("ISA", 250.0, "Subscription", currency="USD"),
        _tx("ISA", -300.0, "Subscription reversed"),
        _tx("SIPP", 72.0, "Regular saver contribution from bank account"),
    ]
    guardian_minor = projection.isa_subscribed_minor(rows, dt.date(2027, 4, 5))
    assert ledger_contributions("steve", "2026-2027", rows)["ISA"] == guardian_minor / 100
    # £5,000 + £1,000 - the £300 reversal (#745).
    assert ledger_contributions("steve", "2026-2027", rows)["ISA"] == 5_700.0


def test_isa_reversals_never_take_the_year_below_zero():
    rows = [_tx("ISA", 100.0, "Subscription"), _tx("ISA", -400.0, "Subscription reversed")]
    assert ledger_contributions("steve", "2026-2027", rows)["ISA"] == 0.0


def test_isa_kind_wins_over_the_comment_and_matches_the_guardian():
    from backend.allowance_guardian import projection

    rows = [
        # The comment reads as a transfer, but kind says subscription: counted.
        _tx("ISA", 2_000.0, "Transfer from current account", kind="isa_subscription"),
        # The comment reads as a subscription, but kind says ISA transfer: not counted.
        _tx("ISA", 9_000.0, "Payment in", kind="isa_transfer_in"),
        # No kind: the comment rule applies.
        _tx("ISA", 30_000.0, "ISA transfer in from Vanguard"),
        _tx("ISA", 500.0, "Subscription"),
        # A kind that is not an ISA kind falls back to the comment, as in the guardian.
        _tx("ISA", 700.0, "Transfer in from Vanguard", kind="personal_contribution"),
        _tx("ISA", 100.0, "Subscription", kind="personal_contribution"),
        # A reversed ISA transfer is excluded, not netted against subscriptions.
        _tx("ISA", -4_000.0, "Payment reversed", kind="isa_transfer_in"),
    ]
    guardian_minor = projection.isa_subscribed_minor(rows, dt.date(2027, 4, 5))
    assert ledger_contributions("steve", "2026-2027", rows)["ISA"] == guardian_minor / 100 == 2_600.0


# --- Ledger loading and overrides (#744) ---


def _loader_returns(monkeypatch, rows):
    import backend.routes.transactions as transactions_route

    monkeypatch.setattr(transactions_route, "load_all_transactions", lambda: rows)


def test_loader_failure_propagates_when_transactions_are_not_given(monkeypatch, tmp_path):
    import backend.routes.transactions as transactions_route

    def broken():
        raise OSError("ledger unreadable")

    monkeypatch.setattr(transactions_route, "load_all_transactions", broken)
    with pytest.raises(OSError, match="ledger unreadable"):
        remaining_allowances("steve", "2026-2027", root=tmp_path)


def test_loaded_rows_are_filtered_by_owner_case_insensitively(monkeypatch, tmp_path):
    steve = _tx("ISA", 1_000.0, "Subscription")
    steve.owner = "Steve"
    alice = _tx("ISA", 4_000.0, "Subscription")
    alice.owner = "alice"
    unowned = _tx("ISA", 2_000.0, "Subscription")
    unowned.owner = None
    _loader_returns(monkeypatch, [steve, alice, unowned])

    res = remaining_allowances("steve", "2026-2027", root=tmp_path)

    assert res["ISA"]["used"] == 1_000.0


def test_json_pension_override_replaces_ledger_figure_and_is_logged(tmp_path, caplog):
    (tmp_path / "allowances").mkdir()
    (tmp_path / "allowances" / "steve.json").write_text(json.dumps({"2026-2027": {"pension": 1_500}}))

    with caplog.at_level("INFO", logger="nestfeather_advanced.allowances"):
        res = remaining_allowances("steve", "2026-2027", root=tmp_path, transactions=STEVE_SIPP_2026_27)

    assert res["pension"]["used"] == 1_500.0
    assert res["ISA"]["used"] == 0.0
    assert any("overrides 2026-2027 pension usage: 1500.00 (ledger 396.00)" in r.getMessage() for r in caplog.records)


# --- The rows behind each usage figure (nestfeather #12098) ---


def test_counted_rows_add_up_to_the_usage_figure(tmp_path):
    rows = STEVE_SIPP_2026_27 + [
        _tx("ISA", 5_000.0, "Debit card subscription", date="2026-06-02"),
        _tx("ISA", -400.0, "Reversed subscription", date="2026-06-03"),
        _tx("ISA", 30_000.0, "ISA transfer in from Vanguard"),
        _tx("ISA", 2_000.0, "Subscription", date="2026-04-05"),  # previous tax year
    ]

    res = remaining_allowances("steve", "2026-2027", root=tmp_path, transactions=rows)

    for account in ("ISA", "pension"):
        counted = res[account]["counted_rows"]
        assert sum(row["amount_gbp"] for row in counted) == pytest.approx(res[account]["used"])
        assert [row["date"] for row in counted] == sorted(row["date"] for row in counted)
    assert [row["amount_gbp"] for row in res["ISA"]["counted_rows"]] == [5_000.0, -400.0]
    assert {row["kind"] for row in res["pension"]["counted_rows"]} == {"personal_contribution", "tax_relief"}
    assert all("transfer" not in row["comments"].lower() for row in res["pension"]["counted_rows"])


def test_counted_row_carries_the_ledger_fields(tmp_path):
    rows = [_tx("SIPP", 72.0, "Regular saver contribution from bank account", date="2026-05-01T09:30:00")]

    res = remaining_allowances("steve", "2026-2027", root=tmp_path, transactions=rows)

    assert res["pension"]["counted_rows"] == [
        {
            "date": "2026-05-01",
            "account": "SIPP",
            "type": "DEPOSIT",
            "kind": "personal_contribution",
            "amount_gbp": 72.0,
            "comments": "Regular saver contribution from bank account",
        }
    ]
    assert res["ISA"]["counted_rows"] == []


def test_overridden_account_lists_no_rows(tmp_path):
    (tmp_path / "allowances").mkdir()
    (tmp_path / "allowances" / "steve.json").write_text(json.dumps({"2026-2027": {"pension": 1_500}}))

    res = remaining_allowances("steve", "2026-2027", root=tmp_path, transactions=STEVE_SIPP_2026_27)

    assert res["pension"]["manual_override"] is True
    assert "counted_rows" not in res["pension"]
    assert res["ISA"]["counted_rows"] == []


def test_kind_constants_are_nestfeathers_cash_kinds():
    # #779: the structured kinds come from nestfeather's single definition, shared with the guardian.
    from backend.allowance_guardian import projection
    from backend.common import cash_kind
    from nestfeather_advanced.mcp_server import transaction_summary

    assert (allowances.ISA_SUBSCRIPTION_KIND, allowances.ISA_TRANSFER_IN_KIND) == (
        cash_kind.ISA_SUBSCRIPTION,
        cash_kind.ISA_TRANSFER_IN,
    )
    assert projection.ISA_SUBSCRIPTION == allowances.ISA_SUBSCRIPTION_KIND
    assert transaction_summary._PENSION_KINDS == {
        cash_kind.PERSONAL_CONTRIBUTION,
        cash_kind.TAX_RELIEF,
        cash_kind.EMPLOYER_CONTRIBUTION,
        cash_kind.TRANSFER_IN,
    }


def test_allowance_limits_constant_is_deprecated_but_current(monkeypatch):
    """#563/#566: the old name still imports, warns, and reflects the current tax year."""
    monkeypatch.setattr(allowances, "current_tax_year", lambda today=None: "2024-2025")

    with pytest.warns(DeprecationWarning, match="allowance_limits"):
        from nestfeather_advanced.allowances import ALLOWANCE_LIMITS

    assert ALLOWANCE_LIMITS == allowances.allowance_limits("2024-2025")


def test_unknown_module_attribute_still_raises():
    with pytest.raises(AttributeError):
        allowances.NOT_A_THING  # noqa: B018
