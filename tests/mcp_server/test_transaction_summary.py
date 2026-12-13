import anyio
import pytest
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from backend.common.pension import is_defined_contribution_account
from backend.routes.transactions import Transaction
from nestfeather_advanced.mcp_server import tools, transaction_summary
from nestfeather_advanced.mcp_server.transaction_summary import (
    pension_contributions_by_tax_year,
    summarise_transactions,
)


def _tx(**fields):
    return Transaction(**{"owner": "steve", "account": "sipp", "currency": "GBP", **fields})


@pytest.fixture
def rows(monkeypatch):
    data = []
    monkeypatch.setattr(transaction_summary, "load_all_transactions", lambda: data)
    return data


def _group(result, **keys):
    matches = [g for g in result["groups"] if all(g.get(k) == v for k, v in keys.items())]
    assert len(matches) == 1, result["groups"]
    return matches[0]


def test_amounts_are_converted_from_pence_to_gbp(rows):
    rows += [
        _tx(date="2025-10-01", type="DIVIDEND", amount_minor=1800),
        _tx(date="2025-11-01", type="DIVIDEND", amount_minor=1535389),
    ]
    result = summarise_transactions("steve", group_by=["type"])
    assert _group(result, type="DIVIDEND") == {
        "type": "DIVIDEND",
        "count": 2,
        "unvalued_count": 0,
        "total_gbp": 15371.89,
    }
    assert "amount_minor" not in str(result)


def test_tax_year_boundary_is_6_april(rows):
    rows += [
        _tx(date="2025-04-05", type="INTEREST", amount_minor=100),
        _tx(date="2025-04-06", type="INTEREST", amount_minor=200),
        _tx(date="2026-04-05", type="INTEREST", amount_minor=400),
    ]
    result = summarise_transactions("steve", group_by=["tax_year"])
    assert _group(result, tax_year="2024-2025")["total_gbp"] == 1.0
    assert _group(result, tax_year="2025-2026") == {
        "tax_year": "2025-2026",
        "count": 2,
        "unvalued_count": 0,
        "total_gbp": 6.0,
    }


def test_pension_movements_keep_transfers_out_of_contributions(rows):
    rows += [
        _tx(
            date="2026-04-10",
            type="DEPOSIT",
            amount_minor=80000,
            comments="Regular saver contribution from bank account",
        ),
        _tx(date="2026-05-10", type="DEPOSIT", amount_minor=20000, comments="SIPP tax relief claim (relief at source)"),
        _tx(date="2026-07-21", type="DEPOSIT", amount_minor=26493697, comments="SIPP transfer in (BACS)"),
        _tx(date="2026-07-22", type="TRANSFER_IN", ticker="CTY.L", units=10, currency=None),
        _tx(date="2026-08-01", type="DEPOSIT", amount_minor=500, comments="Something unexpected"),
        _tx(date="2026-08-02", type="DIVIDEND", amount_minor=999),
        # ISA money is not pension money, even when it is a "transfer".
        _tx(account="isa", date="2026-06-01", type="DEPOSIT", amount_minor=100000, comments="Transfer subscription"),
    ]
    year = summarise_transactions("steve")["pension_contributions_by_tax_year"]["2026-2027"]
    assert year == {
        "personal_contributions_gbp": 800.0,
        "personal_contributions_count": 1,
        "tax_relief_gbp": 200.0,
        "tax_relief_count": 1,
        "employer_contributions_gbp": 0.0,
        "employer_contributions_count": 0,
        "gross_contributions_gbp": 1000.0,
        "transfers_in_gbp": 264936.97,
        "transfers_in_count": 2,
        "transfers_in_unvalued_count": 1,
        "other_deposits_gbp": 5.0,
        "other_deposits_count": 1,
    }


@pytest.mark.parametrize(
    ("account", "expected"),
    [
        ("sipp", True),
        ("SIPP", True),
        ("kz:sipp", True),
        ("personal-pension", True),
        ("ssas", True),
        ("isa", False),
        ("db-pension", False),
        ("final-salary pension", False),
        (None, False),
        ("", False),
        ("  ", False),
        ("\t\n", False),
    ],
)
def test_pension_accounts_follow_the_backend_classifier(account, expected):
    assert transaction_summary.is_pension_account(account) is expected


@pytest.mark.parametrize(
    "account",
    [
        "sipp",
        "SIPP",
        "Sipp",
        "kz:sipp",
        "KZ:SIPP",
        "workplace-sipp",
        "personal-pension",
        "Personal Pension",
        "ssas",
        "SSAS",
        " sipp ",
        "my sipp account",
        "pension",
        "isa",
        "ISA",
        "visa",
        "db-pension",
        "final-salary pension",
        "defined benefit pension",
        "",
        "  ",
        "\t\n",
        None,
    ],
)
def test_is_pension_account_agrees_with_backend_classifier(account):
    """Fails on drift: ``is_pension_account`` must stay a thin pass-through of the backend."""
    assert transaction_summary.is_pension_account(account) is is_defined_contribution_account(account or "")


def test_pension_helper_splits_by_tax_year_and_is_reusable():
    result = pension_contributions_by_tax_year(
        [
            _tx(date="2025-04-05", type="DEPOSIT", amount_minor=1000, comments="SIPP contribution (card)"),
            _tx(
                date="2025-04-06", type="DEPOSIT", amount_minor=250, comments="SIPP tax relief claim (relief at source)"
            ),
            _tx(date="2025-04-06", type="DEPOSIT", amount_minor=999, comments="SIPP contribution", currency="USD"),
        ]
    )
    assert list(result) == ["2024-2025", "2025-2026"]
    assert result["2024-2025"]["personal_contributions_gbp"] == 10.0
    assert result["2024-2025"]["tax_relief_gbp"] == 0.0
    assert result["2025-2026"]["tax_relief_gbp"] == 2.5
    assert result["2025-2026"]["personal_contributions_count"] == 0


@pytest.mark.parametrize(
    "comment",
    ["Employer contribution", "Salary sacrifice contribution", "EMPLOYER PAYMENT (payroll)", "Salary exchange"],
)
def test_employer_and_salary_sacrifice_deposits_count_towards_gross(comment):
    year = pension_contributions_by_tax_year(
        [_tx(date="2026-05-28", type="DEPOSIT", amount_minor=50000, comments=comment)]
    )["2026-2027"]
    assert year["employer_contributions_gbp"] == 500.0
    assert year["employer_contributions_count"] == 1
    assert year["gross_contributions_gbp"] == 500.0
    assert year["personal_contributions_gbp"] == 0.0
    assert year["other_deposits_count"] == 0


def test_employer_rows_add_to_personal_and_relief_without_changing_them():
    rows = [
        _tx(date="2026-05-01", type="DEPOSIT", amount_minor=80000, comments="SIPP contribution"),
        _tx(date="2026-06-01", type="DEPOSIT", amount_minor=20000, comments="SIPP tax relief claim (relief at source)"),
    ]
    without = pension_contributions_by_tax_year(rows)["2026-2027"]
    rows.append(_tx(date="2026-06-28", type="DEPOSIT", amount_minor=30000, comments="Employer contribution"))
    with_employer = pension_contributions_by_tax_year(rows)["2026-2027"]
    for field in ("personal_contributions_gbp", "tax_relief_gbp"):
        assert with_employer[field] == without[field]
    assert without["gross_contributions_gbp"] == 1000.0
    assert with_employer["gross_contributions_gbp"] == 1300.0


def test_employer_transfer_in_is_still_a_transfer():
    year = pension_contributions_by_tax_year(
        [_tx(date="2026-05-01", type="DEPOSIT", amount_minor=100000, comments="Employer scheme transfer in")]
    )["2026-2027"]
    assert year["transfers_in_gbp"] == 1000.0
    assert year["gross_contributions_gbp"] == 0.0


@pytest.mark.parametrize(
    "comment",
    [
        "Employer scheme transfer",
        "Transfer from employer scheme",
        "Refund of employer contribution",
        "Employer contribution reversal",
        "Salary sacrifice correction",
    ],
)
def test_employer_tagged_non_contributions_are_not_counted(comment):
    year = pension_contributions_by_tax_year(
        [_tx(date="2026-05-28", type="DEPOSIT", amount_minor=50000, comments=comment)]
    )["2026-2027"]
    assert year["employer_contributions_count"] == 0
    assert year["personal_contributions_count"] == 0
    assert year["gross_contributions_gbp"] == 0.0
    assert year["other_deposits_count"] == 1


def test_employer_tag_must_be_a_whole_word():
    year = pension_contributions_by_tax_year(
        [_tx(date="2026-05-28", type="DEPOSIT", amount_minor=50000, comments="Unemployerish contribution")]
    )["2026-2027"]
    assert year["employer_contributions_count"] == 0
    assert year["personal_contributions_count"] == 1


@pytest.mark.parametrize(
    "comment", ["Employer contribution - transferable benefit", "Employer contribution (repayable loan scheme)"]
)
def test_exclusion_words_must_be_whole_words(comment):
    year = pension_contributions_by_tax_year(
        [_tx(date="2026-05-28", type="DEPOSIT", amount_minor=50000, comments=comment)]
    )["2026-2027"]
    assert year["employer_contributions_count"] == 1


def test_tax_relief_takes_precedence_over_employer_tag():
    year = pension_contributions_by_tax_year(
        [_tx(date="2026-05-28", type="DEPOSIT", amount_minor=50000, comments="Employer scheme tax relief")]
    )["2026-2027"]
    assert year["tax_relief_count"] == 1
    assert year["employer_contributions_count"] == 0


def test_sells_with_unknown_cost_basis_are_flagged(rows):
    rows += [
        _tx(
            date="2022-02-02",
            type="SELL",
            amount_minor=168477,
            cost_basis_gbp=0.0,
            proceeds_gbp=1684.77,
            unmatched_units=98,
        ),
        _tx(
            date="2022-02-02",
            type="SELL",
            amount_minor=493879,
            cost_basis_gbp=2482.56,
            proceeds_gbp=4938.79,
            unmatched_units=78,
        ),
        _tx(
            date="2022-07-28",
            type="SELL",
            amount_minor=440346,
            cost_basis_gbp=5000.0,
            proceeds_gbp=4403.46,
            unmatched_units=0,
            realised_gain_gbp=-596.54,
        ),
    ]
    assert summarise_transactions("steve")["sells_with_unknown_cost_basis"] == {
        "count": 1,
        "proceeds_gbp": 1684.77,
        "partially_matched_count": 1,
        "partially_matched_proceeds_gbp": 4938.79,
    }


def test_filters_by_owner_account_and_inclusive_dates(rows):
    rows += [
        _tx(date="2025-10-01", type="DIVIDEND", amount_minor=100),
        _tx(date="2026-09-30", type="DIVIDEND", amount_minor=200),
        _tx(date="2026-10-01", type="DIVIDEND", amount_minor=400),
        _tx(date=None, type="DIVIDEND", amount_minor=800),
        _tx(account="isa", date="2026-01-01", type="DIVIDEND", amount_minor=1600),
        _tx(owner="alex", date="2026-01-01", type="DIVIDEND", amount_minor=3200),
    ]
    result = summarise_transactions(
        "STEVE", account="SIPP", start_date="2025-10-01", end_date="2026-09-30", group_by=[]
    )
    assert result["row_count"] == 2
    assert result["groups"] == [{"count": 2, "unvalued_count": 0, "total_gbp": 3.0}]
    undated = summarise_transactions("steve", account="sipp", group_by=["tax_year"])
    assert _group(undated, tax_year="undated")["total_gbp"] == 8.0


def test_no_limit_truncation(rows):
    rows += [_tx(date="2026-01-01", type="INTEREST", amount_minor=1) for _ in range(1000)]
    result = summarise_transactions("steve", group_by=["type"])
    assert result["row_count"] == 1000
    assert _group(result, type="INTEREST")["total_gbp"] == 10.0


def test_non_gbp_rows_are_excluded_from_totals(rows):
    rows += [
        _tx(date="2026-01-01", type="DIVIDEND", amount_minor=100),
        _tx(date="2026-01-01", type="DIVIDEND", amount_minor=999, currency="USD"),
    ]
    result = summarise_transactions("steve", group_by=["type"])
    assert result["excluded_non_gbp_count"] == 1
    assert _group(result, type="DIVIDEND")["total_gbp"] == 1.0


@pytest.mark.parametrize(
    "kwargs",
    [
        {"owner": "nobody"},
        {"owner": " "},
        {"owner": "steve", "start_date": "2026-13-01"},
        {"owner": "steve", "group_by": ["ticker"]},
    ],
)
def test_bad_input_is_a_tool_error(rows, kwargs):
    rows.append(_tx(date="2026-01-01", type="DIVIDEND", amount_minor=1))
    with pytest.raises(ToolError):
        summarise_transactions(**kwargs)


def test_does_not_invoke_account_scaffold_loader(rows, monkeypatch):
    from backend.common import account_scaffold

    def _fail(*_args, **_kwargs):
        raise AssertionError("account_scaffold.load_transactions must not be called")

    monkeypatch.setattr(account_scaffold, "load_transactions", _fail)
    rows.append(_tx(date="2026-01-01", type="DIVIDEND", amount_minor=1))
    assert summarise_transactions("steve")["row_count"] == 1


def test_tool_is_registered():
    names = {tool.name for tool in anyio.run(MCPServer.list_tools, tools.mcp)}
    assert "summarise_transactions" in names


@pytest.mark.parametrize(
    ("comment", "kind", "expected"),
    [
        # kind wins over a comment that would be misread (#746).
        ("Transfer of contribution", "personal_contribution", "personal_contribution"),
        ("Regular saver contribution", "transfer_in", "transfer_in"),
        ("Contribution", "employer_contribution", "employer_contribution"),
        ("Contribution", "tax_relief", "tax_relief"),
        # A null or non-pension kind falls back to the comment rules.
        ("Regular saver contribution", None, "personal_contribution"),
        ("SIPP transfer in (BACS)", None, "transfer_in"),
        ("Regular saver contribution", "isa_subscription", "personal_contribution"),
    ],
)
def test_classify_pension_movement_prefers_kind(comment, kind, expected):
    row = _tx(date="2026-05-01", type="DEPOSIT", amount_minor=7200, comments=comment, kind=kind)
    assert transaction_summary.classify_pension_movement(row) == expected


def test_classify_pension_movement_ignores_kind_on_non_deposit_rows():
    row = _tx(date="2026-05-01", type="WITHDRAWAL", amount_minor=100, comments="", kind="personal_contribution")
    assert transaction_summary.classify_pension_movement(row) is None
