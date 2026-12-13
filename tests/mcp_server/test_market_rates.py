import datetime as dt
import math

import anyio
import pandas as pd
import pytest
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from nestfeather_advanced.mcp_server import market_rates_tools, tools
from nestfeather_advanced.mcp_server.market_rates_tools import get_market_rates, series_names

TODAY = dt.date(2026, 10, 5)

# Stored observations per code; gilt yields lag Bank Rate by a day at the end.
STORED = {
    "IUDBEDR": [("2026-09-30", 3.75), ("2026-10-01", 3.75), ("2026-10-02", 3.75)],
    "IUDSNPY": [("2026-09-30", 4.10), ("2026-10-01", 4.12)],
    "IUDMNPY": [("2026-09-30", 5.35), ("2026-10-01", 5.3665)],
    "IUDLNPY": [("2026-09-30", 5.80), ("2026-10-01", 5.82)],
}


def _stored(code):
    rows = STORED.get(code, [])
    return pd.DataFrame(
        {
            "Date": pd.to_datetime([d for d, _ in rows]).astype("datetime64[ms]"),
            "Value": [v for _, v in rows],
            "Series": code,
            "Units": "percent",
            "Source": "Bank of England IADB",
        }
    )


def _fake_series(code, start=None, end=None):
    frame = _stored(code)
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

    monkeypatch.setattr(market_rates_tools, "load_boe_series", fake_series)
    monkeypatch.setattr(market_rates_tools, "load_boe_rates", fake_rates)
    monkeypatch.setattr(market_rates_tools, "_today", lambda: TODAY)
    return seen


def test_names_derive_from_backend_registry():
    assert series_names() == {
        "bank_rate": "IUDBEDR",
        "gilt_5y": "IUDSNPY",
        "gilt_10y": "IUDMNPY",
        "gilt_20y": "IUDLNPY",
    }


def test_default_is_all_series_over_last_365_days(calls):
    result = get_market_rates()
    assert calls["rates"] == [(["IUDBEDR", "IUDSNPY", "IUDMNPY", "IUDLNPY"], dt.date(2025, 10, 5), TODAY)]
    assert result["start_date"] == "2025-10-05" and result["end_date"] == "2026-10-05"
    assert list(result["series"]) == ["bank_rate", "gilt_5y", "gilt_10y", "gilt_20y"]
    assert result["units"] == "percent" and result["source"] == "Bank of England IADB"


def test_friendly_names_map_to_codes_with_provenance(calls):
    result = get_market_rates(series=["bank_rate", "GILT_10Y"])
    assert calls["rates"][0][0] == ["IUDBEDR", "IUDMNPY"]
    assert result["series"]["bank_rate"] == {
        "code": "IUDBEDR",
        "description": "Official Bank Rate",
        "tenor_years": None,
        "units": "percent",
        "source": "Bank of England IADB",
    }
    assert result["series"]["gilt_10y"]["tenor_years"] == 10
    assert set(result["rows"][0]) == {"date", "bank_rate", "gilt_10y"}


def test_codes_pass_through_and_duplicates_collapse(calls):
    result = get_market_rates(series=["iudlnpy", "gilt_20y", "IUDBEDR"])
    assert calls["rates"][0][0] == ["IUDLNPY", "IUDBEDR"]
    assert list(result["series"]) == ["gilt_20y", "bank_rate"]


def test_latest_gives_each_series_value_date_and_code(calls):
    result = get_market_rates(start_date="2026-10-02", end_date="2026-10-04")
    assert result["latest"]["bank_rate"] == {
        "value": 3.75,
        "date": "2026-10-02",
        "code": "IUDBEDR",
        "units": "percent",
        "source": "Bank of England IADB",
    }
    # The 10y yield last published before the window; latest still reports it.
    assert result["latest"]["gilt_10y"]["value"] == 5.3665
    assert result["latest"]["gilt_10y"]["date"] == "2026-10-01"
    assert ("IUDMNPY", None, dt.date(2026, 10, 4)) in calls["series"]


def test_missing_values_are_null_not_zero(calls):
    result = get_market_rates(start_date="2026-09-30", end_date="2026-10-02")
    last = result["rows"][-1]
    assert last["date"] == "2026-10-02"
    assert last["bank_rate"] == 3.75
    assert last["gilt_10y"] is None and last["gilt_5y"] is None
    assert not any(isinstance(v, float) and math.isnan(v) for row in result["rows"] for v in row.values())


def test_series_with_nothing_stored_is_reported_not_zero(calls, monkeypatch):
    monkeypatch.setitem(STORED, "IUDLNPY", [])
    result = get_market_rates(start_date="2026-09-30", end_date="2026-10-02")
    assert result["no_data"] == ["gilt_20y"]
    assert all(row["gilt_20y"] is None for row in result["rows"])
    assert result["latest"]["gilt_20y"]["value"] is None and result["latest"]["gilt_20y"]["date"] is None


def test_rows_are_capped_with_truncated_and_total(calls, monkeypatch):
    days = pd.date_range("2020-01-01", periods=market_rates_tools.MAX_ROWS + 5, freq="D")
    monkeypatch.setitem(STORED, "IUDBEDR", [(d.date().isoformat(), 0.1) for d in days])
    result = get_market_rates(series=["bank_rate"], start_date="2020-01-01", end_date="2026-10-05")
    assert result["total_count"] == market_rates_tools.MAX_ROWS + 5
    assert result["returned"] == len(result["rows"]) == market_rates_tools.MAX_ROWS
    assert result["truncated"] is True
    # The most recent MAX_ROWS rows are kept, still oldest first.
    assert result["rows"][0]["date"] == days[5].date().isoformat()
    assert result["rows"][-1]["date"] == days[-1].date().isoformat()


def test_untruncated_window(calls):
    result = get_market_rates(start_date="2026-09-30", end_date="2026-10-02")
    assert result["total_count"] == result["returned"] == 3
    assert result["truncated"] is False


@pytest.mark.parametrize(
    "kwargs, message",
    [
        ({"series": ["base_rate"]}, "unknown series"),
        ({"series": []}, "at least one"),
        ({"series": [3]}, "array of strings"),
        ({"start_date": "05/10/2026"}, "start_date must be an ISO date"),
        ({"end_date": "2026-13-01"}, "end_date must be an ISO date"),
        ({"start_date": "2026-10-02", "end_date": "2026-10-01"}, "after end_date"),
    ],
)
def test_bad_input_is_a_tool_error(calls, kwargs, message):
    with pytest.raises(ToolError, match=message):
        get_market_rates(**kwargs)
    assert calls["rates"] == []


def test_tool_is_registered_without_internal_params():
    listed = {tool.name: tool for tool in anyio.run(MCPServer.list_tools, tools.mcp)}
    tool = listed["get_market_rates"]
    assert set(tool.input_schema["properties"]) == {"series", "start_date", "end_date"}
    assert "Bank of England" in tool.description


def test_an_empty_store_gives_an_empty_answer_not_an_error(tmp_path, monkeypatch):
    """The real backend loaders, before any refresh has stored a series: no rows, nulls, no exception."""
    from backend.timeseries import boe_rates

    monkeypatch.setattr(boe_rates, "boe_series_path", lambda code: str(tmp_path / f"{code}.parquet"))
    monkeypatch.setattr(market_rates_tools, "_today", lambda: TODAY)

    result = get_market_rates()

    assert result["rows"] == [] and result["total_count"] == 0
    assert result["no_data"] == list(series_names())
    assert all(entry["value"] is None and entry["date"] is None for entry in result["latest"].values())
