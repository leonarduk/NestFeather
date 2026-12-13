import logging
from datetime import date as real_date
from datetime import datetime as real_datetime

import pytest

from backend.common.user_config import UserConfig
from nestfeather_advanced import compliance


class FixedDate(real_date):
    min = real_date.min

    @classmethod
    def today(cls):
        return cls(2024, 1, 31)


class FixedDateTime(real_datetime):
    @classmethod
    def now(cls, tz=None):
        if tz is None:
            return cls(2024, 1, 31, 12, 0, 0)
        return cls(2024, 1, 31, 12, 0, 0, tzinfo=tz)


@pytest.fixture
def stubbed_env(monkeypatch):
    strict_cfg = UserConfig(
        hold_days_min=30,
        max_trades_per_month=2,
        approval_exempt_types=[],
        approval_exempt_tickers=[],
    )

    monkeypatch.setattr(
        compliance,
        "load_transactions",
        lambda owner, accounts_root=None, scaffold_missing=False: [],
    )
    monkeypatch.setattr(compliance, "load_approvals", lambda owner, accounts_root=None: {})
    monkeypatch.setattr(
        compliance,
        "load_user_config",
        lambda owner, accounts_root=None: strict_cfg,
    )
    monkeypatch.setattr(
        compliance,
        "get_instrument_meta",
        lambda ticker: {
            "instrumentType": "STOCK",
            "assetClass": "EQUITY",
            "sector": "TECH",
        },
    )
    monkeypatch.setattr(compliance, "is_approval_valid", lambda approval, asof: False)
    monkeypatch.setattr(compliance, "date", FixedDate)
    monkeypatch.setattr(compliance, "datetime", FixedDateTime)


def test_check_trade_requires_owner(monkeypatch):
    called = False

    def fake_load_transactions(owner, accounts_root=None, scaffold_missing=False):
        nonlocal called
        called = True
        return []

    monkeypatch.setattr(compliance, "load_transactions", fake_load_transactions)

    with pytest.raises(ValueError, match="owner is required"):
        compliance.check_trade({"ticker": "ABC"})

    assert called is False


def test_check_trade_missing_owner_raises_without_scaffold(tmp_path, monkeypatch):
    accounts_root = tmp_path / "accounts"
    trade = {
        "owner": "newbie",
        "ticker": "PFE",
        "type": "buy",
        "date": "1970-01-01",
        "shares": 1,
    }

    monkeypatch.setattr(
        compliance,
        "get_instrument_meta",
        lambda ticker: {},
    )

    with pytest.raises(FileNotFoundError):
        compliance.check_trade(trade, accounts_root)

    assert not (accounts_root / "newbie").exists()


def test_check_transactions_logs_sanitised_invalid_share_count(monkeypatch, stubbed_env, caplog):
    """Malformed ``shares`` values are logged with control chars stripped.

    Regression test for #4015: the warning must not leak raw ``\\r``/``\\n``
    from attacker-controlled transaction fields into the log stream
    (CWE-117 log injection) - sanitise_log_value() must run on every logged
    field, and the sanitised shares/ticker/date values must appear in the
    warning message.
    """
    txs = [
        {
            "date": "2024-01-05",
            "ticker": "ABC\r\ninjected",
            "type": "buy",
            "shares": "not-a-number\r\nmalicious",
        }
    ]

    with caplog.at_level("WARNING"):
        result = compliance._check_transactions("alice", txs)

    assert result["warnings"] == []

    warning_records = [r for r in caplog.records if "invalid share count" in r.getMessage()]
    assert len(warning_records) == 1
    message = warning_records[0].getMessage()

    assert "\r" not in message
    assert "\n" not in message
    assert "not-a-numbermalicious" in message
    assert "ABCinjected" in message


def test_check_transactions_skips_sell_without_ticker(monkeypatch, stubbed_env):
    """Imported rows with only ``instrument_name`` must not crash the check."""

    def fail_meta(ticker):
        raise AssertionError(f"get_instrument_meta called with {ticker!r}")

    monkeypatch.setattr(compliance, "get_instrument_meta", fail_meta)
    txs = [
        {"date": "2024-01-05", "type": "BUY", "instrument_name": "Some Fund", "units": 5},
        {"date": "2024-02-05", "type": "SELL", "instrument_name": "Some Fund", "units": 5},
    ]

    result = compliance._check_transactions("alice", txs)

    assert result["warnings"] == []


@pytest.mark.parametrize("row", [{"type": "SELL "}, {"type": " ", "kind": "sell"}])
def test_padded_or_kind_only_action_without_ticker_is_counted_as_skipped(caplog, stubbed_env, row):
    """#533: the skip count reads the action like is_trade, so " SELL " is a skipped sell, not ignored."""
    owner = f"padded-{row['type'].strip() or 'kind'}"
    txs = [{"date": "2024-02-05", "instrument_name": "Some Fund", "units": 5, **row}]

    with caplog.at_level(logging.WARNING, logger=compliance.__name__):
        compliance._check_transactions(owner, txs)

    assert f"skipped 1 buy/sell transaction(s) without ticker for {owner}" in caplog.text


def test_units_count_as_shares_when_shares_are_absent(stubbed_env):
    """A BUY recorded with ``units`` (no ``shares``) is an open position with a hold countdown."""
    txs = [{"date": "2024-01-21", "type": "BUY", "ticker": "AAA.L", "units": 5}]

    result = compliance._check_transactions("alice", txs)

    assert result["hold_countdowns"] == {"AAA.L": 20}


def test_units_sold_close_the_position(stubbed_env):
    txs = [
        {"date": "2023-11-01", "type": "BUY", "ticker": "AAA.L", "units": 5},
        {"date": "2024-01-21", "type": "BUY", "ticker": "AAA.L", "units": 5},
        {"date": "2024-01-25", "type": "SELL", "ticker": "AAA.L", "units": 10},
    ]

    result = compliance._check_transactions("alice", txs)

    assert result["hold_countdowns"] == {}


@pytest.mark.parametrize(
    "row",
    [
        {"type": " buy "},
        {"type": "  ", "kind": "BUY"},
        {"kind": " Purchase"},
    ],
)
def test_padded_or_kind_only_actions_are_held_as_trades(stubbed_env, row):
    """A row is_trade counts as a buy is also a buy for the holding-period rule."""
    tx = {"date": "2024-01-21", "ticker": "AAA.L", "shares": 5, **row}
    assert compliance.is_trade(tx)

    result = compliance._check_transactions("alice", [tx])

    assert result["hold_countdowns"] == {"AAA.L": 20}


_TICKERLESS = [
    {"date": "2024-01-05", "type": "BUY", "instrument_name": "Some Fund", "units": 5},
    {"date": "2024-02-05", "type": "SELL", "instrument_name": "Some Fund", "units": 5},
]


def _skipped_summaries(caplog, level):
    return [r for r in caplog.records if "without ticker for" in r.getMessage() and r.levelname == level]


def test_tickerless_rows_summarised_once_per_count(monkeypatch, stubbed_env, caplog):
    """Repeated checks over the same history warn once, not once per row per call (nestfeather#10361)."""
    monkeypatch.setattr(compliance, "_skipped_warned", {})

    with caplog.at_level("DEBUG", logger="nestfeather_advanced.compliance"):
        for _ in range(3):
            compliance._check_transactions("alice", list(_TICKERLESS))

    warnings = _skipped_summaries(caplog, "WARNING")
    assert len(warnings) == 1
    assert "skipped 2 buy/sell" in warnings[0].getMessage()
    assert len(_skipped_summaries(caplog, "DEBUG")) == 2
    per_row = [r for r in caplog.records if r.getMessage().startswith("skipping ")]
    assert per_row and all(r.levelname == "DEBUG" for r in per_row)

    caplog.clear()
    with caplog.at_level("WARNING", logger="nestfeather_advanced.compliance"):
        compliance._check_transactions("alice", list(_TICKERLESS) + [dict(_TICKERLESS[0], date="2024-03-01")])
    assert len(_skipped_summaries(caplog, "WARNING")) == 1


def test_rule_hits_logged_at_debug_not_info(monkeypatch, stubbed_env, caplog):
    txs = [
        {"date": "2024-01-05", "ticker": "ABC", "type": "buy", "shares": 10},
        {"date": "2024-01-06", "ticker": "ABC", "type": "sell", "shares": 5},
    ]

    with caplog.at_level("INFO", logger="nestfeather_advanced.compliance"):
        result = compliance._check_transactions("alice", txs)

    assert any("without approval" in w for w in result["warnings"])
    assert caplog.records == []


def test_evaluate_trades_summarises_tickerless_rows_once(monkeypatch, stubbed_env, caplog):
    monkeypatch.setattr(compliance, "_skipped_warned", {})

    with caplog.at_level("DEBUG", logger="nestfeather_advanced.compliance"):
        compliance.evaluate_trades("alice", list(_TICKERLESS))

    summaries = [r for r in caplog.records if "without ticker for" in r.getMessage()]
    assert len(summaries) == 1
    assert summaries[0].levelname == "WARNING"
    assert "skipped 2 buy/sell" in summaries[0].getMessage()


def test_check_transactions_sanitises_ticker_when_shares_valid(monkeypatch, stubbed_env, caplog):
    """CRLF in ``ticker`` is sanitised even when ``shares`` is valid.

    Complements test_check_transactions_logs_sanitised_invalid_share_count,
    which only exercises the invalid-shares warning branch. This covers the
    non-warning path: shares parse fine, but the sell still triggers the
    HOLD_DAYS_MIN/APPROVAL_REQUIRED debug logs, which must sanitise the
    attacker-controlled ticker (CWE-117 log injection).
    """
    malicious_ticker = "FAKE\r\nLOG LINE"
    txs = [
        {
            "date": "2024-01-05",
            "ticker": malicious_ticker,
            "type": "buy",
            "shares": 10,
        },
        {
            "date": "2024-01-06",
            "ticker": malicious_ticker,
            "type": "sell",
            "shares": 5,
        },
    ]

    with caplog.at_level("DEBUG"):
        result = compliance._check_transactions("alice", txs)

    assert not any("invalid share count" in r.getMessage() for r in caplog.records)

    ticker_records = [
        r for r in caplog.records if "HOLD_DAYS_MIN" in r.getMessage() or "APPROVAL_REQUIRED" in r.getMessage()
    ]
    assert ticker_records
    for record in ticker_records:
        message = record.getMessage()
        assert "\r" not in message
        assert "\n" not in message
        assert "FAKELOG LINE" in message

    # These warnings come from the hold-period/approval rules, not from the
    # invalid-share-count branch under test (which stays silent here since
    # shares parses fine) - confirms the sell was actually evaluated.
    assert any("without approval" in w for w in result["warnings"])


def test_evaluate_trades_attach_warnings_once(monkeypatch, stubbed_env):
    trades = [
        {"date": "2024-01-01", "ticker": "ABC", "type": "buy", "shares": 10},
        {"date": "2024-01-02", "ticker": "XYZ", "type": "buy", "shares": 5},
        {"date": "2024-01-15", "ticker": "ABC", "type": "sell", "shares": 5},
    ]

    evaluated = compliance.evaluate_trades("alice", trades)

    assert evaluated[0]["warnings"] == []
    assert evaluated[1]["warnings"] == []

    expected_warnings = [
        "3 trades in 2024-01 (max 2)",
        "Sold ABC after 14 days (min 30)",
        "Sold ABC without approval",
    ]
    assert evaluated[2]["warnings"] == expected_warnings

    for result, trade in zip(evaluated, trades):
        if trade is trades[2]:
            continue
        assert result.get("warnings") == []


def test_monthly_trade_limit_counts_only_buys_and_sells(monkeypatch, stubbed_env):
    cfg = UserConfig(
        hold_days_min=0,
        max_trades_per_month=20,
        approval_exempt_types=[],
        approval_exempt_tickers=["ABC"],
    )
    monkeypatch.setattr(compliance, "load_user_config", lambda owner, accounts_root=None: cfg)
    trades = [
        {"date": f"2024-01-{day:02d}", "ticker": "ABC", "type": "BUY" if day <= 7 else "SELL", "shares": 1}
        for day in range(1, 13)
    ]
    income = [
        {"date": f"2024-01-{day:02d}", "ticker": "ABC", "type": "DIVIDEND" if day % 2 else "INTEREST"}
        for day in range(13, 23)
    ]

    result = compliance._check_transactions("steve", trades + income)

    assert result["trade_counts"] == {"2024-01": 12}
    assert result["trades_this_month"] == 12
    assert not any("trades in" in w for w in result["warnings"])


def test_monthly_trade_limit_warning_format_unchanged(stubbed_env):
    txs = [{"date": f"2024-01-0{day}", "ticker": "ABC", "type": "buy", "shares": 1} for day in range(1, 4)]
    txs[0]["type"] = "PURCHASE"  # legacy BUY alias still counts
    txs.append({"date": "2024-01-09", "type": "DIVIDEND"})

    result = compliance._check_transactions("steve", txs)

    assert "3 trades in 2024-01 (max 2)" in result["warnings"]


@pytest.mark.parametrize(
    ("tx", "expected"),
    [
        ({"type": "BUY"}, True),
        ({"type": "sell"}, True),
        ({"kind": "purchase"}, True),
        ({"type": "DIVIDEND"}, False),
        ({"type": "INTEREST"}, False),
        ({"type": "TRANSFER_IN"}, False),
        ({"type": "DIVIDEND", "kind": "BUY"}, False),
        ({"type": "", "kind": "SELL"}, True),
        ({"type": "  ", "kind": "SELL"}, True),
        ({"type": None, "kind": "buy"}, True),
        ({"type": " buy "}, True),
        ({}, False),
    ],
)
def test_is_trade(tx, expected):
    assert compliance.is_trade(tx) is expected


def _hold_only_cfg(monkeypatch):
    """30-day hold, no realistic trade limit, so only hold/approval rules fire."""
    cfg = UserConfig(hold_days_min=30, max_trades_per_month=99, approval_exempt_types=[], approval_exempt_tickers=[])
    monkeypatch.setattr(compliance, "load_user_config", lambda owner, accounts_root=None: cfg)


def test_evaluate_trades_flags_second_early_sale_after_partial_sale(monkeypatch, stubbed_env):
    """nestfeather passes ``shares: None`` beside ``units``; both early sells are flagged (nestfeather#11632 case 1)."""
    _hold_only_cfg(monkeypatch)
    trades = [
        {"date": "2024-01-01", "ticker": "AAA.L", "type": "BUY", "shares": None, "units": 100},
        {"date": "2024-01-05", "ticker": "AAA.L", "type": "SELL", "shares": None, "units": 10},
        {"date": "2024-01-06", "ticker": "AAA.L", "type": "SELL", "shares": None, "units": 10},
    ]

    evaluated = compliance.evaluate_trades("alice", trades)

    assert [e["warnings"] for e in evaluated] == [
        [],
        ["Sold AAA.L after 4 days (min 30)", "Sold AAA.L without approval"],
        ["Sold AAA.L after 5 days (min 30)", "Sold AAA.L without approval"],
    ]


def test_evaluate_trades_flags_each_repeated_unapproved_sale(monkeypatch, stubbed_env):
    """The same warning text on a later row is still that row's breach (nestfeather#11632 case 2)."""
    _hold_only_cfg(monkeypatch)
    trades = [
        {"date": "2023-01-01", "ticker": "AAA.L", "type": "BUY", "units": 100},
        {"date": "2024-01-05", "ticker": "AAA.L", "type": "SELL", "units": 10},
        {"date": "2024-03-05", "ticker": "AAA.L", "type": "SELL", "units": 10},
    ]

    evaluated = compliance.evaluate_trades("alice", trades)

    assert [e["warnings"] for e in evaluated] == [
        [],
        ["Sold AAA.L without approval"],
        ["Sold AAA.L without approval"],
    ]


def test_evaluate_trades_repeated_trade_limit_month_not_reattached(monkeypatch, stubbed_env):
    """A month's limit warning raised earlier is not attached again to a later month's row."""
    trades = [
        {"date": "2024-01-01", "ticker": "ABC", "type": "BUY", "shares": 1},
        {"date": "2024-01-02", "ticker": "ABC", "type": "BUY", "shares": 1},
        {"date": "2024-01-03", "ticker": "ABC", "type": "BUY", "shares": 1},
        {"date": "2024-02-01", "ticker": "ABC", "type": "BUY", "shares": 1},
    ]

    evaluated = compliance.evaluate_trades("alice", trades)

    assert [e["warnings"] for e in evaluated] == [[], [], ["3 trades in 2024-01 (max 2)"], []]


@pytest.mark.parametrize("ticker", ["CASH.GBP", "cash.usd", "GBP.CASH", "CASH"])
def test_evaluate_trades_ignores_cash_for_hold_and_approval(monkeypatch, stubbed_env, ticker):
    """Cash is not a security (nestfeather#11632 case 3)."""
    _hold_only_cfg(monkeypatch)
    trades = [
        {"date": "2024-01-01", "ticker": ticker, "type": "BUY", "units": 12.34},
        {"date": "2024-01-02", "ticker": ticker, "type": "SELL", "units": 1.5},
    ]

    evaluated = compliance.evaluate_trades("alice", trades)

    assert [e["warnings"] for e in evaluated] == [[], []]


def test_evaluate_trades_excludes_cash_from_trade_limit(monkeypatch, stubbed_env):
    """Cash BUY/SELL rows do not use up the monthly allowance (max 2); a cash-named equity does."""
    trades = [
        {"date": "2024-01-01", "ticker": "CASH.GBP", "type": "BUY", "units": 1},
        {"date": "2024-01-02", "ticker": "cash.usd", "type": "SELL", "units": 1},
        {"date": "2024-01-03", "ticker": "ABC", "type": "BUY", "shares": 1},
        {"date": "2024-01-04", "ticker": "ABC", "type": "BUY", "shares": 1},
        {"date": "2024-01-05", "ticker": "ABC", "type": "BUY", "shares": 1},
    ]

    evaluated = compliance.evaluate_trades("alice", trades)
    result, _ = compliance._run_checks("alice", trades)

    assert [e["warnings"] for e in evaluated] == [[], [], [], [], ["3 trades in 2024-01 (max 2)"]]
    assert result["trade_counts"] == {"2024-01": 3}
    assert result["trades_this_month"] == 3

    equity = [{"date": "2024-01-0%d" % i, "ticker": "CASH.N", "type": "BUY", "shares": 1} for i in (1, 2, 3)]
    assert compliance._run_checks("alice", equity)[0]["trade_counts"] == {"2024-01": 3}


def test_cash_named_equity_is_still_checked(monkeypatch, stubbed_env):
    """``CASH.N`` is Pathward Financial, not cash."""
    _hold_only_cfg(monkeypatch)
    trades = [
        {"date": "2024-01-01", "ticker": "CASH.N", "type": "BUY", "units": 1},
        {"date": "2024-01-02", "ticker": "CASH.N", "type": "SELL", "units": 1},
    ]

    evaluated = compliance.evaluate_trades("alice", trades)

    assert evaluated[1]["warnings"] == ["Sold CASH.N after 1 days (min 30)", "Sold CASH.N without approval"]


@pytest.mark.parametrize(
    "previous,current,expected",
    [
        (["A", "B"], ["B", "A"], []),
        (["A", "B"], ["B", "C", "A"], ["C"]),
        (["A"], ["A", "A"], ["A"]),
        (["A", "A"], ["A", "B", "A"], ["B"]),
        ([], ["A", "B"], ["A", "B"]),
    ],
)
def test_new_warnings_ignores_order(previous, current, expected):
    """A warning raised before but listed in another position is not new."""
    assert compliance._new_warnings(previous, current) == expected
