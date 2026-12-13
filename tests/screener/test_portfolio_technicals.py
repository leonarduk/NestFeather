from datetime import date

import numpy as np
import pandas as pd
import pytest

from nestfeather_advanced.screener import portfolio_technicals as pt
from nestfeather_advanced.screener.technicals import instrument_technicals

TODAY = date(2026, 10, 2)


def _account(*holdings):
    return {"account_type": "ISA", "holdings": [{"ticker": t, "units": u} for t, u in holdings]}


PORTFOLIOS = [
    {"owner": "alex", "accounts": [_account(("UP.L", 10), ("VWRL.L", 5), ("CASH.GBP", 100))]},
    {
        "owner": "lucy",
        "accounts": [
            _account(("up.l", 3), ("DOWN.N", 1), ("GONE.L", 0)),
            _account(("BAD.L", 2), ("EMPTY.L", 4), ("SHORT.L", 1)),
        ],
    },
]

META = {
    "UP.L": {"instrument_type": "EQUITY", "name": "Up plc", "exchange": "L"},
    "VWRL.L": {"instrumentType": "ETF", "name": "Vanguard FTSE All-World UCITS ETF", "exchange": "L"},
    "DOWN.N": {"instrumentType": "Equity", "name": "Down Inc", "exchange": "N"},
    "BAD.L": {"instrument_type": "EQUITY", "exchange": "L"},
    "EMPTY.L": {"instrument_type": "EQUITY", "exchange": "L"},
    "SHORT.L": {"instrument_type": "EQUITY", "exchange": "L"},
}


def _closes(values, end="2026-10-02"):
    return pd.Series(np.asarray(values, dtype=float), index=pd.bdate_range(end=end, periods=len(values)))


SERIES = {
    # Falls then rallies hard: uptrend, golden cross, overbought, at the 52-week high.
    "UP.L": _closes(np.r_[np.linspace(200, 100, 300), np.linspace(100, 260, 300)]),
    # Rises then falls hard: downtrend, death cross, oversold, at the 52-week low.
    "DOWN.N": _closes(np.r_[np.linspace(100, 200, 300), np.linspace(200, 80, 300)]),
    "VWRL.L": _closes(np.linspace(100, 120, 600)),
    "FTAL.L": _closes(np.linspace(100, 110, 600)),
    "VUSA.L": _closes(np.linspace(100, 115, 600)),
    # Sideways, and too short for the 200-day average or a 12-month return.
    "SHORT.L": _closes(100 + 5 * np.sin(np.linspace(0, 6 * np.pi, 60))),
}


def _screen(**kwargs):
    loads = []

    def load(ticker, days):
        loads.append(ticker)
        return SERIES.get(ticker, pd.Series(dtype=float))

    def technicals(ticker, **kw):
        if ticker == "BAD.L":
            raise RuntimeError("cache unreadable")
        return instrument_technicals(ticker, **kw)

    result = pt.portfolio_technicals_screen(
        PORTFOLIOS,
        technicals=technicals,
        load_prices=load,
        load_meta=lambda t: META.get(t, {}),
        today=TODAY,
        **kwargs,
    )
    return result, loads


def _tickers(result):
    return [row["ticker"] for row in result["results"]]


def test_accounts_for_every_held_ticker_and_includes_funds():
    result, _ = _screen()

    assert sorted(_tickers(result)) == ["DOWN.N", "SHORT.L", "UP.L", "VWRL.L"]
    assert result["no_data"] == [{"ticker": "EMPTY.L", "owners": ["lucy"], "instrument_type": "EQUITY"}]
    assert result["failed"] == [{"ticker": "BAD.L", "owners": ["lucy"], "error": "cache unreadable"}]
    assert result["filtered_out"] == []
    assert result["counts"]["held"] == 6
    assert result["counts"]["screened"] == 4
    assert result["owners"] == ["alex", "lucy"]
    up = next(row for row in result["results"] if row["ticker"] == "UP.L")
    assert up["owners"] == ["alex", "lucy"]
    assert up["trend"] == "uptrend" and up["cross_state"] == "golden" and up["rsi_zone"] == "overbought"
    assert up["benchmark"] == "FTAL.L"


def test_counts_tally_readings_before_filtering():
    result, _ = _screen(filters={"trend": "uptrend"})

    counts = result["counts"]
    assert counts["downtrend"] == 1
    # VWRL.L rises without a down day, so it is overbought alongside UP.L.
    assert counts["oversold"] == 1 and counts["overbought"] == 2
    assert counts["near_52w_low"] >= 1 and counts["near_52w_high"] >= 1
    assert counts["matched"] == len(result["results"])


def test_filters_keep_rows_meeting_every_condition():
    result, _ = _screen(filters={"trend": "downtrend", "rsi_zone": "oversold", "below_sma_200": True})

    assert _tickers(result) == ["DOWN.N"]
    assert set(result["filtered_out"]) == {"UP.L", "VWRL.L", "SHORT.L"}
    assert result["filters"] == {"trend": "downtrend", "rsi_zone": "oversold", "below_sma_200": True}


def test_a_missing_reading_never_matches_a_filter_on_it():
    # SHORT.L has no 200-day average, so neither side of the 200-day filter matches it.
    below, _ = _screen(filters={"below_sma_200": True})
    above, _ = _screen(filters={"above_sma_200": True})

    assert "SHORT.L" not in _tickers(below)
    assert "SHORT.L" not in _tickers(above)
    assert "DOWN.N" in _tickers(below) and "UP.L" in _tickers(above)


def test_numeric_bounds_filter_on_the_reading():
    result, _ = _screen(filters={"range_position_max": 0.1})

    assert _tickers(result) == ["DOWN.N"]


def test_sort_ascending_descending_and_missing_last():
    asc, _ = _screen(sort_by="excess_1y")
    desc, _ = _screen(sort_by="-excess_1y")

    assert _tickers(asc)[0] == "DOWN.N"
    assert _tickers(desc)[0] == "UP.L"
    # SHORT.L has no 12-month history, so it is last both ways.
    assert _tickers(asc)[-1] == "SHORT.L"
    assert _tickers(desc)[-1] == "SHORT.L"


def test_bond_fund_has_no_excess_so_it_never_skews_excess_filters_or_sorts():
    # A bond fund lagging the equity market by miles: compared with FTAL.L it
    # would top an excess_1y_max screen and sit first on an ascending sort.
    series = dict(
        SERIES, **{"GILT.L": _closes(np.linspace(100, 101, 600)), "FTAL.L": _closes(np.linspace(100, 160, 600))}
    )
    meta = dict(
        META, **{"GILT.L": {"instrumentType": "ETF", "name": "iShares Core UK Gilts UCITS ETF", "exchange": "L"}}
    )
    portfolios = [{"owner": "alex", "accounts": [_account(("UP.L", 1), ("DOWN.N", 1), ("GILT.L", 1))]}]

    def screen(**kwargs):
        return pt.portfolio_technicals_screen(
            portfolios,
            load_prices=lambda t, d: series.get(t, pd.Series(dtype=float)),
            load_meta=lambda t: meta.get(t, {}),
            today=TODAY,
            **kwargs,
        )

    asc = screen(sort_by="excess_1y")
    gilt = next(row for row in asc["results"] if row["ticker"] == "GILT.L")
    assert (gilt["benchmark"], gilt["benchmark_source"], gilt["asset_class"]) == (None, "none", "bond")
    assert gilt["excess_3m"] is None and gilt["excess_1y"] is None
    assert gilt["return_1y"] is not None
    assert any("No comparable benchmark" in w for w in gilt["warnings"])
    assert _tickers(asc)[-1] == "GILT.L"
    assert _tickers(screen(sort_by="-excess_1y"))[-1] == "GILT.L"
    lagging = screen(filters={"excess_1y_max": 0.0})
    assert "GILT.L" not in _tickers(lagging) and "GILT.L" in lagging["filtered_out"]


def test_limit_truncates_and_says_so():
    result, _ = _screen(sort_by="rsi", limit=2)

    assert len(result["results"]) == 2
    assert result["truncated"] is True
    assert result["counts"]["matched"] == 4


def test_each_series_is_loaded_once_per_screen():
    _, loads = _screen()

    assert loads.count("FTAL.L") == 1
    assert loads.count("VUSA.L") == 1


def test_owner_filter_uses_the_portfolio_spelling():
    result, _ = _screen(owners=["ALEX"])

    assert result["owners"] == ["alex"]
    assert sorted(_tickers(result)) == ["UP.L", "VWRL.L"]


@pytest.mark.parametrize(
    "filters, message",
    [
        ({"pe_max": 1}, "unknown filters"),
        ({"trend": "sideways"}, "filter trend must be one of"),
        ({"rsi_max": "30"}, "filter rsi_max must be a number"),
        ({"rsi_max": True}, "filter rsi_max must be a number"),
        ({"below_sma_200": 1}, "filter below_sma_200 must be true or false"),
        ({"below_sma_200": True, "above_sma_200": True}, "cannot both be true"),
    ],
)
def test_resolve_filters_rejects_bad_input(filters, message):
    with pytest.raises(ValueError, match=message):
        pt.resolve_filters(filters)


def test_resolve_filters_normalises_and_drops_nulls():
    assert pt.resolve_filters({"trend": " Downtrend ", "rsi_max": 30, "rsi_min": None}) == {
        "trend": "downtrend",
        "rsi_max": 30.0,
    }


def test_parse_sort():
    assert pt.parse_sort(None) == (None, False)
    assert pt.parse_sort("-excess_1y") == ("excess_1y", True)
    with pytest.raises(ValueError, match="unknown sort_by"):
        pt.parse_sort("price")


def test_rows_carry_the_return_basis_and_dividends_load_once_per_screen():
    calls = []

    def load_dividends(symbol, exchange):
        calls.append(symbol)
        return pd.Series(dtype=float) if symbol in {"UP", "FTAL"} else None

    result, _ = _screen(load_dividends=load_dividends)

    rows = {row["ticker"]: row for row in result["results"]}
    assert rows["UP.L"]["return_basis"] == "total"
    assert rows["UP.L"]["benchmark_return_basis"] == "total"
    assert rows["DOWN.N"]["return_basis"] == "price"
    assert calls.count("FTAL") == 1
