"""get_data_coverage (#407), against mocked cache reads."""

import pandas as pd
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from nestfeather_advanced.mcp_server import coverage_tools
from nestfeather_advanced.mcp_server.coverage_tools import get_data_coverage, series_coverage

DATES = {
    ("VHYL", "L"): ["2016-07-19", "2016-07-20", "2016-07-25", "2016-07-26", "2016-07-26"],
    ("GLTL", "L"): ["2012-05-17", "2012-05-18"],
    ("EMPTY", "L"): [None],
}
PORTFOLIOS = [
    {
        "owner": "steve",
        "accounts": [{"holdings": [{"ticker": "VHYL.L", "units": 10}, {"ticker": "OLD.L", "units": 0}]}],
    },
    {"owner": "alex", "accounts": [{"holdings": [{"ticker": "GLTL.L", "units": 5}]}]},
]


@pytest.fixture
def fake(monkeypatch):
    reads = []

    def read_dates(symbol, exchange):
        reads.append((symbol, exchange))
        if symbol == "BAD":
            raise OSError("corrupt parquet")
        return pd.Series(pd.to_datetime(DATES[(symbol, exchange)]))

    def resolve(ticker):
        symbol, sep, exchange = ticker.upper().rpartition(".")
        return (symbol, exchange) if sep and symbol and exchange else None

    monkeypatch.setattr(coverage_tools, "_read_dates", read_dates)
    monkeypatch.setattr(coverage_tools, "resolve_series", resolve)
    monkeypatch.setattr(coverage_tools, "has_cached_meta_timeseries", lambda s, e: (s, e) in DATES or s == "BAD")
    monkeypatch.setattr(coverage_tools, "list_cached_meta_tickers", lambda: sorted(DATES))
    monkeypatch.setattr(coverage_tools, "list_portfolios", lambda: PORTFOLIOS)
    return reads


def test_series_coverage_first_last_rows_and_largest_gap():
    coverage = series_coverage(pd.Series(pd.to_datetime(DATES[("VHYL", "L")])))

    assert coverage == {
        "first_date": "2016-07-19",
        "last_date": "2016-07-26",
        "rows": 5,
        "largest_gap_days": 5,
        "largest_gap_from": "2016-07-20",
        "largest_gap_to": "2016-07-25",
    }


def test_series_coverage_single_row_and_no_dates():
    assert series_coverage(pd.Series(["2020-01-01"]))["largest_gap_days"] == 0
    assert series_coverage(pd.Series([None, "not a date"])) is None


def test_tickers_are_covered_in_request_order(fake):
    result = get_data_coverage(tickers=["GLTL.L", "VHYL.L", "gltl.l"])

    assert [s["ticker"] for s in result["series"]] == ["GLTL.L", "VHYL.L"]  # duplicates dropped
    assert result["series"][0]["first_date"] == "2012-05-17"
    assert result["count"] == 2


def test_missing_and_unresolvable_series_are_reported_not_raised(fake):
    result = get_data_coverage(tickers=["NOPE.L", "BARE", "EMPTY.L", "BAD.L"])

    assert result["count"] == 0
    assert result["missing"] == [
        {"ticker": "NOPE.L", "reason": "no cached series"},
        {"ticker": "BARE", "reason": "ticker does not resolve to a SYMBOL.EXCHANGE series"},
        {"ticker": "EMPTY.L", "reason": "cached series has no dated rows"},
    ]
    assert result["unreadable"] == [{"ticker": "BAD.L", "error": "OSError: corrupt parquet"}]
    assert ("NOPE", "L") not in fake  # a missing file is never read


def test_owner_covers_that_owners_held_tickers(fake):
    result = get_data_coverage(owner=" Steve ")

    assert [s["ticker"] for s in result["series"]] == ["VHYL.L"]  # OLD.L has zero units
    assert fake == [("VHYL", "L")]


def test_owner_and_tickers_are_combined(fake):
    result = get_data_coverage(tickers=["GLTL.L"], owner="steve")

    assert [s["ticker"] for s in result["series"]] == ["GLTL.L", "VHYL.L"]


def test_unknown_owner_is_an_error(fake):
    with pytest.raises(ToolError, match="unknown owner 'nobody'"):
        get_data_coverage(owner="nobody")


def test_no_arguments_covers_every_cached_series(fake):
    result = get_data_coverage()

    assert [s["ticker"] for s in result["series"]] == ["GLTL.L", "VHYL.L"]
    assert result["missing"] == [{"ticker": "EMPTY.L", "reason": "cached series has no dated rows"}]


@pytest.mark.parametrize("bad", [[], [""], "VHYL.L", [1]])
def test_bad_tickers_argument_is_an_error(fake, bad):
    with pytest.raises(ToolError, match="tickers must"):
        get_data_coverage(tickers=bad)


@pytest.mark.parametrize("empty", [[], [" "]])
def test_empty_tickers_with_an_owner_is_owner_only(fake, empty):
    result = get_data_coverage(tickers=empty, owner="steve")

    assert [s["ticker"] for s in result["series"]] == ["VHYL.L"]


def test_backend_failure_is_a_tool_error(fake, monkeypatch):
    def boom():
        raise FileNotFoundError("no accounts root")

    monkeypatch.setattr(coverage_tools, "list_portfolios", boom)
    with pytest.raises(ToolError, match="get_data_coverage failed: no accounts root"):
        get_data_coverage(owner="steve")


def test_read_dates_reads_only_the_date_column(monkeypatch):
    seen = {}

    def fake_read(path, columns=None):
        seen.update(path=path, columns=columns)
        return pd.DataFrame({"Date": pd.to_datetime(["2020-01-01"])})

    monkeypatch.setattr(coverage_tools.pd, "read_parquet", fake_read)
    monkeypatch.setattr(coverage_tools, "meta_timeseries_cache_path", lambda s, e: f"/cache/meta/{s}_{e}.parquet")

    assert list(coverage_tools._read_dates("VHYL", "L")) == [pd.Timestamp("2020-01-01")]
    assert seen == {"path": "/cache/meta/VHYL_L.parquet", "columns": ["Date"]}


def test_stored_span(fake):
    first, last = coverage_tools.stored_span("VHYL.L")
    assert (first.isoformat(), last.isoformat()) == ("2016-07-19", "2016-07-26")
    assert coverage_tools.stored_span("NOPE.L") is None
    assert coverage_tools.stored_span("EMPTY.L") is None  # a cached file whose only Date is null
    assert coverage_tools.stored_span("unresolvable") is None
