import datetime as dt
from types import SimpleNamespace

import anyio
import pandas as pd
import pytest
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from nestfeather_advanced.mcp_server import data_quality_tools as dq


def _backend_issue(issue_type, severity, entity, issue_id=None):
    return {
        "id": issue_id or f"{issue_type}:{':'.join(str(v) for v in entity.values())}",
        "type": issue_type,
        "severity": severity,
        "entity": entity,
        "description": "backend",
        "suggested_fix": "fix",
        "preview": {},
        "fixable": True,
    }


def _sell(owner="steve", account="sipp", ticker="AAA.L", cost=0.0, unmatched=10.0, date="2024-01-02", **kw):
    fields = dict(
        owner=owner,
        account=account,
        type="SELL",
        id=f"{owner}:{account}:{date}",
        date=date,
        ticker=ticker,
        units=10.0,
        shares=None,
        cost_basis_gbp=cost,
        unmatched_units=unmatched,
        proceeds_gbp=100.0,
    )
    fields.update(kw)
    return SimpleNamespace(**fields)


# ─────── registration ───────


async def _tool_names(server):
    return {t.name for t in await server.list_tools()}


def test_tool_is_registered_on_its_own_server_and_the_main_one():
    from nestfeather_advanced.mcp_server import tools

    server = MCPServer("t")
    dq.register_data_quality_tools(server)

    assert anyio.run(_tool_names, server) == {"get_data_quality_report"}
    assert "get_data_quality_report" in anyio.run(_tool_names, tools.mcp)


# ─────── ISIN checks ───────

INSTRUMENTS = [
    {"ticker": "VHYL.L", "exchange": "L", "isin": "IE00B8GKDB10", "name": "Vanguard High Div"},
    {"ticker": "SGLN.L", "exchange": "L", "isin": "IE00B4ND3602", "name": "iShares Physical Gold"},
    {"ticker": "PHAU.L", "exchange": "L", "isin": "JE00B1VS3770", "name": "WisdomTree Physical Gold"},
    {"ticker": "XLUX.L", "exchange": "L", "isin": "LU0292109690", "name": "Xtrackers fund"},
    {"ticker": "ETN.L", "exchange": "L", "isin": "XS2183935274", "name": "Some ETN"},
    # USD-quoted London line with a GB ISIN: fine.
    {"ticker": "AIGE.L", "exchange": "L", "currency": "USD", "isin": "GB00B15KYB02", "name": "WisdomTree Energy"},
    # US company's own US listing: not a London line, so a US ISIN is expected.
    {"ticker": "BMY.N", "exchange": "N", "isin": "US1101221083", "name": "Bristol-Myers Squibb"},
    {"ticker": "CASH.GBP", "name": "Cash"},
]


def test_legitimate_london_and_foreign_listings_are_not_flagged():
    assert dq.isin_issues(INSTRUMENTS) == []


def test_foreign_isin_on_a_london_line_is_flagged():
    issues = dq.isin_issues(
        [{"ticker": "BMY.L", "exchange": "L", "isin": "US1101221083", "name": "Bristol Myers Squibb (London)"}]
    )

    assert [(i["type"], i["severity"], i["entity"]) for i in issues] == [
        ("FOREIGN_ISIN_LSE", "low", {"ticker": "BMY.L", "isin": "US1101221083"})
    ]


def test_foreign_isin_check_uses_the_exchange_when_the_ticker_has_no_suffix():
    issues = dq.isin_issues([{"ticker": "wix", "exchange": "l", "isin": "il0011301780", "name": "Wix"}])

    assert issues[0]["entity"] == {"ticker": "WIX.L", "isin": "IL0011301780"}


def test_malformed_isin_is_not_judged_foreign():
    assert dq.isin_issues([{"ticker": "BAD.L", "exchange": "L", "isin": "US123", "name": "Bad"}]) == []


def test_duplicate_isin_with_different_names_is_medium():
    issues = dq.isin_issues(
        [
            {"ticker": "PHGP.L", "isin": "JE00B1VS3770", "name": "WisdomTree Physical Gold GBP"},
            {"ticker": "PHSP.L", "isin": "je00b1vs3770 ", "name": "WisdomTree Physical Silver"},
        ]
    )

    assert len(issues) == 1
    issue = issues[0]
    assert issue["type"] == "DUPLICATE_ISIN"
    assert issue["severity"] == "medium"
    assert issue["entity"] == {"isin": "JE00B1VS3770", "tickers": ["PHGP.L", "PHSP.L"]}


def test_duplicate_isin_on_currency_lines_of_one_fund_is_low():
    issues = dq.isin_issues(
        [
            {"ticker": "VUSA.L", "isin": "IE00B3XXRP09", "name": "Vanguard S&P 500 UCITS ETF"},
            {"ticker": "VUSD.L", "isin": "IE00B3XXRP09", "name": "Vanguard S&P 500 UCITS ETF "},
        ]
    )

    assert [(i["type"], i["severity"]) for i in issues] == [("DUPLICATE_ISIN", "low")]


def test_same_ticker_in_two_files_is_not_a_duplicate_isin():
    meta = {"ticker": "VHYL.L", "isin": "IE00B8GKDB10", "name": "Vanguard"}
    assert dq.isin_issues([meta, dict(meta)]) == []


# ─────── SELL cost basis ───────


def test_sells_with_unknown_cost_are_grouped_per_owner_and_account():
    issues = dq.sell_cost_issues(
        [
            _sell(ticker="AAA.L", date="2024-01-02"),
            _sell(ticker="BBB.L", date="2024-03-01"),
            _sell(cost=50.0),  # matched cost: fine
            _sell(cost=0.0, unmatched=0.0),  # fully matched at zero cost: not unknown
            _sell(cost=None, unmatched=5.0, ticker="AAA.L", date="2023-06-01"),
            _sell(owner="lucy", account="isa", ticker="CCC.L"),
            SimpleNamespace(owner="steve", account="sipp", type="BUY", cost_basis_gbp=0, unmatched_units=1),
        ]
    )

    assert [(i["entity"]["owner"], i["entity"]["account"]) for i in issues] == [("lucy", "isa"), ("steve", "sipp")]
    steve = issues[1]
    assert steve["type"] == "SELL_UNKNOWN_COST_BASIS"
    assert steve["entity"]["tickers"] == ["AAA.L", "BBB.L"]
    assert steve["preview"]["unknown_count"] == 3
    assert steve["preview"]["sell_count"] == 5
    assert [row["date"] for row in steve["preview"]["sells"]] == ["2024-03-01", "2024-01-02", "2023-06-01"]
    assert "3 of 5 SELLs" in steve["description"]


def test_sell_units_fall_back_to_shares():
    issues = dq.sell_cost_issues([_sell(units=None, shares=7.0)])

    assert issues[0]["preview"]["sells"][0]["units"] == 7.0


def test_no_unknown_cost_sells_means_no_issues():
    assert dq.sell_cost_issues([_sell(cost=10.0)]) == []


# ─────── holding cost basis ───────


def test_booked_cost_is_not_an_issue():
    holding = {"ticker": "AAA.L", "units": 10, "cost_basis_gbp": 100}

    assert dq.cost_issue("steve", "ISA", holding, {"cost_basis_source": "book"}) is None


@pytest.mark.parametrize(
    "enriched",
    [
        {"cost_basis_source": "unknown", "effective_cost_basis_gbp": 120.0},
        {"cost_basis_source": "derived", "effective_cost_basis_gbp": 0.0},
        # A non-numeric estimate (bad cache row) is unknown, not a crash that drops the category.
        {"cost_basis_source": "derived", "effective_cost_basis_gbp": "n/a"},
    ],
)
def test_unknown_cost_is_flagged(enriched):
    issue = dq.cost_issue("steve", "ISA", {"ticker": "aaa.l", "units": 10}, enriched)

    assert issue["type"] == "UNKNOWN_COST_BASIS"
    assert issue["severity"] == "medium"
    assert issue["entity"] == {"owner": "steve", "account": "ISA", "holding": "AAA.L"}


def test_zero_booked_cost_with_a_derived_estimate_is_low():
    issue = dq.cost_issue(
        "lucy", "ISA", {"ticker": "ULVR.L", "units": 5, "cost_basis_gbp": 0}, {"effective_cost_basis_gbp": 210.5}
    )

    assert (issue["type"], issue["severity"]) == ("ZERO_BOOK_COST", "low")
    assert "210.5" in issue["description"]


def test_holding_cost_issues_skips_cash_and_empty_holdings(monkeypatch):
    holdings = [
        ("steve", "ISA", {"ticker": "CASH.GBP", "units": 100}),
        ("steve", "ISA", {"ticker": "GBP.CASH", "units": 100}),  # legacy cash spelling
        ("steve", "ISA", {"ticker": "AAA.L", "units": 0}),
        ("steve", "ISA", {"ticker": "NOEXCH", "units": 3}),
        ("steve", "ISA", {"ticker": "BBB.L", "units": 3}),
        ("steve", "ISA", {"ticker": "CASH.N", "units": 2}),  # Pathward Financial: a share, not cash
    ]
    enriched = []
    monkeypatch.setattr(dq, "iter_holdings", lambda: iter(holdings))

    def fake_enrich(holding, today, price_cache):
        enriched.append(holding["ticker"])
        return {"cost_basis_source": "unknown", "effective_cost_basis_gbp": 1.0}

    monkeypatch.setattr(dq, "enrich_holding", fake_enrich)

    issues = dq.holding_cost_issues()

    assert enriched == ["BBB.L", "CASH.N"]
    assert [i["id"] for i in issues] == ["UNKNOWN_COST_BASIS:steve:ISA:BBB.L", "UNKNOWN_COST_BASIS:steve:ISA:CASH.N"]


def test_holding_cost_issues_price_inside_cache_only(monkeypatch):
    # No live fetch: every holding is enriched while cache_only() is active.
    state = {"active": False, "seen": []}

    class FakeCacheOnly:
        def __enter__(self):
            state["active"] = True

        def __exit__(self, *exc):
            state["active"] = False

    def fake_enrich(holding, today, price_cache):
        state["seen"].append(state["active"])
        return {"cost_basis_source": "unknown", "effective_cost_basis_gbp": 1.0}

    monkeypatch.setattr(dq, "cache_only", FakeCacheOnly)
    monkeypatch.setattr(dq, "iter_holdings", lambda: iter([("steve", "ISA", {"ticker": "BBB.L", "units": 3})]))
    monkeypatch.setattr(dq, "enrich_holding", fake_enrich)

    dq.holding_cost_issues()

    assert state["seen"] == [True] and state["active"] is False


# ─────── zero-volume spikes ───────


def _series(closes, volumes, sources):
    return pd.DataFrame(
        {
            "Date": pd.date_range("2025-09-29", periods=len(closes), freq="D"),
            "Close": closes,
            "Volume": volumes,
            "Source": sources,
        }
    )


def test_spike_dropped_by_the_guard_is_reported():
    raw = _series([58.0, 58.5, 78.41, 58.2, 58.3], [100, 100, 0, 100, 100], ["yahoo", "yahoo", "ft", "yahoo", None])
    guarded = raw.drop(index=2)

    issue = dq.spike_issue("VHYL", "L", raw, guarded)

    assert issue["id"] == "ZERO_VOLUME_SPIKE:VHYL:L"
    assert issue["preview"]["dropped"] == [{"date": "2025-10-01", "close": 78.41, "source": "ft"}]


def test_no_spike_means_no_issue():
    raw = _series([1.0, 2.0], [1, 1], ["a", "a"])
    assert dq.spike_issue("X", "L", raw, raw) is None


def test_series_spike_issues_runs_the_real_guard_on_cached_series(monkeypatch):
    raw = _series([58.0, 58.5, 78.41, 58.2, 58.3], [100, 100, 0, 100, 100], ["yahoo", "yahoo", "ft", "yahoo", "yahoo"])
    clean = _series([1.0, 1.01, 1.02], [1, 1, 1], ["yahoo"] * 3)
    monkeypatch.setattr(dq, "list_cached_meta_tickers", lambda: [("VHYL", "L"), ("OK", "L")])
    monkeypatch.setattr(dq, "load_cached_meta_timeseries_full", lambda t, e: raw if t == "VHYL" else clean)

    issues = dq.series_spike_issues()

    assert [i["entity"] for i in issues] == [{"ticker": "VHYL", "exchange": "L"}]


# ─────── roll-up: filtering, counts, truncation, errors ───────

ISSUES = [
    _backend_issue("GAPS", "medium", {"ticker": "VHYL", "exchange": "L"}),
    _backend_issue("OUTLIERS", "low", {"ticker": "AAPL", "exchange": "N"}),
    _backend_issue("IMPLAUSIBLE_BOOK_COST", "high", {"owner": "steve", "account": "ISA", "holding": "VHYL.L"}),
    _backend_issue("UNRESOLVED_TICKER", "high", {"owner": "lucy", "account": "SIPP", "holding": "ZZZ.L"}),
    dq.sell_cost_issues([_sell(ticker="AAA.L")])[0],
    dq.isin_issues([{"ticker": "PHGP.L", "isin": "JE00B1VS3770"}, {"ticker": "PHSP.L", "isin": "JE00B1VS3770"}])[0],
]


def _report(monkeypatch, issues=ISSUES, errors=(), holders=dict, **kwargs):
    """The report over ``issues``; ``holders`` stands in for ``held_instruments`` (no one holds anything)."""
    monkeypatch.setattr(dq, "collect_issues", lambda: (list(issues), list(errors)))
    monkeypatch.setattr(dq, "held_instruments", holders)
    return dq.get_data_quality_report(**kwargs)


def test_report_counts_everything_and_sorts_high_severity_first(monkeypatch):
    report = _report(monkeypatch)

    assert report["total_count"] == 6
    assert report["returned"] == 6
    assert report["truncated"] is False
    assert report["counts_by_severity"] == {"high": 2, "medium": 3, "low": 1}
    assert report["counts_by_type"]["SELL_UNKNOWN_COST_BASIS"] == 1
    assert [i["severity"] for i in report["issues"]] == ["high", "high", "medium", "medium", "medium", "low"]
    assert "check_errors" not in report


def test_report_truncates_but_counts_all_matches(monkeypatch):
    report = _report(monkeypatch, limit=2)

    assert (report["total_count"], report["returned"], report["truncated"]) == (6, 2, True)
    assert sum(report["counts_by_type"].values()) == 6


def test_limit_is_clamped(monkeypatch):
    issues = [_backend_issue("GAPS", "medium", {"ticker": f"T{n}", "exchange": "L"}) for n in range(600)]

    assert _report(monkeypatch, issues=issues, limit=0)["returned"] == 1
    assert _report(monkeypatch, issues=issues, limit=10_000)["returned"] == dq.MAX_LIMIT


@pytest.mark.parametrize(
    "filters, expected_types",
    [
        ({"type": "gaps"}, ["GAPS"]),
        ({"severity": "HIGH"}, ["IMPLAUSIBLE_BOOK_COST", "UNRESOLVED_TICKER"]),
        ({"owner": "Steve"}, ["IMPLAUSIBLE_BOOK_COST", "SELL_UNKNOWN_COST_BASIS"]),
        ({"owner": "steve", "account": "isa"}, ["IMPLAUSIBLE_BOOK_COST"]),
        ({"ticker": "vhyl.l"}, ["IMPLAUSIBLE_BOOK_COST", "GAPS"]),
        ({"ticker": "VHYL"}, ["IMPLAUSIBLE_BOOK_COST", "GAPS"]),
        ({"ticker": "PHSP.L"}, ["DUPLICATE_ISIN"]),
        ({"ticker": "AAA.L"}, ["SELL_UNKNOWN_COST_BASIS"]),
        ({"type": " ", "owner": ""}, None),
    ],
)
def test_report_filters(monkeypatch, filters, expected_types):
    report = _report(monkeypatch, **filters)

    types = [i["type"] for i in report["issues"]]
    assert types == (
        expected_types if expected_types is not None else [i["type"] for i in _report(monkeypatch)["issues"]]
    )
    assert report["total_count"] == len(types)


@pytest.mark.parametrize(
    "filters, message",
    [({"type": "STAEL"}, "type must be one of"), ({"severity": "urgent"}, "severity must be one of")],
)
def test_unknown_type_or_severity_is_an_error_not_an_empty_report(monkeypatch, filters, message):
    with pytest.raises(ToolError, match=message):
        _report(monkeypatch, **filters)


def test_every_local_and_backend_type_is_accepted(monkeypatch):
    for issue_type in (
        "SELL_UNKNOWN_COST_BASIS",
        "DUPLICATE_ISIN",
        "FOREIGN_ISIN_LSE",
        "ZERO_VOLUME_SPIKE",
        "INVALID_PROXY",
        "MISSING_PROXY",
        "STALE_SERIES",
    ):
        assert _report(monkeypatch, type=issue_type)["total_count"] >= 0


def test_failing_check_is_reported_and_does_not_hide_the_others():
    def boom():
        raise OSError("bucket unreachable")

    issues, errors = dq.collect_issues(
        [("ok", lambda: [ISSUES[0]]), ("broken", boom), ("also_ok", lambda: [ISSUES[1]])]
    )

    assert issues == ISSUES[:2]
    assert errors == [{"check": "broken", "error": "OSError: bucket unreachable"}]


def test_check_errors_are_in_the_report(monkeypatch):
    report = _report(monkeypatch, errors=[{"check": "isins", "error": "OSError: x"}])

    assert report["check_errors"] == [{"check": "isins", "error": "OSError: x"}]


def test_default_checks_cover_every_source():
    assert [name for name, _ in dq.CHECKS] == [
        "backend",
        "holding_costs",
        "sell_costs",
        "isins",
        "zero_volume_spikes",
        "proxies",
    ]


def test_backend_issues_use_the_request_free_aggregator(monkeypatch):
    issue = SimpleNamespace(to_dict=lambda: ISSUES[0])
    monkeypatch.setattr(dq, "aggregate_issues", lambda: [issue])

    assert dq.backend_issues() == [ISSUES[0]]


# ─────── instrument proxies (#547) ───────

KNOWN = {"IGLT.L", "SPY.N"}
COLUMNS = frozenset({"uk_govt_bond_10y", "us_equity_gbp"})


def _proxy(**overrides):
    proxy = {
        "daily": [{"ticker": "IGLT.L", "weight": 1.0}],
        "long_history": [{"column": "uk_govt_bond_10y", "weight": 1.0}],
        "basis": "total_return",
        "rationale": "UK gilts; IGLT is the closest stored series",
        "reviewed": "2026-10-05",
    }
    proxy.update(overrides)
    return proxy


def test_invalid_proxy_is_flagged_medium_with_its_problems():
    bad = _proxy(long_history=[{"column": "uk_govt_bond_10y", "weight": 0.6}])
    issues = dq.invalid_proxy_issues(
        [
            {"ticker": "GBPG.L", "proxy": _proxy()},
            {"ticker": "VHYL.L"},  # no proxy: not this check's business
            {"ticker": "GLTL", "exchange": "L", "proxy": bad},
        ],
        KNOWN,
        COLUMNS,
    )

    assert [(i["id"], i["type"], i["severity"], i["entity"], i["fixable"]) for i in issues] == [
        ("INVALID_PROXY:GLTL.L", "INVALID_PROXY", "medium", {"ticker": "GLTL.L"}, False)
    ]
    assert issues[0]["preview"]["proxy"] == bad
    assert any("weights sum to 0.6" in p for p in issues[0]["preview"]["problems"])
    assert set(issues[0]) == {"id", "type", "severity", "entity", "description", "suggested_fix", "preview", "fixable"}


@pytest.mark.parametrize("bad", ["not a block", [1], {"daily": [{"ticker": "NOPE.L", "weight": 1}]}, {}])
def test_malformed_proxy_is_reported_not_raised(bad):
    issues = dq.invalid_proxy_issues([{"ticker": "BAD.L", "proxy": bad}], KNOWN, COLUMNS)

    assert [i["type"] for i in issues] == ["INVALID_PROXY"]


def test_proxy_on_an_unknown_series_is_invalid():
    issues = dq.invalid_proxy_issues([{"ticker": "X.L", "proxy": _proxy()}], {"SPY.N"}, COLUMNS)

    assert any("unknown ticker IGLT.L" in p for p in issues[0]["preview"]["problems"])


@pytest.mark.parametrize(
    "proxy, first, missing",
    [
        (None, dt.date(2000, 1, 4), ["long_history"]),
        (None, dt.date(2015, 6, 1), ["long_history", "daily"]),
        (None, None, ["long_history"]),  # no stored series: first date unknown
        (_proxy(daily=None), dt.date(2008, 1, 2), []),  # on the cutoff, not after it
        (_proxy(daily=None), dt.date(2008, 1, 3), ["daily"]),
        (_proxy(long_history=None), dt.date(2015, 6, 1), ["long_history"]),
        (_proxy(), dt.date(2015, 6, 1), []),
    ],
)
def test_missing_proxy_parts(proxy, first, missing):
    assert dq.missing_proxy_parts(proxy, first) == missing


def test_missing_proxy_issue_names_the_first_own_date_and_holders():
    issue = dq.missing_proxy_issue("MSFT.N", None, dt.date(2020, 9, 28), ["steve/SIPP", "lucy/ISA"])

    assert (issue["id"], issue["type"], issue["severity"], issue["entity"]) == (
        "MISSING_PROXY:MSFT.N",
        "MISSING_PROXY",
        "low",
        {"ticker": "MSFT.N"},
    )
    assert issue["preview"] == {
        "missing": ["long_history", "daily"],
        "first_own_date": "2020-09-28",
        "held_in": ["steve/SIPP", "lucy/ISA"],
        "rationale": None,
    }
    assert "2020-09-28" in issue["description"] and issue["fixable"] is False


def test_accepted_no_daily_proxy_is_still_missing_but_says_so():
    rationale = "Adobe (own series from 2020-09-28). No daily proxy: no broad US equity series is stored."
    proxy = _proxy(daily=None, long_history=[{"column": "us_equity_gbp", "weight": 1.0}], rationale=rationale)

    issue = dq.missing_proxy_issue("ADBE.N", proxy, dt.date(2020, 9, 28), ["steve/SIPP"])

    assert issue["preview"]["missing"] == ["daily"]
    assert issue["preview"]["rationale"] == rationale
    assert "known, accepted gap" in issue["description"]


def test_complete_proxy_is_not_missing():
    assert dq.missing_proxy_issue("GLTL.L", _proxy(), dt.date(2012, 1, 3), ["steve/ISA"]) is None


def test_held_instruments_skip_cash_empty_and_unsuffixed_holdings(monkeypatch):
    holdings = [
        ("steve", "ISA", {"ticker": "CASH.GBP", "units": 100}),
        ("steve", "ISA", {"ticker": "AAA.L", "units": 0}),
        ("steve", "ISA", {"ticker": "NOEXCH", "units": 3}),
        ("steve", "ISA", {"ticker": "bbb.l", "units": 3}),
        ("steve", "ISA", {"ticker": "BBB.L", "units": 1}),
        ("lucy", "SIPP", {"ticker": "BBB.L", "units": 2}),
    ]
    monkeypatch.setattr(dq, "iter_holdings", lambda: iter(holdings))

    assert dq.held_instruments() == {"BBB.L": ["steve/ISA", "lucy/SIPP"]}


def test_first_own_date_reads_the_stored_dates(tmp_path, monkeypatch):
    path = tmp_path / "MSFT_N.parquet"
    pd.DataFrame({"Date": pd.to_datetime(["2020-09-29", "2020-09-28"]), "Close": [1.0, 2.0]}).to_parquet(path)
    monkeypatch.setattr(dq, "has_cached_meta_timeseries", lambda symbol, exchange: symbol == "MSFT")
    monkeypatch.setattr(dq, "meta_timeseries_cache_path", lambda symbol, exchange: str(path))

    assert dq.first_own_date("MSFT.N") == dt.date(2020, 9, 28)
    assert dq.first_own_date("NOPE.N") is None


def test_proxy_issues_rolls_up_invalid_and_missing(monkeypatch):
    metas = {
        "GOOD.L": {"ticker": "GOOD.L", "proxy": _proxy()},
        "BAD.L": {"ticker": "BAD.L", "proxy": _proxy(reviewed=None)},
        "NONE.N": {"ticker": "NONE.N"},
        "UNHELD.L": {"ticker": "UNHELD.L", "proxy": "broken"},
    }
    holdings = [("steve", "SIPP", {"ticker": t, "units": 1}) for t in ("GOOD.L", "BAD.L", "NONE.N", "NOMETA.L")]
    monkeypatch.setattr(dq, "list_instruments", lambda: list(metas.values()))
    monkeypatch.setattr(dq, "get_instrument_meta", lambda ticker: metas.get(ticker, {}))
    monkeypatch.setattr(dq, "iter_holdings", lambda: iter(holdings))
    monkeypatch.setattr(dq, "known_series_tickers", lambda: KNOWN)
    monkeypatch.setattr(dq, "long_history_columns", lambda root: COLUMNS)
    monkeypatch.setattr(dq, "first_own_date", lambda ticker: dt.date(2016, 7, 19))

    issues = dq.proxy_issues()

    assert sorted(i["id"] for i in issues) == [
        "INVALID_PROXY:BAD.L",  # invalid only; not also reported missing
        "INVALID_PROXY:UNHELD.L",  # any instrument, held or not
        "MISSING_PROXY:NONE.N",  # held, no proxy; NOMETA.L is left to MISSING_METADATA
    ]
    missing = next(i for i in issues if i["type"] == "MISSING_PROXY")
    assert missing["preview"]["missing"] == ["long_history", "daily"]


def test_proxy_issues_follow_report_filters_and_counts(monkeypatch):
    issues = [
        dq.missing_proxy_issue("MSFT.N", None, dt.date(2020, 9, 28), ["steve/SIPP"]),
        dq.invalid_proxy_issues([{"ticker": "BAD.L", "proxy": "x"}], KNOWN, COLUMNS)[0],
        *ISSUES,
    ]

    full = _report(monkeypatch, issues=issues)
    by_ticker = _report(monkeypatch, issues=issues, ticker="MSFT")
    by_owner = _report(monkeypatch, issues=issues, owner="steve")

    assert full["counts_by_type"]["MISSING_PROXY"] == 1 and full["counts_by_type"]["INVALID_PROXY"] == 1
    assert [i["type"] for i in by_ticker["issues"]] == ["MISSING_PROXY"]
    # Instrument-level, like the ISIN checks: an owner filter keeps them only for held instruments.
    assert not {"MISSING_PROXY", "INVALID_PROXY"} & {i["type"] for i in by_owner["issues"]}


HOLDERS = {"VHYL.L": ["steve/ISA"], "PHSP.L": ["lucy/SIPP"], "MSFT.N": ["steve/SIPP"]}


def _held_report(monkeypatch, **filters):
    issues = [*ISSUES, dq.missing_proxy_issue("MSFT.N", None, dt.date(2020, 9, 28), ["steve/SIPP"])]
    return _report(monkeypatch, issues=issues, holders=lambda: HOLDERS, **filters)


@pytest.mark.parametrize(
    "filters, expected_types",
    [
        # steve holds VHYL.L (GAPS) and MSFT.N (MISSING_PROXY); AAPL.N (OUTLIERS) is held by no one.
        ({"owner": "Steve"}, ["IMPLAUSIBLE_BOOK_COST", "GAPS", "SELL_UNKNOWN_COST_BASIS", "MISSING_PROXY"]),
        ({"owner": "steve", "account": "isa"}, ["IMPLAUSIBLE_BOOK_COST", "GAPS"]),
        ({"account": "SIPP"}, ["UNRESOLVED_TICKER", "DUPLICATE_ISIN", "SELL_UNKNOWN_COST_BASIS", "MISSING_PROXY"]),
        ({"owner": "lucy"}, ["UNRESOLVED_TICKER", "DUPLICATE_ISIN"]),
        ({"owner": "nobody"}, []),
    ],
)
def test_owner_and_account_filters_keep_instrument_issues_for_held_instruments(monkeypatch, filters, expected_types):
    report = _held_report(monkeypatch, **filters)

    assert [i["type"] for i in report["issues"]] == expected_types
    assert report["total_count"] == len(expected_types) == sum(report["counts_by_type"].values())
    assert "check_errors" not in report


def test_unfiltered_report_does_not_need_the_holdings_index(monkeypatch):
    def boom():
        raise AssertionError("held_instruments should not be read without an owner/account filter")

    assert _report(monkeypatch, holders=boom)["total_count"] == len(ISSUES)


def test_failed_holdings_index_is_a_check_error_not_a_crash(monkeypatch):
    def broken():
        raise OSError("accounts unreadable")

    report = _report(monkeypatch, holders=broken, owner="steve")

    # Owner-scoped issues are still reported; instrument issues cannot be scoped, so the error says why.
    assert [i["type"] for i in report["issues"]] == ["IMPLAUSIBLE_BOOK_COST", "SELL_UNKNOWN_COST_BASIS"]
    assert report["check_errors"] == [{"check": "held_instruments", "error": "OSError: accounts unreadable"}]
