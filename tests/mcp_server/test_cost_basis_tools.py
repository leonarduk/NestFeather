"""get_cost_basis (#217), run through nestfeather's real portfolio builder on invented account files.

Only price lookups are stubbed (there is no price cache in the test data root): the
holding loading, transaction-pool filling, cost basis choice and source tagging are
nestfeather's own code, so each test also pins that the tool reports what get_portfolio shows.
"""

import datetime as dt
import json
import logging

import anyio
import pytest
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from backend.common import accounts_store, holding_utils
from backend.common.accounts_store import LocalAccountsStore
from backend.common.portfolio import build_owner_portfolio
from backend.config import config
from nestfeather_advanced.mcp_server import cost_basis_tools
from nestfeather_advanced.mcp_server.cost_basis_tools import get_cost_basis, recompute_cost_basis

ACQUIRED = "2024-01-02"


@pytest.fixture
def prices(monkeypatch):
    """Current prices by ticker symbol, and acquisition closes by (symbol, date); empty means unpriced."""
    current: dict = {}
    closes: dict = {}

    def dated(ticker, exchange, day, field="Close_gbp"):
        px = current.get(ticker)
        return (px, "test", day) if px is not None else (None, None, None)

    def undated(ticker, exchange, day, field="Close_gbp"):
        return current.get(ticker), ("test" if ticker in current else None)

    monkeypatch.setattr(holding_utils, "_get_dated_price_for_date_scaled", dated)
    monkeypatch.setattr(holding_utils, "_get_price_for_date_scaled", undated)
    monkeypatch.setattr(
        holding_utils, "_derived_cost_basis_close_px", lambda t, ex, acq, cache: closes.get((t, acq.isoformat()))
    )
    return current, closes


@pytest.fixture
def account(monkeypatch, tmp_path):
    """Writes steve's ISA (holdings, transactions) to a temp accounts root the backend reads."""
    root = tmp_path / "accounts"
    (root / "steve").mkdir(parents=True)
    (root / "steve" / "person.json").write_text(json.dumps({"owner": "steve", "viewers": []}))
    monkeypatch.setattr(config, "accounts_root", root)

    def write(holdings, transactions=()):
        doc = {"owner": "steve", "account_type": "ISA", "currency": "GBP", "holdings": list(holdings)}
        (root / "steve" / "isa.json").write_text(json.dumps(doc))
        tx = {"owner": "steve", "account": "isa", "transactions": list(transactions)}
        (root / "steve" / "isa_transactions.json").write_text(json.dumps(tx))
        return root

    return write


def _shown(root, ticker):
    """The holding as get_portfolio shows it."""
    portfolio = build_owner_portfolio("steve", root)
    return next(h for a in portfolio["accounts"] for h in a["holdings"] if h["ticker"] == ticker)


def _agrees_with_portfolio(result, root):
    shown = _shown(root, result["ticker"])
    booked = shown.get("cost_basis_gbp") or 0
    assert result["cost_basis_source"] == shown["cost_basis_source"]
    assert result["cost_basis_gbp"] == round(booked if booked > 0 else shown["effective_cost_basis_gbp"], 2)
    assert result["gain_gbp"] == shown["gain_gbp"]
    assert result["trace"]["consistent"] is True, result["steps"]


# ─────── one test per source ───────


def test_book(account, prices):
    current, _ = prices
    current["AAA"] = 12.0
    root = account([{"ticker": "AAA.L", "units": 10, "cost_basis_gbp": 100, "acquired_date": ACQUIRED}])

    result = get_cost_basis("steve", "isa", "AAA.L")

    assert result["cost_basis_source"] == "book"
    assert result["cost_basis_gbp"] == 100.0
    assert result["cost_per_unit_gbp"] == 10.0
    assert result["cost_reliable"] is True
    assert result["gain_gbp"] == 20.0
    assert result["trace"]["book"] == {
        "used": True,
        "booked_cost_gbp": 100.0,
        "scaling_override": None,
        "choice": "unscaled",
    }
    assert result["trace"]["stored"]["cost_basis_gbp"] == 100
    assert "booked cost of £100.00" in result["steps"][0]
    _agrees_with_portfolio(result, root)


def test_book_from_a_fully_priced_transaction_pool(account, prices):
    current, _ = prices
    current["AAA"] = 12.0
    root = account(
        [{"ticker": "AAA.L", "units": 10, "cost_basis_gbp": 0}],
        [
            {"date": "2024-01-02", "type": "BUY", "ticker": "AAA.L", "units": 6, "price_gbp": 9.0},
            {"date": "2024-02-02", "type": "BUY", "ticker": "AAA.L", "units": 4, "price_gbp": 11.5},
        ],
    )

    result = get_cost_basis("steve", "isa", "AAA.L")

    assert result["cost_basis_source"] == "book"
    assert result["cost_basis_gbp"] == 100.0
    tx = result["trace"]["transactions"]
    assert tx["applied"] == "cost"
    assert tx["pool"]["cost_gbp"] == 100.0 and tx["pool"]["units"] == 10
    assert [r["date"] for r in tx["rows"]] == ["2024-01-02", "2024-02-02"]
    assert "transaction pool cost £100.00" in result["steps"][0]
    _agrees_with_portfolio(result, root)


def test_transactions_are_found_by_file_name_not_account_type(account, prices, tmp_path):
    current, _ = prices
    current["AAA"] = 12.0
    root = account([{"ticker": "AAA.L", "units": 10, "cost_basis_gbp": 0}])
    # The document names the account differently from its file (isa_transactions.json).
    doc = {
        "owner": "steve",
        "account_type": "Stocks ISA",
        "transactions": [
            {"date": "2024-01-02", "type": "BUY", "ticker": "AAA.L", "units": 10, "price_gbp": 10.0},
            {"date": "2024-01-03", "type": "DIVIDEND", "amount_minor": 500},
            {"date": "2024-01-04", "type": "BUY", "ticker": "ZZZ.L", "units": 1, "price_gbp": 1.0},
        ],
    }
    (root / "steve" / "isa_transactions.json").write_text(json.dumps(doc))

    result = get_cost_basis("steve", "isa", "AAA.L")

    tx = result["trace"]["transactions"]
    assert tx["applied"] == "cost"
    assert tx["rows"] == [{"date": "2024-01-02", "type": "BUY", "ticker": "AAA.L", "units": 10.0, "price_gbp": 10.0}]
    assert tx["pool"]["cost_gbp"] == 100.0
    _agrees_with_portfolio(result, root)


def test_transactions_under_a_name_the_lookup_does_not_match_leave_the_trace_empty(account, prices):
    # A legacy aggregate file is not an account's <stem>_transactions.json: neither this trace nor
    # fill_missing_costs reads it, so the holding has no pool cost and the trace says so instead of guessing.
    current, _ = prices
    current["AAA"] = 12.0
    root = account([{"ticker": "AAA.L", "units": 10, "cost_basis_gbp": 0}])
    (root / "steve" / "isa_transactions.json").rename(root / "steve" / "transactions.json")

    result = get_cost_basis("steve", "isa", "AAA.L")

    assert result["cost_basis_source"] != "book"
    assert result["trace"]["transactions"] == {"applied": None, "pool": None, "rows": []}
    assert "no booked cost and no transactions for this instrument" in result["steps"][0]
    _agrees_with_portfolio(result, root)


def _ambiguity_warnings(caplog):
    return [r for r in caplog.records if "Several transactions files match" in r.getMessage()]


@pytest.mark.parametrize(
    "files, chosen",
    [
        (["isa", "ISA"], "isa"),  # an exact match wins
        (["Isa", "ISA"], "ISA"),  # else the first in sorted order
    ],
)
def test_several_case_variants_of_the_transactions_file_are_logged(account, prices, caplog, files, chosen):
    root = account([{"ticker": "AAA.L", "units": 10, "cost_basis_gbp": 0}])
    (root / "steve" / "isa_transactions.json").unlink()
    for name in files:
        (root / "steve" / f"{name}_transactions.json").write_text(json.dumps({"transactions": [{"marker": name}]}))

    with caplog.at_level(logging.WARNING, logger="nestfeather_advanced.mcp_server.cost_basis_tools"):
        name, doc = cost_basis_tools.transactions_document(
            accounts_store.resolve_store_without_request(), "steve", "isa"
        )

    assert name == chosen
    assert doc == {"transactions": [{"marker": chosen}]}
    (record,) = _ambiguity_warnings(caplog)
    assert record.levelno == logging.WARNING
    assert "steve/isa" in record.getMessage()
    assert all(f"{n}_transactions.json" in record.getMessage() for n in files)


def test_a_single_transactions_file_is_not_logged(account, prices, caplog):
    root = account([{"ticker": "AAA.L", "units": 10, "cost_basis_gbp": 0}])
    (root / "steve" / "isa_transactions.json").rename(root / "steve" / "ISA_transactions.json")

    with caplog.at_level(logging.WARNING, logger="nestfeather_advanced.mcp_server.cost_basis_tools"):
        name, _ = cost_basis_tools.transactions_document(accounts_store.resolve_store_without_request(), "steve", "isa")

    assert name == "ISA"
    assert _ambiguity_warnings(caplog) == []


def test_the_pool_summary_has_the_same_keys_with_or_without_a_position():
    empty = cost_basis_tools._pool_summary([])
    held = cost_basis_tools._pool_summary(
        [{"date": "2023-05-01", "type": "TRANSFER_IN", "ticker": "BBB.L", "units": 5}]
    )

    assert empty == {"units": 0.0, "cost_gbp": None, "unknown_cost_units": 0.0, "unknown_cost_since": None}
    assert set(held) == set(empty)


def test_book_scaled_by_a_pence_override(account, prices, monkeypatch):
    current, _ = prices
    current["PNC"] = 1.0  # £1.00 a unit, 100 units = £100
    # Stored as 10000 (pence read as pounds); the 0.01 override's figure is nearer the value.
    monkeypatch.setattr(holding_utils, "get_scaling_override", lambda t, ex, req: 0.01 if t == "PNC" else 1.0)
    root = account([{"ticker": "PNC.L", "units": 100, "cost_basis_gbp": 10000, "acquired_date": ACQUIRED}])

    result = get_cost_basis("steve", "isa", "PNC.L")

    assert result["cost_basis_gbp"] == 100.0
    assert result["trace"]["book"]["choice"] == "scaled"
    assert result["trace"]["book"]["scaling_override"] == 0.01
    assert any("scaling override of 0.01" in s for s in result["steps"])
    _agrees_with_portfolio(result, root)


def test_book_suspect(account, prices):
    current, _ = prices
    current["AAA"] = 1.0
    # £100 a unit booked against a £1 price: over 20x out of band.
    root = account([{"ticker": "AAA.L", "units": 10, "cost_basis_gbp": 1000, "acquired_date": ACQUIRED}])

    result = get_cost_basis("steve", "isa", "AAA.L")

    assert result["cost_basis_source"] == "book_suspect"
    assert result["cost_reliable"] is False
    assert result["gain_gbp"] is None
    assert result["trace"]["warning"] == holding_utils.BOOK_COST_OUT_OF_BAND_WARNING
    assert any("flagged suspect" in s for s in result["steps"])
    _agrees_with_portfolio(result, root)


def test_derived_from_the_acquisition_close(account, prices):
    current, closes = prices
    current["BBB"] = 3.0
    closes[("BBB", ACQUIRED)] = 2.5
    root = account([{"ticker": "BBB.L", "units": 4, "cost_basis_gbp": 0, "acquired_date": ACQUIRED}])

    result = get_cost_basis("steve", "isa", "BBB.L")

    assert result["cost_basis_source"] == "derived"
    assert result["cost_basis_gbp"] == 10.0
    assert result["cost_reliable"] is True
    assert result["trace"]["book"] == {"used": False, "reason": "no booked cost"}
    assert result["trace"]["derivation"] == {
        "acquired_date": ACQUIRED,
        "units": 4.0,
        "method": "acquisition_close",
        "close_px_gbp": 2.5,
    }
    assert any("4 units x £2.5000" in s for s in result["steps"])
    _agrees_with_portfolio(result, root)


def test_derived_dated_from_an_unknown_cost_transfer_in(account, prices):
    current, closes = prices
    current["BBB"] = 3.0
    closes[("BBB", "2023-05-01")] = 2.0
    root = account(
        [{"ticker": "BBB.L", "units": 5, "cost_basis_gbp": 0}],
        [{"date": "2023-05-01", "type": "TRANSFER_IN", "ticker": "BBB.L", "units": 5}],
    )

    result = get_cost_basis("steve", "isa", "BBB.L")

    assert result["cost_basis_source"] == "derived"
    assert result["cost_basis_gbp"] == 10.0
    assert result["trace"]["transactions"]["applied"] == "acquired_date"
    assert result["trace"]["transactions"]["pool"]["unknown_cost_since"] == "2023-05-01"
    assert result["trace"]["derivation"]["acquired_date"] == "2023-05-01"
    _agrees_with_portfolio(result, root)


def test_derived_with_nothing_to_derive_from(account, prices):
    root = account([{"ticker": "CCC.L", "units": 5, "cost_basis_gbp": 0}])

    result = get_cost_basis("steve", "isa", "CCC.L")

    assert result["cost_basis_source"] == "derived"
    assert result["cost_basis_gbp"] == 0.0
    assert result["cost_reliable"] is False
    assert result["trace"]["derivation"]["method"] == "none"
    _agrees_with_portfolio(result, root)


def test_unknown_when_only_the_current_price_is_left(account, prices):
    current, _ = prices
    current["CCC"] = 7.0
    root = account([{"ticker": "CCC.L", "units": 5, "cost_basis_gbp": 0}])

    result = get_cost_basis("steve", "isa", "CCC.L")

    assert result["cost_basis_source"] == "unknown"
    assert result["cost_basis_gbp"] == 35.0
    assert result["cost_reliable"] is False
    assert result["gain_gbp"] is None
    assert result["trace"]["derivation"]["method"] == "current_price"
    assert "Guessed" in result["steps"][-1]
    _agrees_with_portfolio(result, root)


def test_estimate(account, prices):
    current, _ = prices
    current["AAA"] = 12.0
    root = account(
        [
            {
                "ticker": "AAA.L",
                "units": 10,
                "cost_basis_gbp": 110,
                "cost_basis_source": "estimate",
                "cost_basis_estimate_date": "2025-03-03",
            }
        ]
    )

    result = get_cost_basis("steve", "isa", "AAA.L")

    assert result["cost_basis_source"] == "estimate"
    assert result["cost_reliable"] is True
    assert result["steps"][0].startswith("The account file has an estimated cost of £110.00")
    assert any("2025-03-03" in s for s in result["steps"])
    _agrees_with_portfolio(result, root)


def test_cash(account, prices):
    root = account([{"ticker": "CASH.GBP", "units": 50, "cost_basis_gbp": 0.5}])

    result = get_cost_basis("steve", "isa", "CASH.GBP")

    assert result["cost_basis_source"] == "cash"
    assert result["cost_basis_gbp"] == 50.0
    assert result["trace"]["book"] == {"used": False, "reason": "cash"}
    assert "stored cost is ignored" in result["steps"][0]
    _agrees_with_portfolio(result, root)


def test_none(account, prices):
    root = account([{"ticker": "DDD.L", "units": 0}])

    result = get_cost_basis("steve", "isa", "DDD.L")

    assert result["cost_basis_source"] == "none"
    assert result["cost_basis_gbp"] == 0.0
    assert result["cost_per_unit_gbp"] is None
    assert result["steps"] == ["No units held, so there is no cost basis."]
    _agrees_with_portfolio(result, root)


def test_every_source_is_covered():
    tested = {"book", "book_suspect", "estimate", "derived", "unknown", "cash", "none"}
    assert set(cost_basis_tools.COST_BASIS_SOURCES) == tested


# ─────── lookups ───────


def test_account_and_ticker_match_loosely(account, prices):
    current, _ = prices
    current["BP"] = 5.0
    account([{"ticker": "BP.L", "units": 1, "cost_basis_gbp": 4, "acquired_date": ACQUIRED}])

    result = get_cost_basis("steve", "ISA", "bp.")

    assert (result["account"], result["ticker"]) == ("isa", "BP.L")


def test_unknown_owner(account, prices):
    account([])
    with pytest.raises(ToolError, match="unknown owner 'nobody'; list_owners"):
        get_cost_basis("nobody", "isa", "AAA.L")


def test_unknown_account(account, prices):
    account([])
    with pytest.raises(ToolError, match="unknown account 'gia' for owner 'steve'; valid accounts: isa"):
        get_cost_basis("steve", "gia", "AAA.L")


def test_unknown_ticker(account, prices):
    account([{"ticker": "AAA.L", "units": 1, "cost_basis_gbp": 1}])
    with pytest.raises(ToolError, match=r"steve/isa holds no 'ZZZ.L'; held tickers: AAA.L"):
        get_cost_basis("steve", "isa", "ZZZ.L")


@pytest.mark.parametrize("args", [("", "isa", "AAA.L"), ("steve", " ", "AAA.L"), ("steve", "isa", None)])
def test_blank_arguments(args):
    with pytest.raises(ToolError, match="is required"):
        get_cost_basis(*args)


# ─────── consistency and the backend hook ───────


def test_a_trace_that_disagrees_with_the_shown_value_says_so(account, prices, monkeypatch):
    current, closes = prices
    current["BBB"] = 3.0
    closes[("BBB", ACQUIRED)] = 2.5
    account([{"ticker": "BBB.L", "units": 4, "cost_basis_gbp": 0, "acquired_date": ACQUIRED}])
    real = holding_utils.get_effective_cost_basis_gbp
    # The backend changes how it derives cost; the replayed trace no longer matches.
    monkeypatch.setattr(holding_utils, "get_effective_cost_basis_gbp", lambda h, c, price_hint=None: real(h, c) + 1)

    result = get_cost_basis("steve", "isa", "BBB.L")

    assert result["cost_basis_gbp"] == 11.0  # the value is still the portfolio's
    assert result["trace"]["consistent"] is False
    assert result["steps"][-1].startswith("WARNING: replaying the derivation gives 10.0")


def test_backend_steps_are_used_when_nestfeather_reports_them(account, prices, monkeypatch):
    current, closes = prices
    current["BBB"] = 3.0
    closes[("BBB", ACQUIRED)] = 2.5
    account([{"ticker": "BBB.L", "units": 4, "cost_basis_gbp": 0, "acquired_date": ACQUIRED}])
    real = holding_utils.get_effective_cost_basis_gbp
    seen = []

    def with_trace(h, cache, price_hint=None, trace=None):
        if trace is not None:
            trace.append({"step": "acquisition_close", "close_px": 2.5})
            seen.append(h["acquired_date"])
        return real(h, cache, price_hint=price_hint)

    monkeypatch.setattr(holding_utils, "get_effective_cost_basis_gbp", with_trace)

    result = get_cost_basis("steve", "isa", "BBB.L")

    assert result["trace"]["basis"] == "backend"
    assert result["trace"]["backend_steps"] == [{"step": "acquisition_close", "close_px": 2.5}]
    assert seen == [ACQUIRED]


def test_nestfeathers_own_steps_are_returned(account, prices):
    """Against the real backend hook (leonarduk/NestFeather#11800), not a stand-in."""
    current, closes = prices
    current["BBB"] = 3.0
    closes[("BBB", ACQUIRED)] = 2.5
    account([{"ticker": "BBB.L", "units": 4, "cost_basis_gbp": 0, "acquired_date": ACQUIRED}])

    trace = get_cost_basis("steve", "isa", "BBB.L")["trace"]

    assert trace["basis"] == "backend" and trace["consistent"] is True
    assert [s["step"] for s in trace["backend_steps"]] == ["instrument", "acquisition_close", "derived"]
    assert trace["backend_steps"][-1]["method"] == "acquisition_close"
    assert trace["backend_steps"][-1]["cost_basis_gbp"] == 10.0


def test_backend_steps_that_disagree_with_the_shown_value_say_so(account, prices, monkeypatch):
    account([{"ticker": "AAA.L", "units": 1, "cost_basis_gbp": 1}])
    real = holding_utils.get_effective_cost_basis_gbp

    def drifted(h, cache, price_hint=None, trace=None):
        if trace is not None:
            trace.append({"step": "booked", "cost_basis_gbp": 99.0})
            trace.append({"step": "note", "cost_basis_gbp": 1.0})  # not a terminal step: ignored
        return real(h, cache, price_hint=price_hint)

    monkeypatch.setattr(holding_utils, "get_effective_cost_basis_gbp", drifted)

    result = get_cost_basis("steve", "isa", "AAA.L")

    assert result["cost_basis_gbp"] == 1.0  # the value is still the portfolio's
    assert result["trace"]["basis"] == "backend" and result["trace"]["consistent"] is False
    # The replay agrees (1.0), so this warning can only come from the backend check.
    assert result["steps"][-1].startswith("WARNING: the backend's own result gives 99.0")
    assert not any(s.startswith("WARNING: replaying") for s in result["steps"])


def test_backend_steps_with_no_final_figure_fail_closed(account, prices, monkeypatch):
    account([{"ticker": "AAA.L", "units": 1, "cost_basis_gbp": 1}])
    real = holding_utils.get_effective_cost_basis_gbp

    def renamed(h, cache, price_hint=None, trace=None):
        if trace is not None:
            trace.append({"step": "final_cost", "cost_basis_gbp": 1.0})  # a step name this tool doesn't know
        return real(h, cache, price_hint=price_hint)

    monkeypatch.setattr(holding_utils, "get_effective_cost_basis_gbp", renamed)

    result = get_cost_basis("steve", "isa", "AAA.L")

    assert result["trace"]["consistent"] is False
    assert result["steps"][-1].startswith("WARNING: the backend's own result gives None")


def test_without_the_hook_the_trace_is_replayed(account, prices, monkeypatch):
    """An nestfeather from before #11800: no ``trace`` keyword, so the replay is all there is."""
    account([{"ticker": "AAA.L", "units": 1, "cost_basis_gbp": 1}])
    real = holding_utils.get_effective_cost_basis_gbp

    def without_trace(h, cache, price_hint=None):
        return real(h, cache, price_hint=price_hint)

    monkeypatch.setattr(holding_utils, "get_effective_cost_basis_gbp", without_trace)

    trace = get_cost_basis("steve", "isa", "AAA.L")["trace"]
    assert trace["basis"] == "replayed" and "backend_steps" not in trace


# ─────── registration ───────


async def _tool_names(server):
    return {t.name for t in await server.list_tools()}


def test_registered_on_its_own_server_and_the_main_one():
    from nestfeather_advanced.mcp_server import tools

    server = MCPServer("t")
    cost_basis_tools.register_cost_basis_tools(server)

    assert anyio.run(_tool_names, server) == {"get_cost_basis", "recompute_cost_basis"}
    assert "get_cost_basis" in anyio.run(_tool_names, tools.mcp)


def test_dates_are_iso(account, prices):
    account([{"ticker": "AAA.L", "units": 1, "cost_basis_gbp": 1}])
    dt.date.fromisoformat(get_cost_basis("steve", "isa", "AAA.L")["as_of"])


# ─────── recompute_cost_basis (#218) ───────

STALE = [{"ticker": "AAA.L", "units": 10, "cost_basis_gbp": 0}, {"ticker": "KEEP.L", "units": 1, "cost_basis_gbp": 5}]
BUYS = [
    {"date": "2024-01-02", "type": "BUY", "ticker": "AAA.L", "units": 6, "price_gbp": 9.0},
    {"date": "2024-02-02", "type": "BUY", "ticker": "AAA.L", "units": 4, "price_gbp": 11.5},
]


@pytest.fixture
def audit_dir(monkeypatch, tmp_path):
    path = tmp_path / "audit"
    monkeypatch.setattr(config, "audit_dir", path, raising=False)
    return path


def _audit_entries(path):
    return [json.loads(line) for line in (path / "data_quality_audit.jsonl").read_text().splitlines()]


def _stored(root):
    return json.loads((root / "steve" / "isa.json").read_text())


def test_recompute_writes_the_rebuilt_cost_and_reports_the_change(account, prices, audit_dir):
    current, _ = prices
    current["AAA"] = 12.0
    current["KEEP"] = 6.0
    root = account(STALE, BUYS)
    # The holdings file says AAA has no cost; reading it fills the pool cost in memory only,
    # so pretend it was saved with a wrong cost to see the rebuild fix it.
    doc = _stored(root)
    doc["holdings"][0]["cost_basis_gbp"] = 1.0
    (root / "steve" / "isa.json").write_text(json.dumps(doc))

    result = recompute_cost_basis("steve", "ISA", confirm=True)

    assert result["written"] is True
    assert result["account"] == "isa"
    assert result["changes"] == [
        {
            "ticker": "AAA.L",
            "before": {
                "units": 10.0,
                "cost_basis_gbp": 1.0,
                "cost_basis_source": "book_suspect",
                "stored_cost_basis_gbp": 1.0,
            },
            "after": {
                "units": 10.0,
                "cost_basis_gbp": 100.0,
                "cost_basis_source": "book",
                "stored_cost_basis_gbp": 100.0,
            },
        }
    ]
    assert result["unchanged"] == 1
    saved = {h["ticker"]: h for h in _stored(root)["holdings"]}
    assert saved["AAA.L"]["cost_basis_gbp"] == 100.0
    assert saved["KEEP.L"]["cost_basis_gbp"] == 5  # no transactions: carried forward untouched
    assert get_cost_basis("steve", "isa", "AAA.L")["cost_basis_gbp"] == 100.0

    assert result["audit"]["recorded"] is True
    (entry,) = _audit_entries(audit_dir)
    assert entry["id"] == result["audit"]["id"]
    assert entry["action"] == "recompute_cost_basis"
    assert entry["entity"] == {"owner": "steve", "account": "isa"}
    assert entry["actor"] == "mcp"
    assert entry["before"]["holdings"][0]["cost_basis_gbp"] == 1.0
    assert entry["after"]["holdings"][0]["cost_basis_gbp"] == 100.0
    assert entry["extra"]["written"] is True and entry["extra"]["changes"] == result["changes"]


def test_a_cost_already_filled_in_memory_still_shows_the_stored_change(account, prices, audit_dir):
    # Stored cost 0, transactions price every unit: get_portfolio already shows the pool cost (filled in
    # memory), so only the file changes. The diff must still report it, matching written=True.
    prices[0]["AAA"] = 12.0
    root = account([{"ticker": "AAA.L", "units": 10, "cost_basis_gbp": 0}], BUYS)

    result = recompute_cost_basis("steve", "isa", confirm=True)

    assert result["written"] is True
    assert result["changes"] == [
        {
            "ticker": "AAA.L",
            "before": {
                "units": 10.0,
                "cost_basis_gbp": 100.0,
                "cost_basis_source": "book",
                "stored_cost_basis_gbp": 0.0,
            },
            "after": {
                "units": 10.0,
                "cost_basis_gbp": 100.0,
                "cost_basis_source": "book",
                "stored_cost_basis_gbp": 100.0,
            },
        }
    ]
    assert _stored(root)["holdings"][0]["cost_basis_gbp"] == 100.0
    # The audit trail records what was on disk before the run (cost 0), not the in-memory fill.
    (entry,) = _audit_entries(audit_dir)
    assert entry["before"]["holdings"] == [{"ticker": "AAA.L", "units": 10, "cost_basis_gbp": 0}]
    assert entry["after"]["holdings"][0]["cost_basis_gbp"] == 100.0
    assert entry["extra"]["written"] is True


@pytest.mark.parametrize(
    "holding", [{"ticker": "AAA.L", "units": 10}, {"ticker": "AAA.L", "units": 10, "cost_basis_gbp": None}]
)
def test_a_stored_holding_without_a_cost_has_no_stored_cost_rather_than_zero(account, prices, audit_dir, holding):
    prices[0]["AAA"] = 12.0
    account([holding], BUYS)

    result = recompute_cost_basis("steve", "isa", confirm=True)

    (change,) = result["changes"]
    assert change["before"]["stored_cost_basis_gbp"] is None
    assert change["after"]["stored_cost_basis_gbp"] == 100.0


def test_a_second_run_changes_nothing_and_is_still_audited(account, prices, audit_dir):
    prices[0]["AAA"] = 12.0
    root = account(STALE, BUYS)
    recompute_cost_basis("steve", "isa", confirm=True)
    first = (root / "steve" / "isa.json").read_text()

    again = recompute_cost_basis("steve", "isa", confirm=True)

    assert again["written"] is False
    assert again["changes"] == []
    assert (root / "steve" / "isa.json").read_text() == first  # not even last_updated is touched
    assert [e["extra"]["written"] for e in _audit_entries(audit_dir)] == [True, False]


def test_new_holdings_from_transactions_show_with_no_before(account, prices, audit_dir):
    prices[0]["AAA"] = 12.0
    account([{"ticker": "KEEP.L", "units": 1, "cost_basis_gbp": 5}], BUYS)

    result = recompute_cost_basis("steve", "isa", confirm=True)

    assert result["changes"] == [
        {
            "ticker": "AAA.L",
            "before": None,
            "after": {
                "units": 10.0,
                "cost_basis_gbp": 100.0,
                "cost_basis_source": "book",
                "stored_cost_basis_gbp": 100.0,
            },
        }
    ]


def test_a_holding_the_rebuild_drops_shows_with_no_after(account, prices, audit_dir):
    prices[0]["AAA"] = 12.0
    # SELL takes AAA to zero; the rebuild leaves it out, while KEEP (no transactions) is carried forward.
    account(
        [
            {"ticker": "AAA.L", "units": 10, "cost_basis_gbp": 100},
            {"ticker": "KEEP.L", "units": 1, "cost_basis_gbp": 5},
        ],
        BUYS + [{"date": "2024-03-01", "type": "SELL", "ticker": "AAA.L", "units": 10, "price_gbp": 12.0}],
    )

    result = recompute_cost_basis("steve", "isa", confirm=True)

    assert result["changes"] == [
        {
            "ticker": "AAA.L",
            "before": {
                "units": 10.0,
                "cost_basis_gbp": 100.0,
                "cost_basis_source": "book",
                "stored_cost_basis_gbp": 100.0,
            },
            "after": None,
        }
    ]
    assert result["unchanged"] == 1


def test_recompute_with_a_mixed_case_transactions_file(account, prices, audit_dir):
    # ISA_transactions.json beside isa.json: the store's rebuild writes isa.json (account.lower()),
    # the file the portfolio reads and this tool reads back.
    prices[0]["AAA"] = 12.0
    root = account(STALE, BUYS)
    (root / "steve" / "isa_transactions.json").rename(root / "steve" / "ISA_transactions.json")

    result = recompute_cost_basis("steve", "isa", confirm=True)

    assert result["written"] is True
    assert sorted(p.name for p in (root / "steve").glob("*.json")) == [
        "ISA_transactions.json",
        "isa.json",
        "person.json",
    ]
    assert {h["ticker"]: h["cost_basis_gbp"] for h in _stored(root)["holdings"]}["AAA.L"] == 100.0
    assert get_cost_basis("steve", "isa", "AAA.L")["trace"]["transactions"]["pool"]["cost_gbp"] == 100.0
    assert recompute_cost_basis("steve", "isa", confirm=True)["written"] is False


@pytest.mark.parametrize("confirm", [False, None, "true", 1])
def test_recompute_needs_confirm_true(account, prices, audit_dir, confirm):
    root = account(STALE, BUYS)
    before = (root / "steve" / "isa.json").read_text()

    with pytest.raises(ToolError, match="call again with confirm=true. Nothing was changed"):
        recompute_cost_basis("steve", "isa", confirm=confirm)

    assert (root / "steve" / "isa.json").read_text() == before
    assert not audit_dir.exists()


def test_recompute_without_a_transactions_file(account, prices, audit_dir):
    root = account(STALE)
    (root / "steve" / "isa_transactions.json").unlink()

    with pytest.raises(ToolError, match="steve/isa has no transactions file"):
        recompute_cost_basis("steve", "isa", confirm=True)


def test_recompute_refuses_the_read_only_demo_store(account, prices, audit_dir, monkeypatch):
    root = account(STALE, BUYS)
    monkeypatch.setattr(
        "nestfeather_advanced.mcp_server.cost_basis_tools.resolve_store_without_request",
        lambda: LocalAccountsStore(root=root, is_global=True),
    )

    with pytest.raises(ToolError, match="read-only shared demo dataset"):
        recompute_cost_basis("steve", "isa", confirm=True)


def test_recompute_reports_a_rebuild_that_did_not_save(account, prices, audit_dir, monkeypatch):
    root = account([{"ticker": "AAA.L", "units": 10, "cost_basis_gbp": 1.0}], BUYS)
    monkeypatch.setattr(LocalAccountsStore, "rebuild_portfolio", lambda self, owner, account: None)

    with pytest.raises(ToolError, match="the rebuild of steve/isa did not save"):
        recompute_cost_basis("steve", "isa", confirm=True)
    assert _stored(root)["holdings"][0]["cost_basis_gbp"] == 1.0


def test_a_failed_audit_write_is_reported_not_raised(account, prices, monkeypatch, caplog):
    prices[0]["AAA"] = 12.0
    account(STALE, BUYS)

    def broken(**_):
        raise OSError("read-only file system")

    monkeypatch.setattr("nestfeather_advanced.mcp_server.cost_basis_tools.append_audit", broken)
    with caplog.at_level(logging.INFO, logger="nestfeather_advanced.mcp_server.cost_basis_tools"):
        result = recompute_cost_basis("steve", "isa", confirm=True)

    assert result["written"] is True
    assert result["audit"] == {"recorded": False, "error": "read-only file system"}
    assert "recompute_cost_basis steve/isa: wrote=True" in caplog.text
    assert "Failed to audit recompute_cost_basis" in caplog.text


def test_a_non_oserror_from_the_audit_write_propagates(monkeypatch):
    def buggy(**_):
        raise TypeError("not JSON serialisable")

    monkeypatch.setattr("nestfeather_advanced.mcp_server.cost_basis_tools.append_audit", buggy)
    with pytest.raises(TypeError, match="not JSON serialisable"):
        cost_basis_tools._audit("steve", "isa", {}, {}, {"written": True})


def test_recompute_unknown_owner_and_account(account, prices, audit_dir):
    account(STALE, BUYS)
    with pytest.raises(ToolError, match="unknown owner 'nobody'"):
        recompute_cost_basis("nobody", "isa", confirm=True)
    with pytest.raises(ToolError, match="unknown account 'gia'"):
        recompute_cost_basis("steve", "gia", confirm=True)


def test_recompute_uses_the_backends_store(monkeypatch):
    # Reads and writes both follow resolve_store_without_request, so they cannot point at different roots.
    assert cost_basis_tools.resolve_store_without_request is accounts_store.resolve_store_without_request
