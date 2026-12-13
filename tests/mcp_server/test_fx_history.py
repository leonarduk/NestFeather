import datetime as dt

import pandas as pd
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from nestfeather_advanced.mcp_server import fx_tools
from nestfeather_advanced.mcp_server.fx_tools import get_fx_history

EUR_ROWS = [("2008-01-02", 0.7426), ("2008-01-03", 0.7450), ("2009-01-05", 0.9266)]


def _frame(rows):
    return pd.DataFrame({"Date": pd.to_datetime([d for d, _ in rows]), "Rate": [r for _, r in rows]})


@pytest.fixture
def store(monkeypatch):
    """A fake FX store honouring the loader contract (inclusive dates, empty for GBP/unknown)."""
    data = {"EUR": _frame(EUR_ROWS), "USD": _frame([("2008-01-02", 0.5000), ("2008-01-03", 0.5050)])}
    calls = []

    def fake_load(curr, start=None, end=None):
        calls.append((curr, start, end))
        frame = data.get(curr, pd.DataFrame(columns=["Date", "Rate"]))
        if frame.empty:
            return frame
        days = frame["Date"].dt.date
        keep = (days >= (start or dt.date.min)) & (days <= (end or dt.date.max))
        return frame.loc[keep].reset_index(drop=True)

    monkeypatch.setattr(fx_tools, "load_fx_history", fake_load)
    return calls


def test_rates_are_labelled_gbp_per_unit(store):
    result = get_fx_history(["eur"])
    (eur,) = result["currencies"]
    assert eur["currency"] == "EUR"
    assert eur["gbp_per_unit"][0] == {"date": "2008-01-02", "rate": 0.7426}
    assert "units_per_gbp" not in eur["gbp_per_unit"][0]
    assert "GBP per 1 unit" in result["direction"]
    assert (eur["first_date"], eur["last_date"], eur["rows"], eur["truncated"]) == (
        "2008-01-02",
        "2009-01-05",
        3,
        False,
    )


def test_inverse_only_on_request_and_labelled(store):
    row = get_fx_history(["EUR"], include_inverse=True)["currencies"][0]["gbp_per_unit"][0]
    assert row["rate"] == 0.7426
    assert row["units_per_gbp"] == round(1 / 0.7426, 6)


def test_float32_noise_is_rounded(monkeypatch):
    frame = pd.DataFrame({"Date": pd.to_datetime(["2008-01-02"]), "Rate": pd.Series([0.7426], dtype="float32")})
    monkeypatch.setattr(fx_tools, "load_fx_history", lambda curr, start=None, end=None: frame)
    assert get_fx_history(["EUR"])["currencies"][0]["gbp_per_unit"][0]["rate"] == 0.7426


def test_dates_are_passed_to_the_loader_and_filter(store):
    result = get_fx_history(["EUR"], "2009-01-01", "2009-01-10")
    assert store == [("EUR", dt.date(2009, 1, 1), dt.date(2009, 1, 10))]
    assert result["currencies"][0]["gbp_per_unit"] == [{"date": "2009-01-05", "rate": 0.9266}]


def test_truncation_keeps_latest_rows(store):
    eur = get_fx_history(["EUR"], max_rows=2)["currencies"][0]
    assert [r["date"] for r in eur["gbp_per_unit"]] == ["2008-01-03", "2009-01-05"]
    assert (eur["rows"], eur["total_rows"], eur["truncated"]) == (2, 3, True)
    assert "latest 2 of 3" in eur["note"]


def test_missing_currency_is_listed_not_an_error(store):
    result = get_fx_history(["USD", "JPY", "EUR"], "2009-01-01")
    assert [c["currency"] for c in result["currencies"]] == ["EUR"]
    assert result["missing"] == ["USD", "JPY"]


def test_gbp_is_constant_one(store):
    result = get_fx_history(["GBP", "gbp"])
    (gbp,) = result["currencies"]
    assert gbp["gbp_per_unit_constant"] == 1.0
    assert gbp["gbp_per_unit"] == [] and gbp["rows"] == 0
    assert result["missing"] == []
    assert store == []  # no store read for the base currency


@pytest.mark.parametrize("currencies", [[], ["EURO"], ["E1R"], [""], ["US"], [None]])
def test_bad_codes_are_tool_errors(store, currencies):
    with pytest.raises(ToolError):
        get_fx_history(currencies)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"start_date": "2008-13-01"},
        {"end_date": "yesterday"},
        {"start_date": "2009-01-02", "end_date": "2009-01-01"},
        {"max_rows": 0},
        {"max_rows": fx_tools.MAX_ROWS_LIMIT + 1},
        {"max_rows": "2000"},
        {"max_rows": None},
        {"max_rows": True},
    ],
)
def test_bad_arguments_are_tool_errors(store, kwargs):
    with pytest.raises(ToolError):
        get_fx_history(["EUR"], **kwargs)


def test_too_many_currencies(store):
    codes = [f"A{chr(65 + i)}C" for i in range(fx_tools.MAX_CURRENCIES + 1)]
    with pytest.raises(ToolError, match="at most"):
        get_fx_history(codes)


def test_blank_dates_mean_unbounded(store):
    get_fx_history(["EUR"], " ", "")
    assert store == [("EUR", None, None)]


def test_unusable_stored_rows_are_skipped(monkeypatch):
    frame = pd.DataFrame(
        {
            "Date": pd.to_datetime(["2008-01-02", None, "2008-01-04", "2008-01-07"]),
            "Rate": [0.7426, 0.75, float("nan"), 0.0],
        }
    )
    monkeypatch.setattr(fx_tools, "load_fx_history", lambda curr, start=None, end=None: frame)
    eur = get_fx_history(["EUR"], include_inverse=True)["currencies"][0]
    assert eur["gbp_per_unit"] == [{"date": "2008-01-02", "rate": 0.7426, "units_per_gbp": round(1 / 0.7426, 6)}]
    assert (eur["rows"], eur["total_rows"]) == (1, 1)


def test_a_store_with_only_unusable_rows_is_missing(monkeypatch):
    frame = pd.DataFrame({"Date": pd.to_datetime(["2008-01-02"]), "Rate": [float("nan")]})
    monkeypatch.setattr(fx_tools, "load_fx_history", lambda curr, start=None, end=None: frame)
    result = get_fx_history(["EUR"])
    assert result["currencies"] == [] and result["missing"] == ["EUR"]
