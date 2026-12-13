"""list_unmapped_symbols (#220): the backend's real resolver, over stubbed instrument metadata."""

from types import SimpleNamespace

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from backend.common import instruments
from nestfeather_advanced.mcp_server import unmapped_symbols_tools as tool
from nestfeather_advanced.mcp_server.unmapped_symbols_tools import list_unmapped_symbols

# Instruments with persisted metadata: VOD only on the LSE, MSFT only on the NYSE-family "N".
KNOWN = {"VOD.L": {"name": "Vodafone", "currency": "GBX"}, "MSFT.N": {"name": "Microsoft", "currency": "USD"}}

PORTFOLIOS = [
    {
        "owner": "steve",
        "accounts": [
            {
                "account_type": "isa",
                "holdings": [
                    {"ticker": "VOD.L", "units": 5},  # mapped
                    {"ticker": "ZZZZ.L", "units": 1},  # unmapped, no candidate
                    {"ticker": "CASH.GBP", "units": 100},  # cash is not a symbol
                    {"ticker": "MSFT.L", "units": 2},  # suffix variant of MSFT.N
                ],
            }
        ],
    },
    {"owner": "alex", "accounts": [{"account_type": "sipp", "holdings": [{"ticker": "VOD", "units": 3}]}]},
]


def _tx(owner, account, ticker):
    return SimpleNamespace(owner=owner, account=account, ticker=ticker)


TRANSACTIONS = [
    _tx("steve", "isa", "vod.l"),
    _tx("steve", "isa", "ZZZZ.L"),
    _tx("steve", "isa", "ZZZZ.L"),
    _tx("steve", "isa", None),
    _tx("alex", "sipp", "VOD"),
]


@pytest.fixture(autouse=True)
def backend(monkeypatch):
    def meta(ticker):
        if " " in ticker:  # the real loader validates the symbol and raises for it
            raise ValueError("invalid ticker or exchange")
        return dict(KNOWN.get(ticker.upper(), {}))

    monkeypatch.setattr(instruments, "get_instrument_meta", meta)
    monkeypatch.setattr(
        instruments,
        "_persisted_metadata_exchanges",
        lambda symbol: tuple(k.split(".")[1] for k in KNOWN if k.split(".")[0] == symbol),
    )
    monkeypatch.setattr(tool, "list_portfolios", lambda: PORTFOLIOS)
    monkeypatch.setattr(tool, "load_all_transactions", lambda: TRANSACTIONS)


def _by_symbol(result):
    return {entry["symbol"]: entry for entry in result["symbols"]}


def test_mapped_symbol_is_not_listed():
    # VOD.L, in a holding and (lower-case) a transaction, resolves to itself.
    assert "VOD.L" not in _by_symbol(list_unmapped_symbols())


def test_unmapped_symbol_has_counts_sources_and_no_candidate():
    entry = _by_symbol(list_unmapped_symbols())["ZZZZ.L"]

    assert entry == {
        "symbol": "ZZZZ.L",
        "occurrences": 3,
        "seen_in": [{"owner": "steve", "account": "isa", "holdings": 1, "transactions": 2}],
        "candidates": [],
    }


@pytest.mark.parametrize(
    ("symbol", "candidate"),
    [("VOD", "VOD.L"), ("MSFT.L", "MSFT.N")],
)
def test_suffix_variant_is_listed_with_the_resolved_ticker_as_candidate(symbol, candidate):
    entry = _by_symbol(list_unmapped_symbols())[symbol]

    assert entry["candidates"] == [candidate]


def test_variant_seen_in_several_places_is_counted_per_account():
    result = list_unmapped_symbols()

    assert _by_symbol(result)["VOD"]["occurrences"] == 2
    assert _by_symbol(result)["VOD"]["seen_in"] == [
        {"owner": "alex", "account": "sipp", "holdings": 1, "transactions": 1}
    ]


def test_cash_and_blank_tickers_are_ignored_and_most_frequent_comes_first():
    result = list_unmapped_symbols()

    assert [e["symbol"] for e in result["symbols"]] == ["ZZZZ.L", "VOD", "MSFT.L"]
    assert result["count"] == 3


def test_owner_filter_is_case_insensitive_and_applies_to_both_sources():
    result = list_unmapped_symbols(owner="ALEX")

    assert [e["symbol"] for e in result["symbols"]] == ["VOD"]


def test_empty_when_everything_maps(monkeypatch):
    mapped = {
        "owner": "steve",
        "accounts": [{"account_type": "isa", "holdings": [{"ticker": "VOD.L"}, {"ticker": "MSFT.N"}]}],
    }
    monkeypatch.setattr(tool, "list_portfolios", lambda: [mapped])
    monkeypatch.setattr(tool, "load_all_transactions", lambda: [_tx("steve", "isa", "MSFT.N")])

    assert list_unmapped_symbols() == {"count": 0, "symbols": []}


def test_unknown_owner_is_an_error():
    with pytest.raises(ToolError, match="unknown owner 'nobody'"):
        list_unmapped_symbols(owner="nobody")


def test_backend_failure_becomes_a_tool_error(monkeypatch):
    def boom():
        raise FileNotFoundError("accounts root missing")

    monkeypatch.setattr(tool, "list_portfolios", boom)

    with pytest.raises(ToolError, match="list_unmapped_symbols failed: accounts root missing"):
        list_unmapped_symbols()


def test_malformed_symbol_is_reported_not_fatal(monkeypatch):
    # The real resolver raises ValueError for "A B.L"; one bad statement symbol must not hide the rest.
    monkeypatch.setattr(tool, "load_all_transactions", lambda: [*TRANSACTIONS, _tx("steve", "isa", "A B.L")])

    result = _by_symbol(list_unmapped_symbols())

    assert result["A B.L"]["candidates"] == []
    assert "invalid ticker" in result["A B.L"]["error"]
    assert "ZZZZ.L" in result and "VOD" in result


def test_owner_filter_ignores_padding_and_excludes_other_owners_rows(monkeypatch):
    monkeypatch.setattr(tool, "load_all_transactions", lambda: [*TRANSACTIONS, _tx(" Steve ", "isa", "VOD")])

    steve = _by_symbol(list_unmapped_symbols(owner="steve"))

    # alex's VOD (holding and transaction) is excluded from both sources; the padded owner is recorded normalised.
    assert steve["VOD"]["seen_in"] == [{"owner": "steve", "account": "isa", "holdings": 0, "transactions": 1}]
    assert steve["VOD"]["occurrences"] == 1
    assert all(entry["owner"] == "steve" for e in steve.values() for entry in e["seen_in"])


def test_same_owner_in_holdings_and_transactions_is_one_seen_in_entry(monkeypatch):
    holding = {"owner": "Steve ", "accounts": [{"account_type": "isa", "holdings": [{"ticker": "VOD"}]}]}
    monkeypatch.setattr(tool, "list_portfolios", lambda: [holding])
    monkeypatch.setattr(tool, "load_all_transactions", lambda: [_tx(" steve", "isa", "VOD")])

    assert _by_symbol(list_unmapped_symbols())["VOD"]["seen_in"] == [
        {"owner": "steve", "account": "isa", "holdings": 1, "transactions": 1}
    ]


@pytest.mark.parametrize("owner", [None, "", "   "])
def test_transaction_with_no_owner_does_not_crash(monkeypatch, owner):
    monkeypatch.setattr(tool, "load_all_transactions", lambda: [*TRANSACTIONS, _tx(owner, "isa", "VOD")])

    # Unfiltered, the owner-less row is listed under "" (and sorts with the named owners)...
    entry = _by_symbol(list_unmapped_symbols())["VOD"]
    assert {"owner": "", "account": "isa", "holdings": 0, "transactions": 1} in entry["seen_in"]
    # ...and a filter simply does not match it.
    assert all(e["owner"] == "steve" for s in list_unmapped_symbols(owner="steve")["symbols"] for e in s["seen_in"])


def test_owner_with_no_holdings_or_transactions_is_empty_not_unknown(monkeypatch):
    monkeypatch.setattr(tool, "list_portfolios", lambda: [{"owner": "newbie", "accounts": []}, *PORTFOLIOS])

    assert list_unmapped_symbols(owner="newbie") == {"count": 0, "symbols": []}


def test_listed_owner_with_only_an_ownerless_transaction_is_not_unknown(monkeypatch):
    # #998: the owner exists (in the portfolios) but the only transaction row has no owner.
    monkeypatch.setattr(tool, "list_portfolios", lambda: [{"owner": "steve", "accounts": []}])
    monkeypatch.setattr(tool, "load_all_transactions", lambda: [_tx(None, "isa", "VOD")])

    assert list_unmapped_symbols(owner="steve") == {"count": 0, "symbols": []}


def test_owner_known_only_from_transactions_is_unknown(monkeypatch):
    # Existence comes from list_owners (the portfolios), not from rows that happen to match.
    monkeypatch.setattr(tool, "load_all_transactions", lambda: [*TRANSACTIONS, _tx("ghost", "isa", "VOD")])

    with pytest.raises(ToolError, match="unknown owner 'ghost'"):
        list_unmapped_symbols(owner="ghost")


def test_base_on_other_exchange_only_is_unmapped_with_that_candidate(monkeypatch):
    # The inverse of MSFT.L -> MSFT.N above: VOD.L when VOD is known only as VOD.N.
    monkeypatch.delitem(KNOWN, "VOD.L")
    monkeypatch.setitem(KNOWN, "VOD.N", {"name": "Vodafone", "currency": "USD"})
    monkeypatch.setattr(tool, "load_all_transactions", lambda: [])
    monkeypatch.setattr(tool, "list_portfolios", lambda: [_portfolio("steve", "VOD.L")])

    entry = _by_symbol(list_unmapped_symbols())["VOD.L"]

    assert entry["candidates"] == ["VOD.N"]
    assert entry["occurrences"] == 1


def _portfolio(owner, ticker):
    return {"owner": owner, "accounts": [{"account_type": "isa", "holdings": [{"ticker": ticker}]}]}


def test_mapped_means_resolved_equals_canonical_of_the_raw_symbol(monkeypatch):
    # canonical_ticker is applied to the raw symbol, not to the resolved one, and resolved is compared upper-cased.
    assert tool._resolve("VOD.L") == (True, "VOD.L", None)
    assert tool._resolve("VOD") == (False, "VOD.L", None)  # canonical_ticker("VOD") adds no exchange

    monkeypatch.setattr(tool, "resolve_instrument_ticker", lambda symbol, create_missing: "vod.l")
    monkeypatch.setattr(tool, "canonical_ticker", lambda symbol: "VOD.L")
    assert tool._resolve("VOD") == (True, "vod.l", None)  # classification follows canonical_ticker(raw)
