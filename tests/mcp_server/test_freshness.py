import datetime as dt

import pandas as pd
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from nestfeather_advanced.mcp_server import freshness, tools

AS_OF = dt.date(2026, 9, 30)


def _row(ticker, exchange, last_date, error=None):
    return (ticker, exchange, dt.date.fromisoformat(last_date) if last_date else None, error)


def _tickers(entries):
    return [e["ticker"] for e in entries]


@pytest.fixture(autouse=True)
def _no_holdings(monkeypatch):
    """Tool-level tests must not read the sibling repo's account files by default."""
    monkeypatch.setattr(tools, "list_portfolios", lambda: [])


def test_lists_only_series_at_or_beyond_threshold_most_stale_first():
    rows = [
        _row("AAA", "L", "2026-09-29"),  # 1 day
        _row("BBB", "L", "2026-09-23"),  # 7 days: exactly at the threshold
        _row("CCC", "N", "2026-09-01"),  # 29 days
        _row("DDD", "L", "2026-09-20"),  # 10 days
    ]

    report = freshness.build_report(rows, 7, AS_OF)

    assert report["as_of"] == "2026-09-30"
    assert report["min_age_days"] == 7
    assert report["count"] == 3
    assert report["stale"] == [
        {"ticker": "CCC", "exchange": "N", "held": False, "last_date": "2026-09-01", "days_since_last_update": 29},
        {"ticker": "DDD", "exchange": "L", "held": False, "last_date": "2026-09-20", "days_since_last_update": 10},
        {"ticker": "BBB", "exchange": "L", "held": False, "last_date": "2026-09-23", "days_since_last_update": 7},
    ]
    assert report["no_data"] == report["future_dated"] == report["unreadable"] == []


def test_ties_are_ordered_by_ticker_then_exchange():
    rows = [_row("ZZZ", "L", "2026-09-01"), _row("AAA", "N", "2026-09-01"), _row("AAA", "L", "2026-09-01")]

    report = freshness.build_report(rows, 0, AS_OF)

    assert [(e["ticker"], e["exchange"]) for e in report["stale"]] == [("AAA", "L"), ("AAA", "N"), ("ZZZ", "L")]


def test_zero_threshold_includes_today():
    report = freshness.build_report([_row("TODAY", "L", "2026-09-30")], 0, AS_OF)

    assert _tickers(report["stale"]) == ["TODAY"]
    assert report["stale"][0]["days_since_last_update"] == 0


def test_every_series_lands_in_exactly_one_bucket_or_is_below_threshold():
    rows = [
        _row("STALE", "L", "2026-09-01"),
        _row("FRESH", "L", "2026-09-29"),
        _row("NODATA", "L", None),
        _row("FUTURE", "L", "2027-01-01"),
        _row("BROKEN", "L", None, error="OSError: corrupt parquet"),
    ]

    report = freshness.build_report(rows, 7, AS_OF)

    assert _tickers(report["stale"]) == ["STALE"]
    assert _tickers(report["no_data"]) == ["NODATA"]
    assert report["future_dated"] == [
        {"ticker": "FUTURE", "exchange": "L", "held": False, "last_date": "2027-01-01", "days_ahead": 93}
    ]
    assert report["unreadable"] == [
        {"ticker": "BROKEN", "exchange": "L", "held": False, "error": "OSError: corrupt parquet"}
    ]
    assert report["count"] == 1


def test_future_dated_ordered_by_days_ahead_descending():
    rows = [_row("NEAR", "L", "2026-10-05"), _row("FAR", "N", "2026-11-01")]

    report = freshness.build_report(rows, 7, AS_OF)

    assert [(e["ticker"], e["days_ahead"]) for e in report["future_dated"]] == [("FAR", 32), ("NEAR", 5)]


def test_empty_input_gives_empty_buckets():
    report = freshness.build_report([], 7, AS_OF)

    assert report["count"] == 0
    assert report["stale"] == report["no_data"] == report["future_dated"] == report["unreadable"] == []


@pytest.mark.parametrize(
    "value, expected",
    [(0, 0), (7, 7), (10.0, 10), ("11", 11), (" 12 ", 12)],
)
def test_validate_min_age_days_accepts_whole_numbers(value, expected):
    assert freshness.validate_min_age_days(value) == expected


@pytest.mark.parametrize("value", [-1, 2.5, "abc", "", True, None, [1], "1.5"])
def test_validate_min_age_days_rejects_everything_else(value):
    with pytest.raises(ValueError, match="min_age_days must be a non-negative integer"):
        freshness.validate_min_age_days(value)


def test_scan_cache_reads_latest_date_and_reports_failures_per_series(monkeypatch):
    import backend.timeseries.cache as cache

    frames = {
        ("AAA", "L"): pd.DataFrame({"Date": ["2026-09-01", "2026-09-10", "2026-09-05"]}),
        ("EMPTY", "L"): pd.DataFrame({"Date": []}),
        ("NODATECOL", "L"): pd.DataFrame({"Close": [1.0]}),
        ("BADDATES", "L"): pd.DataFrame({"Date": ["nope", None]}),
    }

    def fake_load(ticker, exchange):
        if ticker == "BROKEN":
            raise OSError("corrupt parquet")
        return frames[(ticker, exchange)]

    monkeypatch.setattr(cache, "list_cached_meta_tickers", lambda: [*frames, ("BROKEN", "L")])
    monkeypatch.setattr(cache, "load_cached_meta_timeseries_full", fake_load)

    rows = {(t, e): (d, err) for t, e, d, err in freshness.scan_cache()}

    assert rows[("AAA", "L")] == (dt.date(2026, 9, 10), None)
    assert rows[("EMPTY", "L")] == (None, None)
    assert rows[("NODATECOL", "L")] == (None, None)
    assert rows[("BADDATES", "L")] == (None, None)
    assert rows[("BROKEN", "L")] == (None, "OSError: corrupt parquet")


def test_tool_builds_report_from_the_cache_scan(monkeypatch):
    monkeypatch.setattr(tools, "scan_cache", lambda: [_row("OLD", "L", "2026-01-01"), _row("NEW", "L", "2026-09-29")])

    report = tools.get_data_freshness(min_age_days=7, as_of="2026-09-30")

    assert _tickers(report["stale"]) == ["OLD"]
    assert report["as_of"] == "2026-09-30"


def test_tool_defaults_to_seven_days_and_today(monkeypatch):
    monkeypatch.setattr(tools, "scan_cache", lambda: [])

    report = tools.get_data_freshness()

    assert report["min_age_days"] == 7
    assert report["as_of"] == dt.date.today().isoformat()


def test_tool_reports_bad_threshold_and_bad_date_as_tool_errors(monkeypatch):
    monkeypatch.setattr(tools, "scan_cache", lambda: [])

    with pytest.raises(ToolError, match="min_age_days must be a non-negative integer"):
        tools.get_data_freshness(min_age_days=-1)
    with pytest.raises(ToolError, match=r"as_of must be an ISO date.*30/09/2026"):
        tools.get_data_freshness(as_of="30/09/2026")


def test_tool_reports_cache_errors_as_tool_errors(monkeypatch):
    def boom():
        raise FileNotFoundError("no cache root")

    monkeypatch.setattr(tools, "scan_cache", boom)

    with pytest.raises(ToolError, match="get_data_freshness failed: no cache root"):
        tools.get_data_freshness()


def test_tool_does_not_swallow_unexpected_bugs(monkeypatch):
    def bug():
        raise KeyError("programming error")

    monkeypatch.setattr(tools, "scan_cache", bug)

    with pytest.raises(KeyError):
        tools.get_data_freshness()


def test_tool_treats_a_blank_as_of_as_omitted_like_the_other_tools(monkeypatch):
    """Clients often send "" for an unused optional; get_portfolio etc. treat it as omitted."""
    monkeypatch.setattr(tools, "scan_cache", lambda: [])

    assert tools.get_data_freshness(as_of="")["as_of"] == dt.date.today().isoformat()


def test_scan_cache_never_triggers_a_live_fetch(monkeypatch):
    import backend.timeseries.cache as cache

    def forbidden(*args, **kwargs):
        raise AssertionError("scan_cache must only read the cache, never fetch")

    for name in (
        "load_meta_timeseries_range",
        "load_meta_timeseries",
        "load_yahoo_timeseries",
        "load_stooq_timeseries",
    ):
        monkeypatch.setattr(cache, name, forbidden)
    monkeypatch.setattr(cache, "list_cached_meta_tickers", lambda: [("AAA", "L")])
    monkeypatch.setattr(cache, "load_cached_meta_timeseries_full", lambda t, e: pd.DataFrame({"Date": ["2026-09-10"]}))

    assert freshness.scan_cache() == [("AAA", "L", dt.date(2026, 9, 10), None)]


def test_float_min_age_days_works_through_the_real_tool_boundary(monkeypatch):
    """JSON clients may send 7.0; the tool schema must accept it and the tool must use it."""
    import anyio

    monkeypatch.setattr(tools, "scan_cache", lambda: [_row("OLD", "L", "2026-09-01")])

    async def scenario():
        return await tools.mcp.call_tool("get_data_freshness", {"min_age_days": 7.0, "as_of": "2026-09-30"})

    result = anyio.run(scenario)

    assert "OLD" in str(result)
    assert "'min_age_days': 7" in str(result) or '"min_age_days": 7' in str(result)


# --- held / unheld split (#215) -------------------------------------------------


def test_held_flag_and_held_stale_count_with_held_series_first():
    rows = [
        _row("ABC", "L", "2024-03-01"),  # unheld, very stale
        _row("GBPUSD", "FX", "2025-08-10"),  # unheld FX
        _row("AAPL", "N", "2026-09-20"),  # held, 10 days
        _row("VWRL", "L", "2026-09-01"),  # held, 29 days
        _row("GSK", "L", "2026-09-29"),  # held but fresh
    ]

    report = freshness.build_report(rows, 7, AS_OF, held_tickers=["AAPL.N", "VWRL.L", "GSK.L"])

    assert [(e["ticker"], e["held"]) for e in report["stale"]] == [
        ("VWRL", True),
        ("AAPL", True),
        ("ABC", False),
        ("GBPUSD", False),
    ]
    assert report["count"] == 4
    assert report["held_stale_count"] == 2
    assert report["held_known"] is True


def test_held_match_requires_the_same_exchange():
    rows = [_row("AAPL", "N", "2026-09-01"), _row("AAPL", "L", "2026-09-01")]

    report = freshness.build_report(rows, 7, AS_OF, held_tickers=["AAPL.N"])

    assert {(e["exchange"], e["held"]) for e in report["stale"]} == {("N", True), ("L", False)}
    assert report["held_stale_count"] == 1


@pytest.mark.parametrize("holding", ["aapl.n", " AAPL.N ", "AAPL"])
def test_held_match_is_case_insensitive_and_bare_ticker_matches_any_exchange(holding):
    report = freshness.build_report([_row("AAPL", "N", "2026-09-01")], 7, AS_OF, held_tickers=[holding])

    assert report["stale"][0]["held"] is True


def test_dotted_symbols_split_on_the_last_dot():
    assert freshness.parse_held_ticker("BRK.B.N") == ("BRK.B", "N")
    assert freshness.parse_held_ticker("VWRL.L") == ("VWRL", "L")
    assert freshness.parse_held_ticker("VWRL") == ("VWRL", None)
    assert freshness.parse_held_ticker("  ") is None
    report = freshness.build_report([_row("BRK.B", "N", "2026-09-01")], 7, AS_OF, held_tickers=["BRK.B.N"])
    assert report["stale"][0]["held"] is True


def test_held_flag_on_every_bucket():
    rows = [
        _row("NODATA", "L", None),
        _row("FUTURE", "L", "2027-01-01"),
        _row("BROKEN", "L", None, error="OSError: corrupt parquet"),
    ]

    report = freshness.build_report(rows, 7, AS_OF, held_tickers=["NODATA.L", "FUTURE.L", "BROKEN.L"])

    for bucket in ("no_data", "future_dated", "unreadable"):
        assert [e["held"] for e in report[bucket]] == [True]
    assert report["held_stale_count"] == 0


def test_held_defaults_to_false_and_unknown_when_not_provided():
    report = freshness.build_report([_row("AAPL", "N", "2026-09-01")], 7, AS_OF)

    assert report["stale"][0]["held"] is False
    assert report["held_stale_count"] == 0
    assert report["held_known"] is False


def test_empty_held_set_is_known_but_holds_nothing():
    report = freshness.build_report([_row("AAPL", "N", "2026-09-01")], 7, AS_OF, held_tickers=[])

    assert report["stale"][0]["held"] is False
    assert report["held_known"] is True


def test_held_tickers_from_portfolios_skips_closed_and_malformed_holdings():
    portfolios = [
        {
            "owner": "alice",
            "accounts": [
                {"holdings": [{"ticker": "VWRL.L", "units": 25}, {"ticker": "SOLD.L", "units": 0}]},
                {"holdings": [{"ticker": "AAPL.N", "units": 1.5}, {"units": 3}, {"ticker": "  "}, "junk"]},
                "not-an-account",
                {"holdings": None},
            ],
        },
        {
            "owner": "bob",
            "accounts": [
                {
                    "holdings": [
                        {"ticker": "GSK.L"},
                        {"ticker": "NONE.L", "units": None},
                        {"ticker": "TEXT.L", "units": "5"},
                        {"ticker": "BOOL.L", "units": True},
                        {"ticker": "NAN.L", "units": float("nan")},
                        {"ticker": "NEG.L", "units": -2},
                    ]
                }
            ],
        },
        {"owner": "carol"},
    ]

    assert freshness.held_tickers_from_portfolios(portfolios) == {"VWRL.L", "AAPL.N"}


def test_tool_flags_held_series_from_current_holdings(monkeypatch):
    monkeypatch.setattr(tools, "scan_cache", lambda: [_row("AAPL", "N", "2026-09-01"), _row("ABC", "L", "2024-01-01")])
    monkeypatch.setattr(
        tools,
        "list_portfolios",
        lambda: [{"owner": "alice", "accounts": [{"holdings": [{"ticker": "AAPL.N", "units": 10}]}]}],
    )

    report = tools.get_data_freshness(min_age_days=7, as_of="2026-09-30")

    assert [(e["ticker"], e["held"]) for e in report["stale"]] == [("AAPL", True), ("ABC", False)]
    assert report["held_stale_count"] == 1
    assert report["held_known"] is True
    assert "held_lookup_error" not in report


def test_tool_still_reports_when_holdings_cannot_be_loaded(monkeypatch):
    def boom():
        raise FileNotFoundError("no accounts root")

    monkeypatch.setattr(tools, "scan_cache", lambda: [_row("AAPL", "N", "2026-09-01")])
    monkeypatch.setattr(tools, "list_portfolios", boom)

    report = tools.get_data_freshness(min_age_days=7, as_of="2026-09-30")

    assert _tickers(report["stale"]) == ["AAPL"]
    assert report["stale"][0]["held"] is False
    assert report["held_known"] is False
    assert report["held_lookup_error"] == "FileNotFoundError: no accounts root"


@pytest.mark.parametrize("exc", [KeyError("accounts"), TypeError("bad shape"), AttributeError("no get")])
def test_tool_still_reports_when_account_structure_is_malformed(monkeypatch, exc):
    def malformed():
        raise exc

    monkeypatch.setattr(tools, "scan_cache", lambda: [_row("AAPL", "N", "2026-09-01")])
    monkeypatch.setattr(tools, "list_portfolios", malformed)

    report = tools.get_data_freshness(min_age_days=7, as_of="2026-09-30")

    assert _tickers(report["stale"]) == ["AAPL"]
    assert report["held_known"] is False
    assert report["held_lookup_error"].startswith(type(exc).__name__ + ":")
