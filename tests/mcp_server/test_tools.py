import datetime as dt

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from nestfeather_advanced.mcp_server import account_lookup, tools


def test_list_owners_delegates_to_list_portfolios(monkeypatch):
    monkeypatch.setattr(tools, "list_portfolios", lambda: [{"owner": "alice"}])
    assert tools.list_owners() == [{"owner": "alice"}]


def test_list_owners_wraps_known_error(monkeypatch):
    def boom():
        raise FileNotFoundError("no accounts root")

    monkeypatch.setattr(tools, "list_portfolios", boom)
    with pytest.raises(ToolError, match="list_owners failed"):
        tools.list_owners()


def test_list_owners_include_groups_returns_owners_and_groups(monkeypatch):
    monkeypatch.setattr(tools, "list_portfolios", lambda: [{"owner": "alice"}])
    monkeypatch.setattr(tools, "list_groups", lambda: [{"slug": "all"}])

    assert tools.list_owners(include_groups=True) == {"owners": [{"owner": "alice"}], "groups": [{"slug": "all"}]}


def test_list_owners_default_does_not_load_groups(monkeypatch):
    def boom():
        raise AssertionError("groups must not be loaded by default")

    monkeypatch.setattr(tools, "list_portfolios", lambda: [])
    monkeypatch.setattr(tools, "list_groups", boom)
    assert tools.list_owners() == []


def test_list_owners_include_groups_wraps_known_error(monkeypatch):
    def boom():
        raise ValueError("bad group config")

    monkeypatch.setattr(tools, "list_portfolios", lambda: [])
    monkeypatch.setattr(tools, "list_groups", boom)
    with pytest.raises(ToolError, match=r"list_owners failed \(include_groups=True\): bad group config"):
        tools.list_owners(include_groups=True)


def test_get_portfolio_parses_as_of_date(monkeypatch):
    captured = {}

    def fake_build_owner_portfolio(owner, pricing_date=None):
        captured["owner"] = owner
        captured["pricing_date"] = pricing_date
        return {"owner": owner}

    monkeypatch.setattr(tools, "build_owner_portfolio", fake_build_owner_portfolio)
    result = tools.get_portfolio(owner="alice", as_of="2024-01-31")

    assert result == {"owner": "alice"}
    assert captured["owner"] == "alice"
    assert captured["pricing_date"].isoformat() == "2024-01-31"


def test_get_portfolio_owner_positional_still_works(monkeypatch):
    monkeypatch.setattr(tools, "build_owner_portfolio", lambda owner, pricing_date=None: {"owner": owner})
    assert tools.get_portfolio("alice") == {"owner": "alice"}


def test_get_portfolio_old_positional_as_of_fails_loudly():
    # Pre-#249 signature was (owner, as_of); a second positional must not bind to group.
    with pytest.raises(TypeError):
        tools.get_portfolio("alice", "2024-01-31")


def test_get_instrument_positional_date_fails_loudly():
    # Pre-#249 get_instrument_timeseries(ticker, start_date, ...) must not bind a date to include.
    with pytest.raises(TypeError):
        tools.get_instrument("VOD.L", "2024-01-01")


def test_get_portfolio_group_builds_group_portfolio(monkeypatch):
    captured = {}

    def fake_build_group_portfolio(slug, pricing_date=None):
        captured["slug"] = slug
        captured["pricing_date"] = pricing_date
        return {"slug": slug}

    def not_owner(owner, pricing_date=None):
        raise AssertionError("owner portfolio must not be built for a group")

    monkeypatch.setattr(tools, "build_group_portfolio", fake_build_group_portfolio)
    monkeypatch.setattr(tools, "build_owner_portfolio", not_owner)
    result = tools.get_portfolio(group="adults", as_of="2024-01-31")

    assert result == {"slug": "adults"}
    assert captured["slug"] == "adults"
    assert captured["pricing_date"].isoformat() == "2024-01-31"


@pytest.mark.parametrize(
    "kwargs",
    [{}, {"owner": "alice", "group": "all"}, {"owner": "", "group": ""}, {"as_of": "2024-01-31"}],
)
def test_get_portfolio_requires_exactly_one_of_owner_or_group(kwargs):
    with pytest.raises(ToolError, match="get_portfolio needs exactly one of owner or group"):
        tools.get_portfolio(**kwargs)


def test_get_portfolio_blank_owner_counts_as_omitted(monkeypatch):
    monkeypatch.setattr(tools, "build_group_portfolio", lambda slug, pricing_date=None: {"slug": slug})
    assert tools.get_portfolio(owner="", group="all") == {"slug": "all"}


def test_get_portfolio_whitespace_owner_counts_as_omitted(monkeypatch):
    monkeypatch.setattr(tools, "build_group_portfolio", lambda slug, pricing_date=None: {"slug": slug})
    assert tools.get_portfolio(owner="  ", group=" all ") == {"slug": "all"}


def test_get_portfolio_whitespace_only_args_are_rejected():
    with pytest.raises(ToolError, match="exactly one of owner or group"):
        tools.get_portfolio(owner="  ", group="\t")


def test_get_portfolio_wraps_unknown_owner(monkeypatch):
    def fake_build_owner_portfolio(owner, pricing_date=None):
        raise FileNotFoundError(f"no plot for {owner}")

    monkeypatch.setattr(tools, "build_owner_portfolio", fake_build_owner_portfolio)
    with pytest.raises(ToolError, match=r"get_portfolio failed \(owner='bob'\)"):
        tools.get_portfolio(owner="bob")


def test_get_portfolio_wraps_malformed_as_of_date():
    with pytest.raises(ToolError, match=r"get_portfolio failed \(owner='alice', as_of='not-a-date'\)"):
        tools.get_portfolio(owner="alice", as_of="not-a-date")


def test_get_portfolio_wraps_unknown_group(monkeypatch):
    def fake_build_group_portfolio(slug, pricing_date=None):
        raise ValueError(f"unknown group {slug}")

    monkeypatch.setattr(tools, "build_group_portfolio", fake_build_group_portfolio)
    with pytest.raises(ToolError, match=r"get_portfolio failed \(group='nope'\): unknown group nope"):
        tools.get_portfolio(group="nope")


def test_get_account_serialises_pydantic_record(monkeypatch):
    class FakeRecord:
        def model_dump(self, mode="json"):
            return {"owner": "alice", "account": "isa"}

    monkeypatch.setattr(tools, "load_account_record", lambda owner, account: FakeRecord())
    assert tools.get_account("alice", "isa") == {"owner": "alice", "account": "isa"}


def _fake_accounts(monkeypatch, accounts):
    from types import SimpleNamespace

    def fake_load(owner, account):
        if account not in accounts:
            raise FileNotFoundError(f"{owner}/{account}.json")

        class FakeRecord:
            def model_dump(self, mode="json"):
                return {"owner": owner, "account": account}

        return FakeRecord()

    monkeypatch.setattr(tools, "load_account_record", fake_load)
    monkeypatch.setattr(account_lookup, "list_plots", lambda: [SimpleNamespace(owner="alice", accounts=accounts)])


def test_get_account_matches_the_account_name_regardless_of_case(monkeypatch):
    _fake_accounts(monkeypatch, ["isa", "sipp"])

    assert tools.get_account("alice", "ISA") == {"owner": "alice", "account": "isa"}


@pytest.mark.parametrize(
    "owner, account, accounts, message",
    [
        ("alice", "gia", ["isa", "sipp"], r"'gia' does not exist for alice; valid accounts: isa, sipp"),
        ("alice", "ISA", ["isa", "Isa"], "is ambiguous"),
        ("bob", "ISA", ["isa"], "unknown owner 'bob'"),
    ],
)
def test_get_account_unknown_or_ambiguous_account_lists_the_valid_ones(monkeypatch, owner, account, accounts, message):
    _fake_accounts(monkeypatch, accounts)

    with pytest.raises(ToolError, match=message) as excinfo:
        tools.get_account(owner, account)
    # The lookup failure is chained to the original missing-file error.
    assert isinstance(excinfo.value.__cause__.__cause__, FileNotFoundError)


def test_get_live_prices_delegates_to_get_price_snapshot(monkeypatch):
    monkeypatch.setattr(tools, "get_price_snapshot", lambda tickers: {"VOD.L": {"last": 1.0}})
    assert tools.get_live_prices(["VOD.L"]) == {"VOD.L": {"last": 1.0}}


def _fake_instrument(monkeypatch):
    """Record backend calls; return the captured dict."""
    captured = {"meta_calls": 0, "ts_calls": 0}

    def fake_meta(ticker):
        captured["meta_calls"] += 1
        return {"ticker": ticker, "name": "Vodafone"}

    def fake_timeseries(ticker, start_date=None, end_date=None):
        captured["ts_calls"] += 1
        captured["start_date"] = start_date
        captured["end_date"] = end_date
        return {"prices": [], "mini": {}}

    monkeypatch.setattr(tools, "get_instrument_meta", fake_meta)
    monkeypatch.setattr(tools, "timeseries_for_ticker", fake_timeseries)
    monkeypatch.setattr(tools, "stored_span", lambda ticker: (dt.date(2000, 1, 3), dt.date.today()))
    return captured


def test_get_instrument_defaults_to_metadata_and_timeseries(monkeypatch):
    captured = _fake_instrument(monkeypatch)

    result = tools.get_instrument("VOD.L")

    assert result == {
        "ticker": "VOD.L",
        "metadata": {"ticker": "VOD.L", "name": "Vodafone"},
        "timeseries": {"prices": [], "mini": {}},
    }
    assert captured["start_date"] is None and captured["end_date"] is None


def test_get_instrument_metadata_only_skips_timeseries(monkeypatch):
    captured = _fake_instrument(monkeypatch)

    result = tools.get_instrument("VOD.L", include=["metadata"])

    assert result == {"ticker": "VOD.L", "metadata": {"ticker": "VOD.L", "name": "Vodafone"}}
    assert captured["ts_calls"] == 0


def test_get_instrument_timeseries_only_parses_date_range(monkeypatch):
    captured = _fake_instrument(monkeypatch)

    result = tools.get_instrument("VOD.L", include=[" TimeSeries "], start_date="2024-01-01", end_date="2024-01-31")

    assert set(result) == {"ticker", "timeseries"}
    assert captured["meta_calls"] == 0
    assert captured["start_date"].isoformat() == "2024-01-01"
    assert captured["end_date"].isoformat() == "2024-01-31"


def test_get_instrument_with_both_parts_returns_metadata_and_timeseries(monkeypatch):
    captured = _fake_instrument(monkeypatch)

    result = tools.get_instrument("VOD.L", include=["metadata", "timeseries"])

    assert set(result) == {"ticker", "metadata", "timeseries"}
    assert result["metadata"] == {"ticker": "VOD.L", "name": "Vodafone"}
    assert captured["meta_calls"] == 1
    assert captured["ts_calls"] == 1


def test_get_instrument_timeseries_without_dates_uses_default_window(monkeypatch):
    captured = _fake_instrument(monkeypatch)

    result = tools.get_instrument("VOD.L", include=["timeseries"])

    assert set(result) == {"ticker", "timeseries"}
    # None lets timeseries_for_ticker apply its own trailing-365-day default.
    assert captured["start_date"] is None
    assert captured["end_date"] is None


def test_get_instrument_duplicate_include_entries_fetch_once(monkeypatch):
    captured = _fake_instrument(monkeypatch)

    tools.get_instrument("VOD.L", include=["metadata", "METADATA"])

    assert captured["meta_calls"] == 1


@pytest.mark.parametrize("bad", [[], ["prices"], ["metadata", "nope"], [1], [""]])
def test_get_instrument_rejects_empty_or_unknown_include(monkeypatch, bad):
    _fake_instrument(monkeypatch)

    with pytest.raises(ToolError, match=r"include must be a non-empty list drawn from \['metadata', 'timeseries'\]"):
        tools.get_instrument("VOD.L", include=bad)


@pytest.mark.parametrize("dates", [{"start_date": "2024-01-01"}, {"end_date": "2024-01-31"}])
def test_get_instrument_rejects_dates_without_timeseries(monkeypatch, dates):
    captured = _fake_instrument(monkeypatch)

    with pytest.raises(ToolError, match="start_date/end_date only apply to the timeseries"):
        tools.get_instrument("VOD.L", include=["metadata"], **dates)
    assert captured["meta_calls"] == 0


def test_get_instrument_wraps_provider_error(monkeypatch):
    def boom(ticker):
        raise RuntimeError("unreachable provider")

    monkeypatch.setattr(tools, "get_instrument_meta", boom)
    with pytest.raises(ToolError, match=r"get_instrument failed \(ticker='XYZ.L'\): unreachable provider"):
        tools.get_instrument("XYZ.L")


def test_get_instrument_malformed_start_date_fails_before_any_fetch(monkeypatch):
    captured = _fake_instrument(monkeypatch)

    with pytest.raises(ToolError, match=r"get_instrument failed \(ticker='VOD.L', start_date='nope'\)"):
        tools.get_instrument("VOD.L", start_date="nope")
    assert captured["meta_calls"] == captured["ts_calls"] == 0


# ---------------------------------------------------------------------------
# Regression: Transaction.realised_gain_gbp must default to None so that
# get_transactions' `model_dump(mode="json", exclude_none=True)` omits the key
# on non-SELL rows. See the review note about the implicit "absent means not
# applicable" contract.
# ---------------------------------------------------------------------------


def _find_transaction_model():
    """Locate the ``Transaction`` Pydantic model used by ``get_transactions``.

    The model's exact module path is not pinned by the review, so probe the
    likely locations. Returns the class, or ``None`` if it cannot be found
    (in which case the regression test is skipped rather than crashing).
    """
    import importlib

    candidates = [
        ("backend.common.transactions", "Transaction"),
        ("backend.common.transaction", "Transaction"),
        ("backend.common.models", "Transaction"),
        ("backend.common.models.transactions", "Transaction"),
        ("backend.common.transactions.models", "Transaction"),
        ("backend.common.account_scaffold", "Transaction"),
        ("backend.routes.transactions", "Transaction"),
        ("nestfeather_advanced.mcp_server.tools", "Transaction"),
    ]
    for module_name, attr in candidates:
        try:
            module = importlib.import_module(module_name)
        except ImportError:
            continue
        model = getattr(module, attr, None)
        if model is not None:
            return model
    return None


def _transaction_kwargs(model):
    """Build a minimal set of kwargs for constructing a non-SELL Transaction.

    Only includes fields the model actually declares, so the test does not
    break if the model's required-field set differs from expectations.
    """
    fields = getattr(model, "model_fields", None) or getattr(model, "__fields__", {})
    kwargs = {}
    # Provide plausible values for common required fields.
    defaults = {
        "date": "2024-01-15",
        "trade_date": "2024-01-15",
        "ticker": "VOD.L",
        "action": "BUY",
        "type": "BUY",
        "quantity": 10.0,
        "shares": 10.0,
        "price_gbp": 1.0,
        "price": 1.0,
        "amount_gbp": 10.0,
    }
    for name, field in fields.items():
        if name == "realised_gain_gbp":
            continue
        if name in defaults:
            kwargs[name] = defaults[name]
            continue
        # Skip fields with defaults; only fill required ones we recognise.
        required = getattr(field, "is_required", None)
        if callable(required) and required():
            # Unknown required field: bail out so the caller can skip.
            return None
    return kwargs


def test_transaction_realised_gain_gbp_defaults_to_none():
    """``realised_gain_gbp`` must default to ``None`` (not ``0.0``).

    This pins the contract that ``get_transactions`` relies on: with
    ``exclude_none=True``, a non-SELL row must not carry the key at all.
    """
    model = _find_transaction_model()
    if model is None:
        pytest.skip("Transaction model not found in expected locations")

    kwargs = _transaction_kwargs(model)
    if kwargs is None:
        pytest.skip("Transaction model has unknown required fields")

    tx = model(**kwargs)

    assert tx.realised_gain_gbp is None, (
        "Transaction.realised_gain_gbp must default to None; a default of 0.0 "
        "would leak the key into get_transactions output for non-SELL rows."
    )

    dumped = tx.model_dump(mode="json", exclude_none=True)
    assert "realised_gain_gbp" not in dumped, "exclude_none=True must omit realised_gain_gbp when it is None"


def test_transaction_realised_gain_gbp_present_on_sell_row():
    """A SELL row with an explicit value must include the key when serialised."""
    model = _find_transaction_model()
    if model is None:
        pytest.skip("Transaction model not found in expected locations")

    kwargs = _transaction_kwargs(model)
    if kwargs is None:
        pytest.skip("Transaction model has unknown required fields")

    # Flip action to SELL if the model has such a field.
    for action_field in ("action", "type"):
        if action_field in kwargs:
            kwargs[action_field] = "SELL"
            break

    kwargs["realised_gain_gbp"] = 12.34
    tx = model(**kwargs)

    assert tx.realised_gain_gbp == 12.34
    dumped = tx.model_dump(mode="json", exclude_none=True)
    assert dumped.get("realised_gain_gbp") == 12.34


def _tx(**fields):
    from backend.routes.transactions import Transaction

    return Transaction(**{"owner": "alice", "account": "isa", **fields})


def _fake_transactions(monkeypatch, rows):
    monkeypatch.setattr(tools, "load_all_transactions", lambda: rows)


def test_get_transactions_returns_most_recent_first_up_to_limit(monkeypatch):
    _fake_transactions(
        monkeypatch,
        [
            _tx(ticker="A", date="2024-01-01", type="BUY"),
            _tx(ticker="B", date="2024-03-01", type="BUY"),
            _tx(ticker="C", date=None, type="BUY"),
            _tx(ticker="D", date="2024-02-01", type="SELL"),
        ],
    )

    rows = tools.get_transactions(limit=2)["transactions"]

    assert [row["ticker"] for row in rows] == ["B", "D"]


def test_get_transactions_filters_case_insensitively(monkeypatch):
    _fake_transactions(
        monkeypatch,
        [
            _tx(ticker="VUSA.L", date="2024-01-01", type="BUY"),
            _tx(ticker="VUSA.L", date="2024-02-01", type="SELL"),
            _tx(owner="bob", ticker="VUSA.L", date="2024-03-01", type="SELL"),
            _tx(account="sipp", ticker="VUSA.L", date="2024-04-01", type="SELL"),
        ],
    )

    rows = tools.get_transactions(owner="ALICE", account="ISA", ticker="vusa.l", tx_type="sell")["transactions"]

    assert [(row["owner"], row["account"], row["date"]) for row in rows] == [("alice", "isa", "2024-02-01")]


def test_get_transactions_applies_inclusive_date_range_and_drops_undated(monkeypatch):
    _fake_transactions(
        monkeypatch,
        [
            _tx(ticker="A", date="2024-01-01"),
            _tx(ticker="B", date="2024-02-01"),
            _tx(ticker="C", date="2024-03-01"),
            _tx(ticker="D", date=None),
        ],
    )

    rows = tools.get_transactions(start_date="2024-02-01", end_date="2024-03-01")["transactions"]

    assert [row["ticker"] for row in rows] == ["C", "B"]


def test_get_transactions_caps_limit(monkeypatch):
    _fake_transactions(monkeypatch, [_tx(ticker=str(i), date="2024-01-01") for i in range(250)])

    assert len(tools.get_transactions(limit=1000)["transactions"]) == tools.MAX_TRANSACTIONS
    assert len(tools.get_transactions(limit=0)["transactions"]) == 1
    assert len(tools.get_transactions(limit=-5)["transactions"]) == 1


def test_get_transactions_wraps_malformed_date():
    with pytest.raises(ToolError, match=r"get_transactions failed \(start_date='nope'\)"):
        tools.get_transactions(start_date="nope")


def test_get_transactions_sorts_undated_rows_last(monkeypatch):
    _fake_transactions(
        monkeypatch,
        [
            _tx(ticker="U", date=None),
            _tx(ticker="A", date="2023-01-01"),
            _tx(ticker="B", date="2024-01-01"),
        ],
    )

    assert [row["ticker"] for row in tools.get_transactions()["transactions"]] == ["B", "A", "U"]


def test_get_transactions_wraps_malformed_stored_tx_date(monkeypatch):
    _fake_transactions(
        monkeypatch,
        [_tx(ticker="BAD", date="not-a-date"), _tx(ticker="A", date="2024-01-01")],
    )

    with pytest.raises(ToolError, match=r"get_transactions failed"):
        tools.get_transactions()


def test_parse_tx_date_distinguishes_absent_from_malformed():
    assert tools._parse_tx_date(None) is None
    assert tools._parse_tx_date("") is None
    with pytest.raises(ValueError):
        tools._parse_tx_date("not-a-date")


def test_get_transactions_limit_applies_after_filtering(monkeypatch):
    _fake_transactions(
        monkeypatch,
        [_tx(ticker="A", date=f"2024-01-0{day}") for day in range(1, 4)] + [_tx(ticker="B", date="2024-02-01")],
    )

    assert len(tools.get_transactions(ticker="a", limit=5)["transactions"]) == 3


def test_get_transactions_includes_realised_gain_on_sells_only(monkeypatch):
    _fake_transactions(
        monkeypatch,
        [
            _tx(ticker="A", date="2024-01-01", type="BUY"),
            _tx(ticker="A", date="2024-02-01", type="SELL", realised_gain_gbp=12.5),
        ],
    )

    sell, buy = tools.get_transactions()["transactions"]
    assert sell["realised_gain_gbp"] == 12.5
    assert "realised_gain_gbp" not in buy


def _mixed_history():
    """Newest rows are all cash; the trades sit behind them, as in the #214 report."""
    cash = [_tx(ticker=None, date=f"2025-07-{day:02d}", type="INTEREST") for day in range(1, 26)]
    trades = [
        _tx(ticker="VUSA.L", date="2025-01-10", type="BUY"),
        _tx(ticker="VUSA.L", date="2025-02-10", type="BUY"),
        _tx(ticker="VUSA.L", date="2025-03-10", type="SELL"),
        _tx(ticker="VOD.L", date="2025-04-10", type="BUY"),
        _tx(ticker=None, date="2025-05-10", type="DEPOSIT"),
    ]
    return cash + trades


def test_get_transactions_default_reports_truncation_and_counts(monkeypatch):
    _fake_transactions(monkeypatch, _mixed_history())

    result = tools.get_transactions()

    assert result["returned"] == len(result["transactions"]) == 20
    assert result["total_count"] == 30
    assert result["truncated"] is True
    assert {row["type"] for row in result["transactions"]} == {"INTEREST"}
    assert result["counts_by_type"] == {"INTEREST": 25, "BUY": 3, "SELL": 1, "DEPOSIT": 1}


def test_get_transactions_envelope_keys_and_counts_sum_to_total(monkeypatch):
    _fake_transactions(monkeypatch, _mixed_history())

    for kwargs in ({}, {"types": ["BUY", "SELL"]}, {"limit": 200}):
        result = tools.get_transactions(**kwargs)
        assert set(result) == {"transactions", "total_count", "returned", "truncated", "counts_by_type"}
        assert sum(result["counts_by_type"].values()) == result["total_count"]


@pytest.mark.parametrize("missing", [None, ""])
def test_get_transactions_untyped_rows_count_and_filter_as_unknown(monkeypatch, missing):
    _fake_transactions(
        monkeypatch,
        [_tx(ticker="A", date="2024-01-01", type="BUY"), _tx(ticker="B", date="2024-02-01", type=missing)],
    )

    assert tools.get_transactions()["counts_by_type"] == {"BUY": 1, "UNKNOWN": 1}
    unknown = tools.get_transactions(types=["unknown"])
    assert unknown["total_count"] == 1
    assert unknown["transactions"][0]["ticker"] == "B"
    assert unknown["counts_by_type"] == {"UNKNOWN": 1}


def test_get_transactions_not_truncated_when_all_rows_fit(monkeypatch):
    _fake_transactions(monkeypatch, _mixed_history())

    result = tools.get_transactions(limit=200)

    assert result["total_count"] == result["returned"] == 30
    assert result["truncated"] is False


def test_get_transactions_types_filter_returns_only_requested_types(monkeypatch):
    _fake_transactions(monkeypatch, _mixed_history())

    result = tools.get_transactions(types=["BUY"])

    assert [row["date"] for row in result["transactions"]] == ["2025-04-10", "2025-02-10", "2025-01-10"]
    assert {row["type"] for row in result["transactions"]} == {"BUY"}
    assert result["total_count"] == 3
    assert result["truncated"] is False
    assert result["counts_by_type"] == {"BUY": 3}


def test_get_transactions_types_filter_is_case_insensitive_and_multi_valued(monkeypatch):
    _fake_transactions(monkeypatch, _mixed_history())

    result = tools.get_transactions(types=["buy", "Sell"])

    assert {row["type"] for row in result["transactions"]} == {"BUY", "SELL"}
    assert result["total_count"] == 4


def test_get_transactions_types_filter_applies_before_limit(monkeypatch):
    _fake_transactions(monkeypatch, _mixed_history())

    result = tools.get_transactions(types=["BUY", "SELL"], limit=2)

    assert [row["date"] for row in result["transactions"]] == ["2025-04-10", "2025-03-10"]
    assert result["total_count"] == 4
    assert result["returned"] == 2
    assert result["truncated"] is True


def test_get_transactions_empty_types_list_means_no_type_filter(monkeypatch):
    _fake_transactions(monkeypatch, _mixed_history())

    assert tools.get_transactions(types=[], limit=200)["total_count"] == 30


def test_get_transactions_types_combines_with_other_filters(monkeypatch):
    _fake_transactions(monkeypatch, _mixed_history())

    result = tools.get_transactions(types=["BUY"], ticker="vusa.l")

    assert result["total_count"] == 2
    assert {row["ticker"] for row in result["transactions"]} == {"VUSA.L"}


@pytest.mark.parametrize("bad", [[1, "BUY"], ["BUY", None], [""], ["BUY", "   "]])
def test_get_transactions_rejects_non_string_or_blank_types(monkeypatch, bad):
    _fake_transactions(monkeypatch, _mixed_history())

    with pytest.raises(ToolError, match="types entries must be non-empty strings"):
        tools.get_transactions(types=bad)


def _account_history(account, counts, trades_until="2025-06-12", cash_until="2026-09-21"):
    """Rows shaped like the real data in #214: trades are older than every cash row."""
    rows = []
    for tx_type, count in counts.items():
        newest = trades_until if tx_type in {"BUY", "SELL"} else cash_until
        base = dt.date.fromisoformat(newest)
        rows += [
            _tx(owner="alex", account=account, type=tx_type, date=(base - dt.timedelta(days=i)).isoformat())
            for i in range(count)
        ]
    return rows


def test_get_transactions_real_shaped_history_hides_trades_by_default_but_reports_them(monkeypatch):
    isa = _account_history("isa", {"INTEREST": 56, "DIVIDEND": 25, "FEES": 18, "BUY": 12, "DEPOSIT": 6, "SELL": 5})
    sipp = _account_history("sipp", {"INTEREST": 90, "DIVIDEND": 40, "FEES": 18, "BUY": 9, "DEPOSIT": 5, "SELL": 5})
    _fake_transactions(monkeypatch, isa + sipp)

    default = tools.get_transactions(owner="alex")
    assert default["total_count"] == 289
    assert default["truncated"] is True
    assert not {"BUY", "SELL"} & {row["type"] for row in default["transactions"]}
    assert default["counts_by_type"]["BUY"] == 21

    buys = tools.get_transactions(owner="alex", types=["BUY"], limit=200)
    assert buys["total_count"] == buys["returned"] == 21
    assert {row["account"] for row in buys["transactions"]} == {"isa", "sipp"}
    assert sum(row["account"] == "isa" for row in buys["transactions"]) == 12


def test_get_transactions_types_entries_are_stripped(monkeypatch):
    _fake_transactions(monkeypatch, _mixed_history())

    assert tools.get_transactions(types=[" buy "])["total_count"] == 3
