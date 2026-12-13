from datetime import date

import pytest
import requests

from nestfeather_advanced.screener import Fundamentals
from nestfeather_advanced.screener.portfolio_screen import (
    classify_metric,
    held_tickers_by_owner,
    overall_signal,
    portfolio_valuation_screen,
    resolve_thresholds,
)


def _account(*holdings):
    return {"account_type": "ISA", "holdings": [{"ticker": t, "units": u} for t, u in holdings]}


PORTFOLIOS = [
    {"owner": "alex", "accounts": [_account(("CHEAP.L", 10), ("VWRL.L", 5), ("CASH.GBP", 100))]},
    {
        "owner": "lucy",
        "accounts": [
            _account(("cheap.l", 3), ("RICH.N", 1), ("TRUST.L", 7), ("GONE.L", 0)),
            _account(("BAD.L", 2), ("EMPTY.L", 4), ("NOTYPE.L", 1)),
        ],
    },
]

META = {
    "CHEAP.L": {"instrument_type": "EQUITY", "name": "Cheap plc"},
    "VWRL.L": {"instrumentType": "ETF"},
    "RICH.N": {"instrumentType": "Equity"},
    "TRUST.L": {"instrument_type": "Investment Trust", "nav_per_share": 2.0, "nav_currency": "GBP"},
    "BAD.L": {"instrument_type": "EQUITY"},
    "EMPTY.L": {"instrument_type": "EQUITY"},
    "NOTYPE.L": {"instrument_type": "NONE"},
}

FUNDAMENTALS = {
    "CHEAP.L": Fundamentals(ticker="CHEAP.L", source="yahoo", as_of="2026-10-04", pe_ratio=9.0, pb_ratio=0.8),
    "RICH.N": Fundamentals(ticker="RICH.N", source="yahoo", pe_ratio=40.0, ev_ebitda=22.0, dividend_yield=0.0),
    "TRUST.L": Fundamentals(ticker="TRUST.L", source="yahoo", pb_ratio=0.9, price=180.0, currency="GBp"),
    "EMPTY.L": Fundamentals(ticker="EMPTY.L"),
    "NOTYPE.L": Fundamentals(ticker="NOTYPE.L", source="yahoo", pe_ratio=20.0),
}


def _fetch(ticker):
    if ticker == "BAD.L":
        response = requests.Response()
        response.status_code = 503
        raise requests.HTTPError("503 for url: https://x?apikey=SECRET", response=response)
    return FUNDAMENTALS[ticker]


def _screen(**kwargs):
    return portfolio_valuation_screen(
        PORTFOLIOS, fetch=_fetch, load_meta=lambda t: META.get(t, {}), today=date(2026, 10, 4), **kwargs
    )


def test_every_held_ticker_is_accounted_for():
    result = _screen()

    by_ticker = {row["ticker"]: row for row in result["results"]}
    assert set(by_ticker) == {"CHEAP.L", "RICH.N", "NOTYPE.L"}
    assert [e["ticker"] for e in result["excluded"]] == ["TRUST.L", "VWRL.L"]
    assert result["no_data"] == [{"ticker": "EMPTY.L", "owners": ["lucy"], "instrument_type": "EQUITY"}]
    # The provider URL (with its API key) is not passed on.
    assert result["failed"] == [{"ticker": "BAD.L", "owners": ["lucy"], "error": "provider request failed (HTTP 503)"}]
    assert result["unclassified"] == ["NOTYPE.L"]
    assert result["counts"] == {
        "held": 7,
        "screened": 3,
        "cheap": 1,
        "expensive": 1,
        "mixed": 0,
        "excluded": 2,
        "no_data": 1,
        "failed": 1,
    }
    assert result["owners"] == ["alex", "lucy"]


def test_rows_carry_flags_signal_and_owners():
    rows = {row["ticker"]: row for row in _screen()["results"]}

    cheap = rows["CHEAP.L"]
    assert cheap["owners"] == ["alex", "lucy"]
    assert cheap["name"] == "Cheap plc"
    assert cheap["flags"] == {"pe_ratio": "cheap", "pb_ratio": "cheap", "ev_ebitda": None, "dividend_yield": None}
    assert cheap["signal"] == "cheap"
    assert (cheap["source"], cheap["as_of"]) == ("yahoo", "2026-10-04")

    rich = rows["RICH.N"]
    assert rich["flags"]["pe_ratio"] == "expensive" and rich["flags"]["ev_ebitda"] == "expensive"
    assert rich["flags"]["dividend_yield"] == "neutral"
    assert rich["signal"] == "expensive"

    assert rows["NOTYPE.L"]["kind"] == "unclassified" and rows["NOTYPE.L"]["signal"] == "neutral"


def test_include_trusts_adds_nav_premium_discount():
    result = _screen(include_trusts=True)

    trust = next(row for row in result["results"] if row["ticker"] == "TRUST.L")
    assert trust["kind"] == "investment_trust"
    assert trust["nav_premium_discount"] == -0.1  # 1.80 GBP against a 2.00 GBP NAV
    assert trust["nav_source"] == "metadata"
    assert (trust["nav_status"], trust["nav_age_days"]) == ("undated", None)
    assert trust["nav_warnings"] == [
        "NAV date unknown (recorded NAV), so its age is unknown: the premium/discount is unreliable; "
        "check the trust's latest NAV announcement."
    ]
    assert [e["ticker"] for e in result["excluded"]] == ["VWRL.L"]
    assert result["nav_max_age_days"] == 31
    assert result["nav_attention"] == [
        {
            "ticker": "TRUST.L",
            "owners": ["lucy"],
            "nav_status": "undated",
            "nav_as_of": None,
            "nav_age_days": None,
            "nav_source": "metadata",
        }
    ]


@pytest.mark.parametrize(
    "as_of, status, attention", [("2026-09-30", "current", []), ("2026-02-28", "stale", ["TRUST.L"])]
)
def test_nav_attention_lists_only_stale_or_undated_trusts(monkeypatch, as_of, status, attention):
    meta = dict(META, **{"TRUST.L": dict(META["TRUST.L"], nav_as_of=as_of)})
    result = portfolio_valuation_screen(
        PORTFOLIOS, fetch=_fetch, load_meta=lambda t: meta.get(t, {}), today=date(2026, 10, 4), include_trusts=True
    )

    trust = next(row for row in result["results"] if row["ticker"] == "TRUST.L")
    assert trust["nav_status"] == status
    assert [row["ticker"] for row in result["nav_attention"]] == attention


def test_nav_attention_is_empty_without_trusts():
    assert _screen()["nav_attention"] == []


def test_owners_filter_and_unknown_owner():
    result = _screen(owners=["ALEX"])
    assert [row["ticker"] for row in result["results"]] == ["CHEAP.L"]
    assert result["results"][0]["owners"] == ["alex"]
    assert result["owners"] == ["alex"]  # the portfolio's spelling, not the caller's

    with pytest.raises(ValueError, match=r"unknown owners \['bob'\]; known owners: alex, lucy"):
        _screen(owners=["bob"])


def test_include_trusts_with_an_owners_filter_screens_only_their_trusts():
    lucy = _screen(owners=["lucy"], include_trusts=True)
    trust = next(row for row in lucy["results"] if row["ticker"] == "TRUST.L")
    assert trust["owners"] == ["lucy"]
    assert trust["nav_premium_discount"] == -0.1

    alex = _screen(owners=["alex"], include_trusts=True)
    assert "TRUST.L" not in {row["ticker"] for row in alex["results"]}
    assert alex["nav_attention"] == []


def test_threshold_overrides_change_the_flags():
    rows = {row["ticker"]: row for row in _screen(thresholds={"pe_cheap_max": 8, "pb_cheap_max": None})["results"]}

    assert rows["CHEAP.L"]["flags"]["pe_ratio"] == "neutral"
    assert rows["CHEAP.L"]["flags"]["pb_ratio"] == "neutral"
    assert rows["CHEAP.L"]["signal"] == "neutral"


@pytest.mark.parametrize(
    "overrides, message",
    [
        ({"cheap": 1}, r"unknown thresholds \['cheap'\]"),
        ({"pe_cheap_max": "15"}, "must be a number or null"),
        ({"pe_cheap_max": True}, "must be a number or null"),
        ({"pe_cheap_max": 30}, "pe_cheap_max .* must be below pe_expensive_min"),
        ({"dividend_yield_expensive_max": 0.06}, "dividend_yield_cheap_min .* must be above"),
    ],
)
def test_resolve_thresholds_rejects_bad_overrides(overrides, message):
    with pytest.raises(ValueError, match=message):
        resolve_thresholds(overrides)


@pytest.mark.parametrize(
    "metric, value, expected",
    [
        ("pe_ratio", None, None),
        ("pe_ratio", -5.0, "not_meaningful"),
        ("pe_ratio", 15.0, "cheap"),
        ("pe_ratio", 20.0, "neutral"),
        ("pe_ratio", 25.0, "expensive"),
        ("dividend_yield", 0.05, "cheap"),
        ("dividend_yield", 0.0, "neutral"),
        ("dividend_yield", -0.01, "not_meaningful"),
    ],
)
def test_classify_metric(metric, value, expected):
    assert classify_metric(metric, value, resolve_thresholds(None)) == expected


def test_overall_signal():
    assert overall_signal({"a": "cheap", "b": "expensive"}) == "mixed"
    assert overall_signal({"a": None, "b": "not_meaningful"}) == "no_data"
    assert overall_signal({"a": "not_meaningful", "b": "not_meaningful"}) == "no_data"
    assert overall_signal({"a": "not_meaningful", "b": "cheap"}) == "cheap"
    assert overall_signal({"a": "neutral", "b": None}) == "neutral"


def test_held_tickers_skip_cash_zero_units_and_malformed_entries():
    portfolios = [
        {
            "owner": "a",
            "accounts": [
                {
                    "holdings": [
                        {"ticker": "X.L", "units": True},
                        {"ticker": " y.l ", "units": 1},
                        "junk",
                        {"units": 3},
                        # canonical_ticker gives "" for these: no instrument, so skipped.
                        {"ticker": ".", "units": 2},
                        {"ticker": ".L", "units": 2},
                    ]
                },
                "junk",
            ],
        }
    ]

    assert held_tickers_by_owner(portfolios) == {"Y.L": ["a"]}


def test_held_tickers_collapse_padded_epics_onto_their_listing():
    portfolios = [
        {"owner": "a", "accounts": [_account(("AV.", 5))]},
        {"owner": "b", "accounts": [_account(("av.l", 2), ("BP.", 1))]},
        # Canonicalised before filtering: padded whitespace still collapses,
        # lower-case cash is still cash, and "." names no instrument.
        {"owner": "c", "accounts": [_account(("  av.l  ", 1), ("cash.gbp", 50), (".", 3))]},
        # Every cash form is skipped, including "CASH." (which canonicalises
        # to bare "CASH") and the legacy "<ccy>.CASH".
        {"owner": "d", "accounts": [_account(("CASH.", 5), ("CASH", 5), ("gbp.cash", 5))]},
    ]

    assert held_tickers_by_owner(portfolios) == {"AV.L": ["a", "b", "c"], "BP.L": ["b"]}


def test_ownerless_portfolio_holdings_are_kept_without_a_blank_owner():
    portfolios = [
        {"owner": "a", "accounts": [_account(("X.L", 1))]},
        {"accounts": [_account(("X.L", 2), ("Y.L", 3))]},
        {"owner": "  ", "accounts": [_account(("Z.L", 1))]},
    ]

    assert held_tickers_by_owner(portfolios) == {"X.L": ["a"], "Y.L": [], "Z.L": []}

    result = portfolio_valuation_screen(
        portfolios,
        fetch=lambda t: Fundamentals(ticker=t),
        load_meta=lambda t: {"instrument_type": "EQUITY"},
        today=date(2026, 10, 4),
    )
    assert result["owners"] == ["a"]
    assert [row["ticker"] for row in result["no_data"]] == ["X.L", "Y.L", "Z.L"]


def test_unexpected_fetch_errors_are_not_swallowed():
    def broken_fetch(ticker):
        raise AttributeError("bug")

    with pytest.raises(AttributeError):
        portfolio_valuation_screen(
            PORTFOLIOS, fetch=broken_fetch, load_meta=lambda t: META.get(t, {}), today=date(2026, 10, 4)
        )
