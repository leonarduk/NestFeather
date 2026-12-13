import datetime as dt
import math

import anyio
import pandas as pd
import pytest
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from nestfeather_advanced.mcp_server import credit_spreads_tools, tools
from nestfeather_advanced.mcp_server.credit_spreads_tools import get_credit_spreads, series_names
from nestfeather_advanced.mcp_server.tool_switches import TOOLSET_OF

TODAY = dt.date(2026, 10, 10)

# Baa-10y: a year and a quarter of history; 13 and 52 weeks before 2026-10-08 are
# 2026-07-09 and 2025-10-09, so the change uses the value on or before each.
STORED = {
    "BAA10Y": [
        ("2025-07-01", 2.00),
        ("2025-10-08", 1.90),
        ("2026-07-08", 1.60),
        ("2026-10-01", 1.49),
        ("2026-10-02", 1.47),
        ("2026-10-08", 1.48),
    ],
    "AAA10Y": [("2026-10-01", 0.70), ("2026-10-02", 0.72)],
    "BAMLH0A0HYM2": [("2026-10-01", 2.80), ("2026-10-02", 2.85), ("2026-10-08", 2.90)],
    "BAMLC0A0CM": [("2026-10-01", 0.75), ("2026-10-08", 0.74)],
    "BAMLHE00EHYIOAS": [("2026-10-01", 2.95), ("2026-10-08", 3.00)],
}


def _fake_series(code, start=None, end=None):
    rows = STORED.get(code, [])
    frame = pd.DataFrame(
        {
            "Date": pd.to_datetime([d for d, _ in rows]).astype("datetime64[ms]"),
            "Value": [v for _, v in rows],
            "Series": code,
            "Units": "percent",
            "Source": "FRED",
        }
    )
    if start is not None:
        frame = frame[frame["Date"] >= pd.Timestamp(start)]
    if end is not None:
        frame = frame[frame["Date"] <= pd.Timestamp(end)]
    return frame.reset_index(drop=True)


@pytest.fixture
def calls(monkeypatch):
    seen = {"rates": [], "series": []}

    def fake_series(code, start=None, end=None):
        seen["series"].append((code, start, end))
        return _fake_series(code, start, end)

    def fake_rates(codes=None, start=None, end=None):
        seen["rates"].append((list(codes), start, end))
        wide = pd.DataFrame({"Date": pd.Series(dtype="datetime64[ms]")})
        for code in codes:
            part = _fake_series(code, start, end)[["Date", "Value"]].rename(columns={"Value": code})
            wide = wide.merge(part, on="Date", how="outer")
        return wide.sort_values("Date").reset_index(drop=True)

    monkeypatch.setattr(credit_spreads_tools, "load_fred_series", fake_series)
    monkeypatch.setattr(credit_spreads_tools, "load_fred_rates", fake_rates)
    monkeypatch.setattr(credit_spreads_tools, "_today", lambda: TODAY)
    return seen


def test_names_cover_every_backend_series():
    assert series_names() == {
        "baa_10y": "BAA10Y",
        "aaa_10y": "AAA10Y",
        "us_high_yield": "BAMLH0A0HYM2",
        "us_investment_grade": "BAMLC0A0CM",
        "euro_high_yield": "BAMLHE00EHYIOAS",
    }


def test_default_is_all_five_series_over_last_365_days(calls):
    result = get_credit_spreads()
    assert calls["rates"] == [(list(STORED), dt.date(2025, 10, 10), TODAY)]
    assert result["start_date"] == "2025-10-10" and result["end_date"] == "2026-10-10"
    assert list(result["series"]) == list(series_names())
    assert list(result["latest"]) == list(series_names())
    assert result["units"] == "percent" and result["source"] == "FRED"
    assert all(entry["value"] is not None and entry["percentile"] is not None for entry in result["latest"].values())


def test_latest_has_value_changes_percentile_and_history_start(calls):
    result = get_credit_spreads(series=["baa_10y"])
    assert result["latest"]["baa_10y"] == {
        "value": 1.48,
        "date": "2026-10-08",
        "change_13w_pp": pytest.approx(-0.12),
        "change_52w_pp": pytest.approx(-0.42),
        "percentile": pytest.approx(33.3),
        "history_start": "2025-07-01",
        "code": "BAA10Y",
        "units": "percent",
        "source": "FRED",
    }
    # Changes and percentile use the whole stored history up to end_date, not just the window.
    assert ("BAA10Y", None, TODAY) in calls["series"]
    assert "note" not in result


def test_changes_are_null_when_the_history_is_too_short(calls):
    result = get_credit_spreads(series=["aaa_10y"])
    latest = result["latest"]["aaa_10y"]
    assert latest["change_13w_pp"] is None and latest["change_52w_pp"] is None
    assert latest["percentile"] == 100.0


def test_ice_series_carry_the_short_history_note(calls):
    result = get_credit_spreads(series=["us_high_yield"])
    assert result["note"] == credit_spreads_tools.SHORT_HISTORY_NOTE
    assert "3 years" in result["note"]


def test_names_and_codes_resolve_and_duplicates_collapse(calls):
    result = get_credit_spreads(series=["bamlc0a0cm", "US_INVESTMENT_GRADE", "BAA10Y"])
    assert calls["rates"][0][0] == ["BAMLC0A0CM", "BAA10Y"]
    assert list(result["series"]) == ["us_investment_grade", "baa_10y"]
    assert result["series"]["baa_10y"]["description"].startswith("Moody's Baa")


def test_missing_values_are_null_not_zero(calls):
    result = get_credit_spreads(series=["baa_10y", "aaa_10y"], start_date="2026-10-01", end_date="2026-10-08")
    last = result["rows"][-1]
    assert last == {"date": "2026-10-08", "baa_10y": 1.48, "aaa_10y": None}
    assert not any(isinstance(v, float) and math.isnan(v) for row in result["rows"] for v in row.values())


def test_series_with_nothing_stored_is_reported_not_zero(calls, monkeypatch):
    monkeypatch.setitem(STORED, "AAA10Y", [])
    result = get_credit_spreads(series=["baa_10y", "aaa_10y"])
    assert result["no_data"] == ["aaa_10y"]
    latest = result["latest"]["aaa_10y"]
    assert latest["value"] is None and latest["date"] is None and latest["percentile"] is None
    assert latest["change_13w_pp"] is None and latest["history_start"] is None


def test_rows_are_capped_to_the_most_recent(calls, monkeypatch):
    days = pd.date_range("2020-01-01", periods=credit_spreads_tools.MAX_ROWS + 5, freq="D")
    monkeypatch.setitem(STORED, "BAA10Y", [(d.date().isoformat(), 1.5) for d in days])
    result = get_credit_spreads(series=["baa_10y"], start_date="2020-01-01", end_date="2026-10-10")
    assert result["total_count"] == credit_spreads_tools.MAX_ROWS + 5
    assert result["returned"] == len(result["rows"]) == credit_spreads_tools.MAX_ROWS
    assert result["truncated"] is True
    assert result["rows"][0]["date"] == days[5].date().isoformat()
    assert result["rows"][-1]["date"] == days[-1].date().isoformat()


@pytest.mark.parametrize(
    "kwargs, message",
    [
        ({"series": ["cds"]}, "unknown series"),
        ({"series": []}, "at least one"),
        ({"series": [3]}, "array of strings"),
        ({"start_date": "10/10/2026"}, "start_date must be an ISO date"),
        ({"end_date": "2026-13-01"}, "end_date must be an ISO date"),
        ({"start_date": "2026-10-02", "end_date": "2026-10-01"}, "after end_date"),
    ],
)
def test_bad_input_is_a_tool_error(calls, kwargs, message):
    with pytest.raises(ToolError, match=message):
        get_credit_spreads(**kwargs)
    assert calls["rates"] == []


def test_tool_is_registered_in_the_market_toolset():
    listed = {tool.name: tool for tool in anyio.run(MCPServer.list_tools, tools.mcp)}
    tool = listed["get_credit_spreads"]
    assert set(tool.input_schema["properties"]) == {"series", "start_date", "end_date"}
    assert "credit" in tool.description
    assert TOOLSET_OF["get_credit_spreads"] == "market"


def test_an_empty_store_gives_an_empty_answer_without_fetching(tmp_path, monkeypatch):
    """The real backend loaders, before any refresh has stored a series: no rows, nulls, no network."""
    from backend.timeseries import fred_series

    monkeypatch.setattr(fred_series, "fred_series_path", lambda code: str(tmp_path / f"{code}.parquet"))
    monkeypatch.setattr(fred_series, "fetch_fred_csv", lambda *_a, **_k: pytest.fail("the tool must not fetch"))
    monkeypatch.setattr(credit_spreads_tools, "_today", lambda: TODAY)

    result = get_credit_spreads()

    assert result["rows"] == [] and result["total_count"] == 0
    assert result["no_data"] == list(series_names())
    assert all(entry["value"] is None and entry["percentile"] is None for entry in result["latest"].values())
