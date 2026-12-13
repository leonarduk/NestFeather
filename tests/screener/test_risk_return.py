"""Per-instrument risk/return and ``screen_risk_adjusted`` (leonarduk/NestFeather#724).

Every test replaces the stored-data loaders with small synthetic series, so nothing reads the
data root or the network.
"""

import math

import numpy as np
import pandas as pd
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from backend.config import config
from nestfeather_advanced.mcp_server import backtest_series
from nestfeather_advanced.mcp_server.risk_return_tools import screen_risk_adjusted
from nestfeather_advanced.screener import risk_return
from nestfeather_advanced.screener.risk_return import (
    instrument_risk_return,
    resolve_universe,
    risk_return_for_tickers,
    screen_risk_return,
    window_metrics,
)

END = pd.Timestamp("2026-10-09")
DAYS = pd.bdate_range("2014-01-01", END)


def noisy(annual=0.10, vol=0.15, seed=1, start="2014-01-01", level=100.0):
    """A deterministic random-walk price series with the given drift and daily volatility."""
    days = DAYS[DAYS >= pd.Timestamp(start)]
    rng = np.random.default_rng(seed)
    daily = rng.normal(annual / 252, vol / math.sqrt(252), len(days))
    return pd.Series(level * np.cumprod(1 + daily), index=days)


class Store:
    def __init__(self):
        self.closes = {}
        self.dividends = {}
        self.fx = {"USD": pd.Series(0.8, index=DAYS)}
        self.meta = {}
        self.bank_rate = pd.Series(2.0, index=DAYS)
        self.fetchable = {}
        self.broken = set()
        self.fetched = []


@pytest.fixture
def store(monkeypatch):
    data = Store()
    monkeypatch.setattr(
        backtest_series, "load_closes", lambda s, e: data.closes.get(f"{s}.{e}", pd.Series(dtype=float))
    )
    monkeypatch.setattr(
        backtest_series, "load_dividend_series", lambda s, e: data.dividends.get(f"{s}.{e}", pd.Series(dtype=float))
    )
    monkeypatch.setattr(backtest_series, "load_dividends_confirmed_from", lambda s, e: None)
    monkeypatch.setattr(backtest_series, "load_fx", lambda c: data.fx.get(c, pd.Series(dtype=float)))
    monkeypatch.setattr(
        backtest_series, "load_boe", lambda code: data.bank_rate if code == "IUDBEDR" else pd.Series(dtype=float)
    )
    monkeypatch.setattr(risk_return, "get_instrument_meta", lambda t: data.meta.get(t, {}))

    def fake_fetch(symbol, exchange, days):
        ticker = f"{symbol}.{exchange}"
        data.fetched.append(ticker)
        if ticker in data.broken:
            raise RuntimeError("provider timeout")
        if ticker in data.fetchable:
            data.closes[ticker] = data.fetchable[ticker]

    monkeypatch.setattr(risk_return, "load_meta_timeseries", fake_fetch)
    return data


def _gbp(result, ticker, years):
    row = next(r for r in result["rows"] if r["ticker"] == ticker)
    window = row["windows"][str(years)]
    return window and window["gbp"]


# -- metrics --


def test_window_metrics_match_an_independent_calculation():
    series = noisy()
    start = END - pd.DateOffset(years=5)
    got = window_metrics(series, start, END, risk_free=0.02)
    span = series[series.index >= series[series.index <= start].index[-1]]
    years = (span.index[-1] - span.index[0]).days / 365.25
    annual = (span.iloc[-1] / span.iloc[0]) ** (1 / years) - 1
    weekly = span.resample("W-FRI").last().pct_change().dropna()
    vol = weekly.std() * math.sqrt(52)
    assert got["return"] == pytest.approx(annual, abs=1e-4)
    assert got["volatility"] == pytest.approx(vol, abs=1e-4)
    assert got["sharpe"] == pytest.approx((annual - 0.02) / vol, abs=1e-3)
    assert got["max_drawdown"] == pytest.approx((span / span.cummax() - 1).min(), abs=1e-4)


def test_window_not_covered_when_history_starts_late():
    series = noisy(start="2022-01-03")
    assert window_metrics(series, END - pd.DateOffset(years=10), END, 0.02) is None
    assert window_metrics(series, END - pd.DateOffset(years=3), END, 0.02) is not None


def test_risk_free_is_mean_bank_rate(store):
    store.closes["AAA.L"] = noisy()
    store.bank_rate = pd.Series(np.where(DAYS < pd.Timestamp("2024-01-01"), 1.0, 5.0), index=DAYS)
    result = risk_return_for_tickers(["AAA.L"], years=[10])
    # Roughly 7.3 years at 1% and 2.7 at 5% over the 10 years to END.
    assert 0.018 < result["risk_free"]["10"] < 0.025


# -- currency --


def test_us_listing_converted_to_gbp_with_fx_drift(store):
    store.closes["SPY.N"] = noisy(seed=2)
    store.meta["SPY.N"] = {"currency": "USD", "name": "SPDR S&P 500"}
    # The pound strengthens steadily: GBP per USD falls 2% a year.
    store.fx["USD"] = pd.Series(0.8 * 0.98 ** ((DAYS - DAYS[0]).days / 365.25), index=DAYS)
    result = risk_return_for_tickers(["SPY.N"], years=[5])
    row = result["rows"][0]
    local, gbp = row["windows"]["5"]["local"], row["windows"]["5"]["gbp"]
    assert (1 + gbp["return"]) / (1 + local["return"]) == pytest.approx(0.98, abs=2e-3)
    assert row["currency"] == "USD" and row["currency_source"] == "metadata"
    assert row["name"] == "SPDR S&P 500"


def test_weekly_volatility_ignores_daily_fx_timing_noise(store):
    """A rate that zig-zags 1% day to day but not week to week barely moves weekly volatility."""
    store.closes["SPY.N"] = noisy(seed=3)
    store.closes["VUSA.L"] = noisy(seed=3)
    store.meta["SPY.N"] = {"currency": "USD"}
    zigzag = np.where(np.arange(len(DAYS)) % 2 == 0, 1.0, 1.01)
    store.fx["USD"] = pd.Series(0.8 * zigzag, index=DAYS)
    result = risk_return_for_tickers(["SPY.N", "VUSA.L"], years=[5])
    spy, vusa = _gbp(result, "SPY.N", 5), _gbp(result, "VUSA.L", 5)
    assert abs(spy["volatility"] - vusa["volatility"]) < 0.02


def test_unknown_currency_gives_local_figures_only(store):
    store.closes["XYZ.ZZ"] = noisy()
    row = risk_return_for_tickers(["XYZ.ZZ"], years=[3])["rows"][0]
    assert row["currency"] is None
    assert row["windows"]["3"]["gbp"] is None and row["windows"]["3"]["local"] is not None
    assert any("currency unknown" in note for note in row["notes"])


def test_exchange_default_currency_when_no_metadata(store):
    store.closes["QQQ.N"] = noisy()
    row = risk_return_for_tickers(["QQQ.N"], years=[3])["rows"][0]
    assert (row["currency"], row["currency_source"]) == ("USD", "exchange_default")


# -- cleaning and basis --


def test_pence_pound_switch_does_not_change_the_figures(store):
    clean = noisy(seed=4)
    switched = clean.copy()
    switched[switched.index < pd.Timestamp("2020-06-01")] *= 100  # quoted in pence before
    store.closes["CLN.L"] = clean
    store.closes["SWT.L"] = switched
    result = risk_return_for_tickers(["CLN.L", "SWT.L"], years=[10])
    assert _gbp(result, "SWT.L", 10) == _gbp(result, "CLN.L", 10)


def test_dividends_make_total_return(store):
    store.closes["DIV.L"] = pd.Series(100.0, index=DAYS) + noisy(annual=0.0, vol=0.01) - 100
    payments = pd.bdate_range("2014-03-03", END, freq="BQS")
    store.dividends["DIV.L"] = pd.Series(1.0, index=payments)
    row = risk_return_for_tickers(["DIV.L"], years=[10])["rows"][0]
    assert row["return_basis"] == "total"
    assert row["windows"]["10"]["gbp"]["return"] > 0.03  # ~4% a year of reinvested income


def test_no_dividend_record_is_price_basis_but_commodity_is_total(store):
    store.closes["SHR.L"] = noisy()
    store.closes["GLD.L"] = noisy()
    store.meta["GLD.L"] = {"asset_class": "commodity"}
    rows = {r["ticker"]: r for r in risk_return_for_tickers(["SHR.L", "GLD.L"], years=[5])["rows"]}
    assert rows["SHR.L"]["return_basis"] == "price"
    assert rows["GLD.L"]["return_basis"] == "total"


def test_stale_series_is_flagged(store):
    store.closes["NEW.L"] = noisy()
    store.closes["OLD.L"] = noisy()[:-30]
    rows = {r["ticker"]: r for r in risk_return_for_tickers(["NEW.L", "OLD.L"], years=[3])["rows"]}
    assert any("behind the newest" in n for n in rows["OLD.L"]["notes"])
    assert not any("behind the newest" in n for n in rows["NEW.L"]["notes"])


# -- missing and fetching --


def test_missing_tickers_are_listed_and_not_fetched_by_default(store):
    store.closes["AAA.L"] = noisy()
    result = risk_return_for_tickers(["AAA.L", "NOPE.L"], years=[3])
    assert result["missing"] == ["NOPE.L"]
    assert store.fetched == []


def test_fetch_missing_fetches_up_to_max_fetch(store, monkeypatch):
    monkeypatch.setattr(config, "offline_mode", False)
    store.fetchable = {"B1.L": noisy(seed=5), "B2.L": noisy(seed=6), "B3.L": noisy(seed=7)}
    result = risk_return_for_tickers(["B1.L", "B2.L", "B3.L"], years=[3], fetch_missing=True, max_fetch=2)
    assert sorted(result["fetched"]) == ["B1.L", "B2.L"]
    assert [r["ticker"] for r in result["rows"]] == ["B1.L", "B2.L"]
    assert result["missing"] == ["B3.L"]
    assert any("call again" in note for note in result["notes"])


def test_max_fetch_zero_fetches_nothing(store, monkeypatch):
    monkeypatch.setattr(config, "offline_mode", False)
    store.fetchable = {"B1.L": noisy(seed=5)}
    result = risk_return_for_tickers(["B1.L"], years=[3], fetch_missing=True, max_fetch=0)
    assert store.fetched == [] and result["fetched"] == []
    assert result["missing"] == ["B1.L"]
    assert any("1 ticker(s) were over max_fetch" in note for note in result["notes"])


def test_fetch_missing_does_nothing_offline(store, monkeypatch):
    monkeypatch.setattr(config, "offline_mode", True)
    store.fetchable = {"B1.L": noisy()}
    result = risk_return_for_tickers(["B1.L"], fetch_missing=True)
    assert store.fetched == [] and result["missing"] == ["B1.L"]
    assert result["notes"] == ["offline mode is on, so nothing was fetched"]


# -- screening --


def _three(store):
    store.closes["GOOD.L"] = noisy(annual=0.20, vol=0.10, seed=11)
    store.closes["MID.L"] = noisy(annual=0.10, vol=0.15, seed=12)
    store.closes["BAD.L"] = noisy(annual=-0.05, vol=0.30, seed=13)
    store.closes["YOUNG.L"] = noisy(annual=0.30, vol=0.10, seed=14, start="2022-01-03")


def test_screen_ranks_by_min_sharpe_and_skips_short_histories(store):
    _three(store)
    out = screen_risk_return(tickers=["BAD.L", "MID.L", "GOOD.L", "YOUNG.L"])
    assert [r["ticker"] for r in out["results"]] == ["GOOD.L", "MID.L", "BAD.L"]
    assert out["not_covered"] == 1 and out["rank_by"] == "min" and out["metrics_window"] == "10y"
    top = out["results"][0]
    assert top["rank_value"] == min(v for v in top["sharpe"].values())
    assert set(top["sharpe"]) == {"3y", "5y", "10y"}


def test_screen_single_window_includes_young_series(store):
    _three(store)
    out = screen_risk_return(tickers=["MID.L", "YOUNG.L"], rank_by="3y")
    assert out["results"][0]["ticker"] == "YOUNG.L"
    assert out["metrics_window"] == "3y"


def test_screen_filters_and_limit(store):
    _three(store)
    out = screen_risk_return(tickers=["BAD.L", "MID.L", "GOOD.L"], min_sharpe_value=0.0, limit=1)
    assert out["matched"] == 2 and [r["ticker"] for r in out["results"]] == ["GOOD.L"]
    deep = screen_risk_return(tickers=["BAD.L", "MID.L", "GOOD.L"], max_drawdown=-0.2)
    assert all(r["max_drawdown"] >= -0.2 for r in deep["results"])
    assert "BAD.L" not in [r["ticker"] for r in deep["results"]]


def test_universe_supplies_names_and_combines(store):
    pairs = resolve_universe("ftse350")
    assert len(pairs) == len(resolve_universe("ftse100")) + len(resolve_universe("ftse250"))
    ticker, name = resolve_universe("etfs_core")[0]
    store.closes[ticker] = noisy()
    store.meta[ticker] = {"name": "PROVIDER PLC TRUNCATED NA"}
    out = screen_risk_return(universe="etfs_core", rank_by="3")
    assert out["results"][0]["name"] == name
    assert out["screened"] == len(resolve_universe("etfs_core"))
    assert len(out["missing"]) == out["screened"] - 1


@pytest.mark.parametrize(
    "kwargs, message",
    [
        ({}, "exactly one of tickers or universe"),
        ({"tickers": ["A.L"], "universe": "sp500"}, "exactly one of tickers or universe"),
        ({"universe": "nasdaq"}, "unknown universe"),
        ({"tickers": [".L"]}, "SYMBOL.EXCHANGE"),
        ({"tickers": ["A.L"], "max_fetch": 51}, "max_fetch"),
        ({"tickers": [f"T{i}.L" for i in range(601)]}, "at most 600 tickers"),
        ({"tickers": ["A.L"], "currency": "usd"}, "currency must be"),
        ({"tickers": ["A.L"], "rank_by": "7"}, "rank_by must be"),
        ({"tickers": ["A.L"], "years": [0]}, "years must be"),
        ({"tickers": ["A.L"], "max_drawdown": 0.3}, "max_drawdown"),
        ({"tickers": ["A.L"], "limit": 0}, "limit must be"),
    ],
)
def test_tool_rejects_bad_input(store, kwargs, message):
    with pytest.raises(ToolError, match=message):
        screen_risk_adjusted(**kwargs)


def test_tool_returns_the_screen(store):
    _three(store)
    out = screen_risk_adjusted(tickers=["GOOD.L", "BAD.L"], currency="local")
    assert out["currency"] == "local"
    assert [r["ticker"] for r in out["results"]] == ["GOOD.L", "BAD.L"]


# -- review follow-ups (leonarduk/NestFeather#725) --


def test_bare_symbol_is_a_us_listing_and_keeps_its_requested_form(store):
    store.closes["SPY.N"] = noisy()
    row = risk_return_for_tickers(["spy"], years=[3])["rows"][0]
    assert (row["ticker"], row["requested"]) == ("SPY.N", "spy")


def test_fetch_failures_are_explained_in_notes(store, monkeypatch):
    monkeypatch.setattr(config, "offline_mode", False)
    store.broken = {"BRK.L"}
    result = risk_return_for_tickers(["BRK.L", "NONE.L"], years=[3], fetch_missing=True)
    assert result["missing"] == ["BRK.L", "NONE.L"]
    assert any("BRK.L: fetch failed (RuntimeError: provider timeout)" in n for n in result["notes"])
    assert any("NONE.L: no instrument metadata" in n for n in result["notes"])
    store.meta["NONE.L"] = {"currency": "GBP"}
    again = risk_return_for_tickers(["NONE.L"], years=[3], fetch_missing=True)
    assert any("NONE.L: the price provider returned no history" in n for n in again["notes"])


def test_second_call_after_a_fetch_reads_storage_only(store, monkeypatch):
    monkeypatch.setattr(config, "offline_mode", False)
    store.fetchable = {"B1.L": noisy()}
    risk_return_for_tickers(["B1.L"], years=[3], fetch_missing=True)
    store.fetched.clear()
    again = risk_return_for_tickers(["B1.L"], years=[3], fetch_missing=True)
    assert store.fetched == [] and again["fetched"] == [] and len(again["rows"]) == 1


def test_missing_bank_rate_leaves_sharpe_out_instead_of_failing(store):
    store.closes["AAA.L"] = noisy()
    store.bank_rate = pd.Series(dtype=float)
    result = risk_return_for_tickers(["AAA.L"], years=[3])
    metrics = result["rows"][0]["windows"]["3"]["gbp"]
    assert metrics["sharpe"] is None and metrics["return"] is not None
    assert result["risk_free"] == {"3": None}
    assert any("no Bank Rate" in n for n in result["notes"])


def test_instrument_risk_return_returns_one_row(store):
    store.closes["AAA.L"] = noisy()
    assert instrument_risk_return("AAA.L", [3])["ticker"] == "AAA.L"
    assert instrument_risk_return("NOPE.L", [3]) is None


def test_universes_are_well_formed():
    from nestfeather_advanced.screener.universes import UNIVERSES

    for name, pairs in UNIVERSES.items():
        tickers = [t for t, _ in pairs]
        assert len(tickers) == len(set(tickers)), name
        for ticker, label in pairs:
            symbol, _, exchange = ticker.rpartition(".")
            assert symbol and exchange in ("L", "N"), ticker
            assert label, ticker
    # ETF names come from a curated map: none may be a bare or truncated provider label.
    assert all(label.upper() != t.rpartition(".")[0] for t, label in UNIVERSES["etfs_core"])


def test_large_moves_left_after_cleaning_are_reported(store):
    series = noisy(seed=21)
    series[series.index >= pd.Timestamp("2024-03-01")] *= 0.5  # a real one-way halving, not a spike
    store.closes["CRASH.L"] = series
    store.closes["CALM.L"] = noisy(seed=22)
    rows = {r["ticker"]: r for r in risk_return_for_tickers(["CRASH.L", "CALM.L"], years=[5])["rows"]}
    assert any("daily move(s) over 40%" in n and "2024-03-01" in n for n in rows["CRASH.L"]["notes"])
    assert not any("over 40%" in n for n in rows["CALM.L"]["notes"])


def test_pending_counts_missing(store):
    store.closes["AAA.L"] = noisy()
    result = risk_return_for_tickers(["AAA.L", "X1.L", "X2.L"], years=[3])
    assert result["pending"] == 2 == len(result["missing"])
    assert screen_risk_return(tickers=["AAA.L", "X1.L"], rank_by="3")["pending"] == 1
