"""backtest_portfolio (#411): validation, path maths, total return, disclosure, rolling mode.

Every test replaces the stored-data loaders in ``backtest_series`` with small
synthetic series, so nothing reads the data root or the network.
"""

import os

import numpy as np
import pandas as pd
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from backend.timeseries.total_return import CONFIRMED_GRACE
from nestfeather_advanced.mcp_server import backtest_engine as engine
from nestfeather_advanced.mcp_server import backtest_series, backtest_tools
from nestfeather_advanced.mcp_server.backtest_tools import backtest_portfolio

DAYS = pd.bdate_range("2007-06-01", "2011-12-30")

# Every series a block can use, keyed (symbol, exchange).
BLOCK_SERIES = [("VWRL", "L"), ("IWRD", "L"), ("IOO", "N"), ("IJS", "N"), ("GLTL", "L")]
BLOCK_SERIES += [("IGLT", "L"), ("IGLS", "L"), ("INXG", "L"), ("SLXX", "L"), ("PHAU", "L"), ("DBC", "N")]


def flat(value=100.0, start="2007-06-01", end="2011-12-30"):
    days = DAYS[(DAYS >= pd.Timestamp(start)) & (DAYS <= pd.Timestamp(end))]
    return pd.Series(value, index=days, dtype=float)


def path(points, start="2007-06-01", end="2011-12-30"):
    """A series through ``{date: value}`` points, linear in between and flat after the last."""
    series = flat(np.nan, start, end)
    for day, value in points.items():
        series.loc[series.index >= pd.Timestamp(day)] = np.nan
        series.loc[pd.Timestamp(day)] = value
    return series.interpolate().ffill()


class Market:
    """Synthetic stored data: closes, dividends, FX and BoE series."""

    def __init__(self):
        self.closes = {key: flat() for key in BLOCK_SERIES}
        self.dividends = {}
        self.confirmed_from = {}
        self.fx = {"USD": flat(1.0), "EUR": flat(1.0), "CAD": flat(1.0)}
        self.boe = {"IUDBEDR": flat(0.0), "IUDLNPY": flat(4.0), "IUDMNPY": flat(4.0)}
        # Long-history index closes (leonarduk/NestFeather#9879); none unless a test adds one.
        self.indices = {}


@pytest.fixture
def market(monkeypatch):
    data = Market()
    monkeypatch.setattr(backtest_series, "load_closes", lambda s, e: data.closes.get((s, e), pd.Series(dtype=float)))
    monkeypatch.setattr(
        backtest_series, "load_dividend_series", lambda s, e: data.dividends.get((s, e), pd.Series(dtype=float))
    )
    monkeypatch.setattr(backtest_series, "load_dividends_confirmed_from", lambda s, e: data.confirmed_from.get((s, e)))
    monkeypatch.setattr(backtest_series, "load_fx", lambda c: data.fx.get(c, pd.Series(dtype=float)))
    monkeypatch.setattr(backtest_series, "load_boe", lambda code: data.boe.get(code, pd.Series(dtype=float)))
    monkeypatch.setattr(
        backtest_series, "load_index_closes", lambda name: data.indices.get(name, pd.Series(dtype=float))
    )
    return data


def _block(result, name):
    return next(row for row in result["blocks"] if row["block"] == name)


# -- validation --


@pytest.mark.parametrize(
    "kwargs, message",
    [
        ({"start_date": "2008-01-01"}, "exactly one of owner, preset or weights"),
        ({"preset": "60_40", "weights": {"equity": 1}, "start_date": "2008-01-01"}, "exactly one of owner"),
        ({"preset": "70_30", "start_date": "2008-01-01"}, "unknown preset"),
        ({"weights": {"equity": 0.5, "gold": 0.4}, "start_date": "2008-01-01"}, "must sum to 1"),
        ({"weights": {"equity": 0.5, "bitcoin": 0.5}, "start_date": "2008-01-01"}, "unknown asset class"),
        ({"weights": {"equity": 1.5, "gold": -0.5}, "start_date": "2008-01-01"}, "must be a number >= 0"),
        ({"preset": "60_40"}, "exactly one of window or start_date"),
        ({"preset": "60_40", "window": "2008", "start_date": "2008-01-01"}, "exactly one of window"),
        ({"preset": "60_40", "window": "1987"}, "unknown window"),
        ({"preset": "60_40", "start_date": "2008-13-01"}, "ISO date"),
        ({"preset": "60_40", "start_date": "2009-01-01", "end_date": "2008-01-01"}, "after end_date"),
        ({"preset": "60_40", "start_date": "2008-01-01", "rolling": True, "over_months": 12}, "rolling needs"),
        ({"preset": "60_40", "start_date": "2008-01-01", "cash_rate": "libor"}, "cash_rate"),
        ({"preset": "60_40", "start_date": "2008-01-01", "cash_rate": 45}, "between 0 and 20"),
        ({"preset": "60_40", "start_date": "2008-01-01", "over_months": -1}, "over_months"),
        ({"preset": "60_40", "start_date": "2008-01-01", "rebalance": "monthly"}, "rebalance"),
        ({"preset": "60_40", "start_date": "2008-01-01", "contribution_gbp": -5}, "contribution_gbp"),
        ({"preset": "60_40", "start_date": "2008-01-01", "amount_gbp": 0}, "amount_gbp"),
    ],
)
def test_bad_input_is_a_tool_error(market, kwargs, message):
    with pytest.raises(ToolError, match=message):
        backtest_portfolio(**kwargs)


def test_rolling_needs_phasing(market):
    with pytest.raises(ToolError, match="over_months must be at least 2"):
        backtest_portfolio(preset="60_40", rolling=True, start_date="2008-01-01", end_date="2009-01-01")


@pytest.mark.parametrize("name", list(backtest_tools.PRESETS))
def test_presets_sum_to_one_and_use_known_blocks(name):
    weights = backtest_tools._preset_weights(name, 100_000, None)
    assert sum(weights.values()) == pytest.approx(1.0)
    assert set(weights) <= set(backtest_tools.BLOCKS)


def test_presets_are_nestfeathers_builtin_strategies():
    # nestfeather#9710: the built-in mixes come from nestfeather, not a local copy.
    from backend.common.strategies import backtest_presets

    builtins = backtest_presets()
    assert list(backtest_tools.PRESETS) == [
        "60_40",
        "80_20",
        "cash_bucket_60_40",
        "permanent",
        "all_weather",
        "golden_butterfly",
    ]
    assert {k: v for k, v in backtest_tools.PRESETS.items() if k != "cash_bucket_60_40"} == builtins
    assert backtest_tools.PRESETS["cash_bucket_60_40"] == builtins["60_40"]


@pytest.mark.parametrize("missing", ["60_40", "80_20"])
def test_presets_fail_loudly_without_a_balanced_mix(monkeypatch, missing):
    from backend.common.strategies import backtest_presets

    builtins = {k: v for k, v in backtest_presets().items() if k != missing}
    monkeypatch.setattr(backtest_tools, "backtest_presets", lambda: builtins)
    with pytest.raises(KeyError, match=missing):
        backtest_tools._build_presets()


def test_presets_order_and_copies_do_not_depend_on_nestfeather(monkeypatch):
    from backend.common.strategies import backtest_presets

    builtins = dict(reversed(list(backtest_presets().items())))
    monkeypatch.setattr(backtest_tools, "backtest_presets", lambda: builtins)
    presets = backtest_tools._build_presets()

    assert list(presets)[:3] == ["60_40", "80_20", "cash_bucket_60_40"]
    assert set(presets) == set(builtins) | {"cash_bucket_60_40"}
    for key, weights in presets.items():
        source = builtins["60_40" if key == "cash_bucket_60_40" else key]
        assert weights == source and weights is not source


def test_a_new_upstream_strategy_is_appended_not_dropped(monkeypatch):
    from backend.common.strategies import backtest_presets

    builtins = {"new_mix": {"equity": 1.0}, **backtest_presets()}
    monkeypatch.setattr(backtest_tools, "backtest_presets", lambda: builtins)
    presets = backtest_tools._build_presets()

    assert list(presets)[:3] == list(backtest_tools._LEADING_PRESETS)
    assert list(presets)[3] == "new_mix"
    assert presets["new_mix"] == {"equity": 1.0}


def test_preset_names_are_forgiving():
    assert backtest_tools._preset_weights("Golden-Butterfly", 1, None) == backtest_tools.PRESETS["golden_butterfly"]


def test_cash_bucket_holds_three_years_of_withdrawals():
    weights = backtest_tools._preset_weights("cash_bucket_60_40", 100_000, 10_000)
    assert weights == pytest.approx({"cash": 0.30, "equity": 0.42, "intermediate_gilts": 0.28})
    default = backtest_tools._preset_weights("cash_bucket_60_40", 100_000, None)
    assert default["cash"] == pytest.approx(0.12)  # 3 x 4% of the amount


def test_annual_withdrawal_only_changes_the_cash_bucket():
    for name in backtest_tools.PRESETS:
        if name != "cash_bucket_60_40":
            assert backtest_tools._preset_weights(name, 100_000, 50_000) == backtest_tools._preset_weights(
                name, 100_000, None
            )


def test_custom_weights_are_reported(market):
    result = backtest_portfolio(weights={"equity": 0.7, "gold": 0.3}, start_date="2009-01-05")
    assert result["mode"] == "weights"
    assert result["weights_pct"] == {"equity": 70.0, "gold": 30.0}
    assert "not advice" in result["disclaimer"]


# -- engine maths --


def _engine_run(prices, plan, cash=None, weights=None):
    dates = pd.bdate_range("2010-01-01", periods=len(prices))
    matrix = np.asarray(prices, dtype=float).reshape(len(prices), -1)
    cash = np.ones(len(prices)) if cash is None else np.asarray(cash, dtype=float)
    weights = np.ones(matrix.shape[1]) / matrix.shape[1] if weights is None else np.asarray(weights)
    return engine.simulate(dates, matrix, cash, weights, plan)


def test_worst_fall_and_recovery_dates():
    run = _engine_run([100, 110, 99, 88, 100, 110, 121], engine.Plan(1000.0))
    fall = engine.worst_fall(run)
    assert fall["pct"] == pytest.approx(-20.0)
    assert (fall["peak_date"], fall["trough_date"], fall["recovery_date"]) == (
        run.dates[1].date().isoformat(),
        run.dates[3].date().isoformat(),
        run.dates[5].date().isoformat(),
    )
    assert run.values[-1] == pytest.approx(1210.0)


def test_no_fall_and_unrecovered_fall():
    rising = _engine_run([100, 101, 102], engine.Plan(1.0))
    assert engine.worst_fall(rising)["pct"] == 0.0
    falling = _engine_run([100, 90, 95], engine.Plan(1.0))
    fall = engine.worst_fall(falling)
    assert fall["pct"] == pytest.approx(-10.0)
    assert fall["recovery_date"] is None and fall["months_to_recover"] is None


def test_months_to_recover_counts_from_the_peak(market):
    market.closes[("VWRL", "L")] = path({"2008-01-02": 100, "2009-01-02": 50, "2010-01-04": 100, "2011-12-30": 120})
    result = backtest_portfolio(weights={"equity": 1}, start_date="2008-01-02", end_date="2011-12-30")
    fall = result["result"]["worst_fall"]
    assert fall["pct"] == pytest.approx(-50.0)
    assert fall["peak_date"] == "2008-01-02" and fall["trough_date"] == "2009-01-02"
    assert fall["recovery_date"] == "2010-01-04"
    assert fall["months_to_recover"] == pytest.approx(24.0, abs=0.2)
    assert result["result"]["horizons"]["1y"]["return_pct"] == pytest.approx(-50.0, abs=0.2)
    assert result["result"]["horizons"]["5y"] is None
    assert result["result"]["horizons"]["end"]["value_gbp"] == pytest.approx(120_000.0)


def test_phasing_buys_in_monthly_tranches():
    dates = pd.bdate_range("2010-01-01", "2010-03-31")
    prices = np.where(dates < pd.Timestamp("2010-02-01"), 100.0, 200.0).reshape(-1, 1)
    lump = engine.simulate(dates, prices, np.ones(len(dates)), np.ones(1), engine.Plan(1000.0))
    phased = engine.simulate(dates, prices, np.ones(len(dates)), np.ones(1), engine.Plan(1000.0, over_months=2))
    assert lump.values[-1] == pytest.approx(2000.0)
    assert phased.values[-1] == pytest.approx(1500.0)  # half at 100, half at 200


def test_phasing_wins_when_prices_fall(market):
    market.closes[("VWRL", "L")] = path({"2009-01-02": 100, "2009-07-01": 50, "2011-12-30": 60})
    result = backtest_portfolio(weights={"equity": 1}, start_date="2009-01-02", end_date="2010-06-30", over_months=6)
    assert result["result"]["final_value_gbp"] > result["lump_sum"]["final_value_gbp"]
    assert result["over_months"] == 6


def test_phasing_and_contributions_together():
    dates = pd.bdate_range("2010-01-01", "2010-04-08")
    prices = np.where(dates < pd.Timestamp("2010-02-01"), 1.0, 2.0).reshape(-1, 1)
    plan = engine.Plan(1000.0, over_months=2, contribution=100.0)
    run = engine.simulate(dates, prices, np.ones(len(dates)), np.ones(1), plan)
    # 500 bought at 1 (worth 1000), 500 bought at 2, then 100 on 1 Feb, 1 Mar and 1 Apr at 2.
    assert run.invested == pytest.approx(1300.0)
    assert run.values[-1] == pytest.approx(1800.0)
    # NAV was 1.5 when the contributions bought units, so they add no return.
    assert run.nav[-1] == pytest.approx(1.5)


def test_phasing_and_contributions_through_the_tool(market):
    result = backtest_portfolio(
        weights={"equity": 1}, start_date="2009-01-02", end_date="2009-12-31", over_months=3, contribution_gbp=500
    )
    assert result["result"]["invested_gbp"] == pytest.approx(100_000 + 11 * 500)
    assert result["result"]["final_value_gbp"] == pytest.approx(result["result"]["invested_gbp"])
    assert result["lump_sum"]["final_value_gbp"] == pytest.approx(result["result"]["invested_gbp"])


def test_cash_waiting_to_be_phased_earns_the_cash_rate():
    dates = pd.bdate_range("2010-01-01", "2010-03-31")
    cash = np.linspace(1.0, 1.01, len(dates))
    run = engine.simulate(dates, np.ones((len(dates), 1)), cash, np.ones(1), engine.Plan(1000.0, over_months=3))
    assert 1000.0 < run.values[-1] < 1010.0


def test_contributions_buy_units_and_do_not_count_as_gains():
    run = _engine_run([100.0] * 70, engine.Plan(1000.0, contribution=100.0))
    assert run.invested == pytest.approx(1000.0 + 100.0 * 3)
    assert run.values[-1] == pytest.approx(run.invested)
    assert run.nav[-1] == pytest.approx(1.0)
    assert engine.worst_fall(run)["pct"] == 0.0


def test_annual_rebalance_resets_weights():
    dates = pd.bdate_range("2010-01-01", "2011-12-30")
    up = (dates >= pd.Timestamp("2010-06-01")) & (dates < pd.Timestamp("2011-02-01"))
    matrix = np.column_stack([np.where(up, 2.0, 1.0), np.ones(len(dates))])  # A doubles, then halves
    weights = np.array([0.5, 0.5])
    hold = engine.simulate(dates, matrix, np.ones(len(dates)), weights, engine.Plan(100.0))
    yearly = engine.simulate(dates, matrix, np.ones(len(dates)), weights, engine.Plan(100.0, rebalance=True))
    # Buy and hold: A goes 50 -> 100 -> 50, B stays 50.
    assert hold.values[-1] == pytest.approx(100.0)
    # Rebalanced at 150 on 2011-01-03 to 75/75, then A halves: 37.5 + 75.
    assert yearly.values[-1] == pytest.approx(112.5)


def test_rebalance_through_the_tool(market):
    equity = path({"2009-01-02": 100, "2009-12-31": 200, "2011-12-30": 100})
    market.closes[("VWRL", "L")] = equity
    kwargs = {"weights": {"equity": 0.5, "gold": 0.5}, "start_date": "2009-01-02", "end_date": "2011-12-30"}
    hold = backtest_portfolio(**kwargs)
    annual = backtest_portfolio(rebalance="annual", **kwargs)
    assert annual["rebalance"] == "annual"
    assert hold["result"]["final_value_gbp"] == pytest.approx(100_000.0)
    # Rebalanced to 50/50 on each anniversary (2010-01-04, 2011-01-03); gold is flat.
    value = 100_000.0
    previous = equity.loc["2009-01-02"]
    for day in ("2010-01-04", "2011-01-03", "2011-12-30"):
        value = value / 2 * (1 + equity.loc[day] / previous)
        previous = equity.loc[day]
    assert annual["result"]["final_value_gbp"] == pytest.approx(value)


def test_downsampled_path_keeps_ends():
    run = _engine_run(np.linspace(100, 200, 1000), engine.Plan(1.0))
    points = engine.downsample(run)
    assert len(points) <= engine.MAX_PATH_POINTS
    assert points[0]["date"] == run.dates[0].date().isoformat()
    assert points[-1]["date"] == run.dates[-1].date().isoformat()


# -- cash --


def test_bank_rate_accrues_daily(market):
    market.boe["IUDBEDR"] = flat(5.0)
    result = backtest_portfolio(weights={"cash": 1}, start_date="2009-01-01", end_date="2009-12-31")
    days = pd.bdate_range("2009-01-01", "2009-12-31")
    gaps = pd.Series(days).diff().dt.days.fillna(0).to_numpy()
    expected = 100_000 * np.prod(1 + 0.05 * gaps / 365)
    assert result["result"]["final_value_gbp"] == pytest.approx(expected, abs=0.01)
    assert result["cash_rate"] == "bank_rate"


def test_fixed_cash_rate_overrides_bank_rate(market):
    market.boe["IUDBEDR"] = flat(5.0)
    result = backtest_portfolio(weights={"cash": 1}, start_date="2009-01-01", end_date="2009-12-31", cash_rate=2)
    assert result["cash_rate"] == 2.0
    assert result["result"]["horizons"]["end"]["return_pct"] == pytest.approx(2.0, abs=0.05)


# -- total return and basis flags --


def test_dividends_are_reinvested_on_ex_dates(market):
    market.dividends[("VWRL", "L")] = pd.Series([5.0], index=pd.DatetimeIndex(["2009-06-01"]))
    result = backtest_portfolio(weights={"equity": 1}, start_date="2009-01-02", end_date="2009-12-31")
    assert result["result"]["final_value_gbp"] == pytest.approx(105_000.0)
    assert _block(result, "equity")["basis"] == "total_return"


def test_special_dividend_with_consolidation_is_kept(market):
    """A return of capital of ~25% of the cum price (AV.L 2022) is income, not a unit mismatch."""
    # Cum price 537.1, ex price 394.65 after a 133.8p B share per new share: about -1.6% that day.
    market.closes[("VWRL", "L")] = path({"2007-06-01": 537.1, "2009-05-29": 537.1, "2009-06-01": 394.65})
    market.dividends[("VWRL", "L")] = pd.Series([133.8], index=pd.DatetimeIndex(["2009-06-01"]))
    result = backtest_portfolio(weights={"equity": 1}, start_date="2009-01-02", end_date="2009-12-31")
    assert result["result"]["final_value_gbp"] == pytest.approx(100_000.0 * (394.65 + 133.8) / 537.1)
    assert not any("unit mismatch" in note for note in result["data_notes"])


def test_dividend_in_the_wrong_units_is_ignored(market):
    """A dividend in pence on a series in pounds (~100x) is dropped and reported."""
    market.closes[("VWRL", "L")] = flat(5.0)
    market.dividends[("VWRL", "L")] = pd.Series([20.0], index=pd.DatetimeIndex(["2009-06-01"]))
    result = backtest_portfolio(weights={"equity": 1}, start_date="2009-01-02", end_date="2009-12-31")
    assert result["result"]["final_value_gbp"] == pytest.approx(100_000.0)
    assert any("unit mismatch" in note for note in result["data_notes"])


def _cum_100_closes() -> pd.Series:
    return pd.Series([100.0, 100.0], index=pd.DatetimeIndex(["2009-01-02", "2009-06-01"]))


@pytest.mark.parametrize(("amount", "kept"), [(40.0, True), (50.0, True), (50.01, False)])
def test_max_dividend_yield_boundary(amount, kept):
    """``_MAX_DIVIDEND_YIELD`` is 50% of the cum price: up to it is income, over it a unit mismatch (#579)."""
    dividends = pd.Series([amount], index=pd.DatetimeIndex(["2009-06-01"]))
    plausible, notes = backtest_series._plausible_dividends(dividends, _cum_100_closes(), "X.L")
    assert backtest_series._MAX_DIVIDEND_YIELD == 0.5
    assert (len(plausible) == 1) is kept and bool(notes) is not kept


def test_dividend_on_or_before_the_first_close_is_dropped():
    """No prior close to check it against, so it is not kept unchecked (#579)."""
    dividends = pd.Series([1.0, 1.0, 1.0], index=pd.DatetimeIndex(["2008-06-02", "2009-01-02", "2009-06-01"]))
    plausible, notes = backtest_series._plausible_dividends(dividends, _cum_100_closes(), "X.L")
    assert list(plausible.index) == [pd.Timestamp("2009-06-01")] and notes == []


def test_income_series_without_dividends_is_price_only(market):
    result = backtest_portfolio(weights={"corporate_bonds": 1}, start_date="2009-01-02", end_date="2009-12-31")
    segment = _block(result, "corporate_bonds")["series"][0]
    assert segment["series"] == "SLXX.L" and segment["basis"] == "price_only"
    assert result["price_only_share_pct"] == 100.0


def test_confirmed_non_payer_is_total_return(market):
    """An empty actions file confirmed from before the span is a genuine non-payer (nestfeather#9567)."""
    market.confirmed_from[("SLXX", "L")] = pd.Timestamp("2000-01-03")
    result = backtest_portfolio(weights={"corporate_bonds": 1}, start_date="2009-01-02", end_date="2009-12-31")
    segment = _block(result, "corporate_bonds")["series"][0]
    assert segment["basis"] == "total_return" and "price_only_until" not in segment
    assert result["price_only_share_pct"] == 0.0


def test_non_payer_confirmed_only_mid_span_is_partial(market):
    market.confirmed_from[("SLXX", "L")] = pd.Timestamp("2010-03-01")
    result = backtest_portfolio(weights={"corporate_bonds": 1}, start_date="2009-01-02", end_date="2011-12-30")
    segment = _block(result, "corporate_bonds")["series"][0]
    assert segment["basis"] == "partial" and segment["price_only_until"] == "2010-03-01"


def test_confirmed_mid_span_before_a_later_first_dividend_is_partial(market):
    """Dividends before the confirmed date are unknown; from it the record is complete, paid or not."""
    market.dividends[("SLXX", "L")] = pd.Series([1.0], index=pd.DatetimeIndex(["2011-06-01"]))
    market.confirmed_from[("SLXX", "L")] = pd.Timestamp("2009-06-01")
    result = backtest_portfolio(weights={"corporate_bonds": 1}, start_date="2009-01-02", end_date="2010-12-31")
    segment = _block(result, "corporate_bonds")["series"][0]
    assert segment["basis"] == "partial" and segment["price_only_until"] == "2009-06-01"


def test_non_payer_confirmed_on_the_spans_last_day_is_partial_until_that_day(market):
    """The documented label for a record that starts on the span's end (#610): partial, price only until then."""
    market.confirmed_from[("SLXX", "L")] = pd.Timestamp("2009-12-31")
    result = backtest_portfolio(weights={"corporate_bonds": 1}, start_date="2009-01-02", end_date="2009-12-31")
    segment = _block(result, "corporate_bonds")["series"][0]
    assert segment["basis"] == "partial" and segment["price_only_until"] == "2009-12-31"


def test_non_payer_confirmed_after_the_span_is_price_only(market):
    market.confirmed_from[("SLXX", "L")] = pd.Timestamp("2024-06-03")
    result = backtest_portfolio(weights={"corporate_bonds": 1}, start_date="2009-01-02", end_date="2009-12-31")
    assert _block(result, "corporate_bonds")["series"][0]["basis"] == "price_only"


def test_late_first_dividend_confirmed_complete_is_total_return(market):
    """A fund that only started paying later is not missing its early dividends when confirmed."""
    market.dividends[("SLXX", "L")] = pd.Series([1.0, 1.0], index=pd.DatetimeIndex(["2010-06-01", "2011-06-01"]))
    market.confirmed_from[("SLXX", "L")] = pd.Timestamp("2007-06-01")
    result = backtest_portfolio(weights={"corporate_bonds": 1}, start_date="2008-01-02", end_date="2011-12-30")
    assert _block(result, "corporate_bonds")["series"][0]["basis"] == "total_return"


def test_confirmed_within_grace_of_the_start_is_total_return(market):
    market.confirmed_from[("SLXX", "L")] = pd.Timestamp("2009-01-02") + CONFIRMED_GRACE
    result = backtest_portfolio(weights={"corporate_bonds": 1}, start_date="2009-01-02", end_date="2009-12-31")
    assert _block(result, "corporate_bonds")["series"][0]["basis"] == "total_return"


def test_confirmed_just_past_the_grace_is_partial(market):
    past_grace = pd.Timestamp("2009-01-02") + CONFIRMED_GRACE + pd.offsets.BDay(1)
    market.confirmed_from[("SLXX", "L")] = past_grace
    result = backtest_portfolio(weights={"corporate_bonds": 1}, start_date="2009-01-02", end_date="2009-12-31")
    segment = _block(result, "corporate_bonds")["series"][0]
    assert segment["basis"] == "partial" and segment["price_only_until"] == past_grace.date().isoformat()


def test_first_dividend_before_late_confirmation_bounds_the_price_only_part(market):
    market.dividends[("SLXX", "L")] = pd.Series([1.0, 1.0], index=pd.DatetimeIndex(["2010-06-01", "2011-06-01"]))
    market.confirmed_from[("SLXX", "L")] = pd.Timestamp("2011-01-03")
    result = backtest_portfolio(weights={"corporate_bonds": 1}, start_date="2008-01-02", end_date="2011-12-30")
    segment = _block(result, "corporate_bonds")["series"][0]
    assert segment["basis"] == "partial" and segment["price_only_until"] == "2010-06-01"


def test_late_dividend_history_is_partial(market):
    market.dividends[("SLXX", "L")] = pd.Series([1.0, 1.0], index=pd.DatetimeIndex(["2010-06-01", "2011-06-01"]))
    result = backtest_portfolio(weights={"corporate_bonds": 1}, start_date="2008-01-02", end_date="2011-12-30")
    segment = _block(result, "corporate_bonds")["series"][0]
    assert segment["basis"] == "partial" and segment["price_only_until"] == "2010-06-01"


def test_gold_pays_no_income_so_price_is_total_return_and_fx_applies(market):
    market.closes[("PHAU", "L")] = flat(80.0)
    market.fx["USD"] = path({"2007-06-01": 0.5, "2009-01-02": 0.5, "2009-12-31": 0.6})
    result = backtest_portfolio(weights={"gold": 1}, start_date="2009-01-02", end_date="2009-12-31")
    assert result["result"]["final_value_gbp"] == pytest.approx(120_000.0)
    assert _block(result, "gold")["basis"] == "total_return"
    assert any("PHAU.L: converted from USD" in note for note in result["data_notes"])


def test_pence_pound_switch_is_undone_and_reported(market):
    pence = flat(10_000.0, end="2008-12-31")
    pounds = flat(100.0, start="2009-01-01")
    market.closes[("SLXX", "L")] = pd.concat([pence, pounds])
    result = backtest_portfolio(weights={"corporate_bonds": 1}, start_date="2008-01-02", end_date="2009-12-31")
    assert result["result"]["final_value_gbp"] == pytest.approx(100_000.0)
    assert any("pence/pound switch" in note for note in result["data_notes"])


def _closes(values, start="2009-01-01"):
    return pd.Series(values, index=pd.bdate_range(start, periods=len(values)), dtype=float)


def test_one_day_spike_that_reverts_is_dropped():
    closes, notes = backtest_series.clean_closes(_closes([100, 101, 180, 102, 103]), "X.L")
    assert list(closes) == [100, 101, 102, 103]
    assert notes and "one-day spike" in notes[0]


@pytest.mark.parametrize("values", [[100, 100, 60, 42, 40], [100, 100, 150, 200, 205]])
def test_genuine_two_day_moves_are_kept(values):
    # -40% then -30% (a crash) and +50% then +33% (a squeeze) do not revert, so both stay.
    closes, notes = backtest_series.clean_closes(_closes(values), "X.L")
    assert list(closes) == values and notes == []


def test_several_unit_switches_are_noted():
    values = [10_000.0, 10_000.0, 100.0, 100.0, 10_000.0, 10_000.0]
    closes, notes = backtest_series.clean_closes(_closes(values), "X.L")
    assert closes.nunique() == 1
    assert "2 unit switches repaired; check this series by hand" in notes[-1]


def test_chain_window_skips_an_array_with_nothing_in_the_window():
    stored = np.array([1.0, 1.0, 1.0, 1.0])
    empty_window = np.array([np.nan, np.nan, np.nan, 2.0])
    out = backtest_series.chain_window([stored, empty_window], [0, 1], 0, 2)
    assert list(out) == [1.0, 1.0, 1.0]


def test_last_tranche_sweeps_all_cash():
    dates = pd.bdate_range("2010-01-01", "2010-12-31")
    cash = np.linspace(1.0, 1.0337, len(dates))
    prices = np.column_stack([np.linspace(1.0, 1.7, len(dates)), np.linspace(3.0, 2.1, len(dates))])
    plan = engine.Plan(123_456.78, over_months=7)
    run = engine.simulate(dates, prices, cash, np.array([0.3, 0.7]), plan)
    book = engine._Book(prices, cash, np.array([0.3, 0.7]), plan, 7)
    for pos in engine._schedule(dates, plan)["tranche"]:
        book.tranche(pos)
    assert book.cash_units == 0.0
    assert run.values[-1] == pytest.approx(float(prices[-1] @ book.q))


def test_start_after_the_stored_data_is_a_tool_error(market):
    with pytest.raises(ToolError, match="after the latest stored day, 2011-12-30"):
        backtest_portfolio(preset="60_40", start_date="2030-01-01")


@pytest.mark.parametrize("value, ok", [("false", False), ("TRUE", True), (False, False)])
def test_rolling_flag_accepts_booleans_and_true_false_strings(market, value, ok):
    kwargs = {"weights": {"equity": 1}, "start_date": "2009-01-02", "end_date": "2009-06-30", "over_months": 2}
    result = backtest_portfolio(rolling=value, **kwargs)
    assert ("rolling" in result) is ok


@pytest.mark.parametrize("value", ["no", "1", 1, None])
def test_rolling_flag_rejects_anything_else(market, value):
    with pytest.raises(ToolError, match="rolling must be true or false"):
        backtest_portfolio(weights={"equity": 1}, start_date="2009-01-02", rolling=value)


# -- proxies and disclosure --


def test_synthetic_long_gilt_is_disclosed_as_proxy(market):
    market.closes[("GLTL", "L")] = flat(start="2010-01-04")
    result = backtest_portfolio(
        weights={"long_gilts": 0.5, "cash": 0.5}, start_date="2009-01-02", end_date="2010-12-31"
    )
    gilts = _block(result, "long_gilts")
    assert [s["series"] for s in gilts["series"]] == ["SYN_GILT_20Y", "GLTL.L"]
    assert gilts["series"][0]["proxy"] is True and gilts["series"][1]["from"] == "2010-01-04"
    assert gilts["proxied"] is True
    assert result["proxy_share_pct"] == 50.0
    assert result["proxy_note"] == "50% of starting value proxied for a 2009-01-02 start"


def test_synthetic_gilt_carry_and_duration(market):
    market.closes[("GLTL", "L")] = flat(start="2011-06-01")
    market.boe["IUDLNPY"] = path({"2007-06-01": 4.0, "2009-01-02": 4.0, "2009-01-05": 5.0})
    spec = backtest_tools.SYN_20Y
    index = backtest_series.synthetic_gilt(spec).index
    jump = index.loc["2009-01-05"] / index.loc["2009-01-02"] - 1
    assert jump == pytest.approx(-13 * 0.01 + 0.04 / 252)


def test_equity_route_order_is_pinned():
    """VWRL first; otherwise the US market, then Global 100, then IWRD (#567). A reorder must fail here."""
    t = backtest_tools
    assert t.BLOCKS["equity"] == ((t.VWRL,), (t.US_MARKET, t.IOO, t.IWRD))
    assert [spec.key for spec in t.BLOCKS["equity"][1]][1:] == ["IOO.N", "IWRD.L"]


def test_equity_before_vwrl_uses_global_100_then_iwrd(market):
    market.closes[("VWRL", "L")] = flat(start="2011-06-01")
    market.closes[("IWRD", "L")] = flat(start="2009-01-02")
    result = backtest_portfolio(weights={"equity": 1}, start_date="2008-01-02", end_date="2009-12-31")
    series = _block(result, "equity")["series"]
    assert [s["series"] for s in series] == ["IOO.N", "IWRD.L"]
    assert series[0]["proxy"] is True and series[1]["proxy"] is False
    assert "IOO.N: converted from USD with the stored USD->GBP rate" in result["data_notes"]


def test_global_100_returns_are_converted_to_gbp(market):
    market.closes[("VWRL", "L")] = flat(start="2011-06-01")
    market.closes[("IWRD", "L")] = flat(start="2009-01-02")
    market.closes[("IOO", "N")] = path({"2007-06-01": 100.0, "2008-12-31": 60.0})
    market.fx["USD"] = path({"2007-06-01": 0.5, "2008-12-31": 0.7})
    result = backtest_portfolio(weights={"equity": 1}, start_date="2007-06-01", end_date="2008-12-31")
    # 100 USD at 0.5 -> 60 USD at 0.7: 50 GBP -> 42 GBP.
    assert result["result"]["horizons"]["end"]["return_pct"] == pytest.approx(-16.0, abs=0.01)


def test_equity_falls_back_to_the_us_market_when_global_100_is_not_stored(market):
    del market.closes[("IOO", "N")]
    market.closes[("VWRL", "L")] = flat(start="2011-06-01")
    market.closes[("IWRD", "L")] = flat(start="2009-01-02")
    market.indices["US_MARKET"] = flat(100.0)
    result = backtest_portfolio(weights={"equity": 1}, start_date="2008-01-02", end_date="2009-12-31")
    series = _block(result, "equity")["series"]
    assert [s["series"] for s in series] == ["US_MARKET", "IWRD.L"]
    assert series[0]["proxy"] is True and series[1]["proxy"] is False
    assert series[0]["basis"] == "total_return"  # a total-return index: no dividends are missing


def test_start_moves_to_first_day_every_block_has_history(market):
    market.closes[("INXG", "L")] = flat(start="2008-01-02")
    result = backtest_portfolio(weights={"index_linked": 1}, window="2008")
    assert result["start_date"] == "2008-01-02"
    assert "requested 2007-10-31" in result["start_adjusted"]
    assert result["window"]["name"] == "2008"


def test_end_after_the_stored_data_is_flagged(market):
    result = backtest_portfolio(weights={"equity": 1}, window="2008")
    assert result["end_date"] == "2011-12-30"
    assert result["end_adjusted"]["requested"] == "2012-10-31"
    assert result["end_adjusted"]["used"] == "2011-12-30"
    explicit = backtest_portfolio(weights={"equity": 1}, start_date="2009-01-02", end_date="2013-01-01")
    assert explicit["end_adjusted"]["requested"] == "2013-01-01"
    default = backtest_portfolio(weights={"equity": 1}, start_date="2009-01-02")
    assert "end_adjusted" not in default and default["end_date"] == "2011-12-30"


def test_series_starting_within_grace_days_counts_from_the_start(market):
    market.closes[("INXG", "L")] = flat(start="2008-01-02")
    result = backtest_portfolio(weights={"index_linked": 1}, start_date="2008-01-01", end_date="2008-12-31")
    assert result["start_date"] == "2008-01-01" and "start_adjusted" not in result
    assert _block(result, "index_linked")["series"][0]["from"] == "2008-01-01"


def _portfolio(holdings):
    return {"accounts": [{"account_type": "SIPP", "holdings": holdings}]}


def test_owner_proxy_share_counts_holdings_without_history(market, monkeypatch):
    market.closes[("OLD", "L")] = flat(50.0)
    market.closes[("NEW", "L")] = flat(20.0, start="2010-01-04")
    holdings = [
        {"ticker": "CASH.GBP", "market_value_gbp": 500.0, "instrument_type": "Cash"},
        {"ticker": "OLD.L", "market_value_gbp": 300.0, "asset_class": "equity", "currency": "GBX", "name": "Old"},
        {"ticker": "NEW.L", "market_value_gbp": 200.0, "asset_class": "bond", "currency": "GBP", "name": "New gilts"},
    ]
    monkeypatch.setattr(backtest_tools, "build_owner_portfolio", lambda owner: _portfolio(holdings))
    result = backtest_portfolio(owner="steve", start_date="2009-01-02", end_date="2011-12-30")
    assert result["amount_gbp"] == 1000.0
    assert result["proxy_share_pct"] == 20.0
    assert result["proxy_share_of_invested_pct"] == 40.0
    rows = {row["holding"]: row for row in result["holdings"]}
    assert rows["OLD.L"]["proxied"] is False and rows["CASH.GBP"]["proxied"] is False
    assert rows["NEW.L"]["block"] == "intermediate_gilts" and rows["NEW.L"]["proxied"] is True
    assert [s["series"] for s in rows["NEW.L"]["series"]] == ["IGLT.L", "NEW.L"]
    assert {b["block"]: b["proxied_weight_pct"] for b in result["blocks"]}["intermediate_gilts"] == 20.0


def test_owner_conflicting_metadata_is_noted(market, monkeypatch):
    market.closes[("OLD", "L")] = flat(50.0)
    holding = {"ticker": "OLD.L", "market_value_gbp": 300.0, "asset_class": "equity", "currency": "GBX"}
    other = dict(holding, asset_class="bond", currency="GBP")
    portfolio = {"accounts": [{"holdings": [holding]}, {"holdings": [other]}]}
    monkeypatch.setattr(backtest_tools, "build_owner_portfolio", lambda owner: portfolio)
    result = backtest_portfolio(owner="steve", start_date="2009-01-02", end_date="2009-12-31")
    assert result["holdings"][0]["block"] == "equity"
    assert (
        "OLD.L: accounts disagree on asset_class 'equity' vs 'bond', currency 'GBX' vs 'GBP'; "
        "used the first account's values"
    ) in result["data_notes"]


def test_owner_holdings_are_summed_across_accounts(market, monkeypatch):
    market.closes[("OLD", "L")] = flat(50.0)
    holding = {"ticker": "OLD.L", "market_value_gbp": 300.0, "asset_class": "equity", "currency": "GBX"}
    portfolio = {"accounts": [{"holdings": [holding]}, {"holdings": [dict(holding, market_value_gbp=100.0)]}]}
    monkeypatch.setattr(backtest_tools, "build_owner_portfolio", lambda owner: portfolio)
    result = backtest_portfolio(owner="steve", start_date="2009-01-02", end_date="2009-12-31")
    assert [row["value_gbp"] for row in result["holdings"]] == [400.0]


@pytest.mark.parametrize(
    "holding, block",
    [
        ({"asset_class": "bond", "name": "iShares Global Inflation Linked"}, "index_linked"),
        ({"asset_class": "bond", "name": "iShares GBP Ultrashort Bond"}, "cash"),
        ({"asset_class": "bond", "name": "BioPharma Credit"}, "corporate_bonds"),
        ({"asset_class": "bond", "name": "UK Gilts 1-10"}, "intermediate_gilts"),
        ({"asset_class": "commodity", "name": "Physical Gold"}, "gold"),
        ({"asset_class": "commodity", "name": "Physical Silver"}, "commodities"),
        (
            {"asset_class": "commodity", "sub_asset_class": "gold", "name": "ISHARES PHYSICAL METALS PLC ISH"},
            "gold",
        ),
        ({"asset_class": "commodity", "sub_asset_class": "other_commodities", "name": "Gold & Energy"}, "commodities"),
        # sub_asset_class is matched case-insensitively
        ({"asset_class": "commodity", "sub_asset_class": "Gold", "name": "ISHARES PHYSICAL METALS PLC ISH"}, "gold"),
        # an explicit None behaves like an absent key and falls back to the name
        ({"asset_class": "commodity", "sub_asset_class": None, "name": "Physical Gold"}, "gold"),
        ({"asset_class": "commodity", "sub_asset_class": None, "name": "Physical Silver"}, "commodities"),
        # whitespace-only sub_asset_class is treated as absent and falls back to the name
        ({"asset_class": "commodity", "sub_asset_class": "   ", "name": "Physical Gold"}, "gold"),
        # leading and trailing padding are both stripped: lstrip() or rstrip() alone would fail here
        (
            {"asset_class": "commodity", "sub_asset_class": "  Gold  ", "name": "ISHARES PHYSICAL METALS PLC ISH"},
            "gold",
        ),
        # conflict: the recorded sub_asset_class wins over a gold-looking name
        ({"asset_class": "commodity", "sub_asset_class": "other_commodities", "name": "Physical Gold"}, "commodities"),
        # conflict: the recorded sub_asset_class wins over a non-gold name
        ({"asset_class": "commodity", "sub_asset_class": "gold", "name": "Physical Silver"}, "gold"),
        ({"asset_class": "property", "name": "REIT"}, "property"),
        ({"ticker": "CASH.GBP"}, "cash"),
    ],
)
def test_holding_block_mapping(holding, block):
    assert backtest_tools._holding_block(holding) == block


# -- rolling --


def test_rolling_compares_phasing_with_lump_sum(market):
    market.closes[("VWRL", "L")] = path({"2009-01-02": 100, "2011-12-30": 200})
    result = backtest_portfolio(
        weights={"equity": 1}, rolling=True, start_date="2009-01-01", end_date="2010-06-30", over_months=6
    )
    rolling = result["rolling"]
    assert rolling["starts_evaluated"] == 18
    assert rolling["phased_win_rate_pct"] == 0.0  # prices only rose
    assert rolling["diff_pct_of_amount"]["worst"]["pct"] < 0
    assert rolling["phased_win_rate_by_start_year_pct"] == {"2009": 0.0, "2010": 0.0}
    assert rolling["truncated"] is False and rolling["route_changes"] == []
    assert "result" not in result


@pytest.mark.parametrize(
    "first, expected",
    [
        # A mid-month start_date is itself the first start; then the first business day of each month.
        ("2009-01-15", ["2009-01-15", "2009-02-02", "2009-03-02", "2009-04-01"]),
        # A start on the 1st (a Thursday) needs no special case.
        ("2009-01-01", ["2009-01-01", "2009-02-02", "2009-03-02", "2009-04-01"]),
        # A weekend start_date moves to the next business day, still before the next month.
        ("2009-01-17", ["2009-01-19", "2009-02-02", "2009-03-02", "2009-04-01"]),
    ],
)
def test_rolling_starts_begin_on_a_mid_month_start_date(first, expected):
    grid = pd.bdate_range("2008-12-01", "2009-06-30")

    starts = backtest_tools._rolling_starts(grid, pd.Timestamp(first), pd.Timestamp("2009-04-15"))

    assert [grid[i].date().isoformat() for i in starts] == expected


def test_rolling_reports_starts_that_use_another_route(market):
    market.closes[("VWRL", "L")] = flat(start="2009-03-02")
    result = backtest_portfolio(
        weights={"equity": 1}, rolling=True, start_date="2009-01-01", end_date="2009-06-30", over_months=2
    )
    assert result["rolling"]["route_changes"] == ["equity: starts from 2009-03-02 use VWRL.L"]
    # The series list covers every start, not just the first one's route.
    series = _block(result, "equity")["series"]
    assert [s["series"] for s in series] == ["IWRD.L", "VWRL.L"]
    assert series[1]["from"] == "2009-03-02"


def test_rolling_disclosure_and_shares_cover_every_start(market):
    market.closes[("IWRD", "L")] = flat(start="2008-06-02")
    market.closes[("VWRL", "L")] = flat(start="2009-03-02")
    result = backtest_portfolio(
        weights={"equity": 0.5, "cash": 0.5},
        rolling=True,
        start_date="2008-01-01",
        end_date="2009-06-30",
        over_months=2,
        compare_months=2,
    )
    equity = _block(result, "equity")
    assert [s["series"] for s in equity["series"]] == ["IOO.N", "IWRD.L", "VWRL.L"]
    assert [s["proxy"] for s in equity["series"]] == [True, False, False]
    assert equity["series"][0]["from"] == "2008-01-01" and equity["series"][1]["from"] == "2008-06-02"
    assert equity["proxied"] is True
    # Starts until May 2008 run on the Global 100 (a proxy); later ones do not.
    assert result["proxy_share_pct"] == {"min": 0.0, "max": 50.0}
    assert result["price_only_share_pct"] == {"min": 50.0, "max": 50.0}
    assert result["proxy_note"] == "0-50% of starting value proxied across 18 starts from 2008-01-01 to 2009-06-01"
    assert result["rolling"]["route_changes"] == ["equity: starts from 2009-03-02 use VWRL.L"]


# Monthly prices, Jan 2009 .. Feb 2010. A price applies from the 15th of the month before to the 14th of
# its month, so a start, a tranche one month on and a horizon two months on each see one known price.
STEPS = [100, 80, 60, 90, 120, 125, 100, 110, 132, 99, 105, 110, 121, 100]


def _stepped_prices():
    months = pd.period_range("2009-01", periods=len(STEPS), freq="M")
    days = pd.bdate_range("2008-12-15", "2010-02-12")
    keys = (days - pd.Timedelta(days=14)).to_period("M") + 1
    return pd.Series([STEPS[months.get_loc(k)] for k in keys], index=days, dtype=float)


def test_rolling_win_rate_matches_a_hand_count(market):
    market.closes[("VWRL", "L")] = _stepped_prices()
    result = backtest_portfolio(
        weights={"equity": 1},
        rolling=True,
        start_date="2009-01-01",
        end_date="2009-12-31",
        over_months=2,
        compare_months=2,
    )
    rolling = result["rolling"]
    # Half at P0, half at P1, valued at P2; the lump sum buys everything at P0. Phasing wins iff P1 < P0:
    # Jan (80 < 100), Feb (60 < 80), Jun (100 < 125) and Sep (99 < 132): 4 of 12 starts.
    diffs = [50 * p2 * (1 / p1 - 1 / p0) for p0, p1, p2 in zip(STEPS, STEPS[1:], STEPS[2:])]
    assert rolling["starts_evaluated"] == 12
    assert rolling["phased_win_rate_pct"] == 33.3
    assert rolling["diff_pct_of_amount"]["median"] == pytest.approx(float(np.median(diffs)), abs=0.01)
    assert rolling["diff_pct_of_amount"]["best"] == {"pct": round(max(diffs), 2), "start": "2009-02-02"}
    assert rolling["diff_pct_of_amount"]["worst"] == {"pct": round(min(diffs), 2), "start": "2009-03-02"}
    assert rolling["phased_win_rate_by_start_year_pct"] == {"2009": 33.3}


def _real_data_present():
    try:
        from backend.timeseries.boe_rates import boe_series_path
        from backend.timeseries.cache import meta_timeseries_cache_path
    except ImportError:
        return False
    needed = [meta_timeseries_cache_path(s, "L") for s in ("IWRD", "VWRL", "IGLT")]
    needed.append(meta_timeseries_cache_path("IOO", "N"))
    try:
        needed.append(boe_series_path("IUDBEDR"))
    except ValueError:
        return False
    return all(os.path.exists(path) for path in needed)


@pytest.mark.skipif(not _real_data_present(), reason="needs the real data root (IWRD_L, VWRL_L, IOO_N, IGLT_L, BoE)")
def test_real_data_60_40_rolling_win_rate():
    """Opt-in regression on cleaned stored data: run with DATA_ROOT pointing at nestfeather-data.

    The 12-month phasing win rate for 60/40 over Jan 2008 - Oct 2024 starts was 26.2% on the
    2026-10-02 data. The issue's ~22% came from an ad-hoc script that phased out of a 47%-cash
    current mix rather than cash, with a price-only index blend as the pre-2012 equity proxy.
    Moving the pre-2009 equity proxy from Brunner (BUT.L) to the iShares Global 100 (IOO.N)
    took it to 25.7% on the 2026-10-05 data: only the 2008 starts change (91.7% -> 83.3%),
    as the milder 2008 fall leaves fewer months where phasing beat a lump sum.
    """
    result = backtest_portfolio(
        preset="60_40", rolling=True, start_date="2008-01-01", end_date="2024-10-31", over_months=12
    )
    assert result["rolling"]["starts_evaluated"] >= 200
    assert result["rolling"]["phased_win_rate_pct"] == pytest.approx(26.0, abs=3.0)


def test_rolling_skips_starts_whose_horizon_runs_past_the_data(market):
    result = backtest_portfolio(
        weights={"equity": 1}, rolling=True, start_date="2010-06-01", end_date="2011-06-30", over_months=3
    )
    assert result["rolling"]["starts_evaluated"] == 7
    assert result["rolling"]["skipped_horizon_past_data"] == 6
    with pytest.raises(ToolError, match="no monthly start"):
        backtest_portfolio(
            weights={"equity": 1}, rolling=True, start_date="2011-02-01", end_date="2011-06-30", over_months=3
        )


def test_rolling_is_capped(market, monkeypatch):
    monkeypatch.setattr(backtest_tools, "MAX_ROLLING_STARTS", 5)
    result = backtest_portfolio(
        weights={"equity": 1}, rolling=True, start_date="2008-01-01", end_date="2010-06-30", over_months=2
    )
    rolling = result["rolling"]
    assert rolling["truncated"] is True and rolling["starts_evaluated"] == 5
    assert rolling["max_starts"] == 5 and rolling["last_start"] == "2008-05-01"


def test_tool_is_registered():
    import anyio
    from mcp.server.mcpserver import MCPServer

    from nestfeather_advanced.mcp_server import tools

    names = {tool.name for tool in anyio.run(MCPServer.list_tools, tools.mcp)}
    assert "backtest_portfolio" in names


# -- long-history proxies (leonarduk/NestFeather#9879) --


def test_gsci_covers_commodities_before_dbc_as_a_price_only_proxy(market):
    market.closes[("DBC", "N")] = flat(25.0, start="2009-01-02")
    market.indices["SPGSCI"] = path({"2008-01-02": 100.0, "2008-12-31": 50.0, "2009-01-02": 50.0})
    result = backtest_portfolio(weights={"commodities": 1.0}, start_date="2008-01-02", end_date="2010-12-31")
    block = _block(result, "commodities")
    assert [s["series"] for s in block["series"]] == ["SPGSCI", "DBC.N"]
    assert block["series"][0]["basis"] == "price_only" and block["series"][0]["proxy"] is True
    assert result["result"]["worst_fall"]["pct"] == pytest.approx(-50.0, abs=0.5)


def test_gold_future_pays_no_income_so_it_is_total_return(market):
    market.closes[("PHAU", "L")] = flat(80.0, start="2009-01-02")
    market.indices["GOLD"] = flat(900.0)
    result = backtest_portfolio(weights={"gold": 1.0}, start_date="2008-01-02", end_date="2010-12-31")
    first = _block(result, "gold")["series"][0]
    assert first["series"] == "GOLD" and first["basis"] == "total_return" and first["proxy"] is True


def test_long_gilts_use_the_10y_zero_coupon_yield_before_any_20y_series(market):
    market.boe = {"IUDBEDR": flat(0.0), "IUDMNZC": path({"2007-06-01": 5.0, "2008-06-02": 4.0})}
    market.closes[("GLTL", "L")] = flat(100.0, start="2010-01-04")
    result = backtest_portfolio(weights={"long_gilts": 1.0}, start_date="2007-06-01", end_date="2010-12-31")
    series = [s["series"] for s in _block(result, "long_gilts")["series"]]
    assert series == ["SYN_GILT_LONG_FROM_10Y_ZC", "GLTL.L"]
    # A 1pp fall in yield at a 13-year duration is about +13%, plus carry.
    assert result["result"]["final_value_gbp"] > 113_000


def test_grid_reaches_back_to_bank_rate_in_1970():
    assert backtest_series.GRID_START == pd.Timestamp("1970-01-01")


def test_small_cap_value_uses_the_french_portfolio_before_ijs(market):
    market.closes[("IJS", "N")] = flat(50.0, start="2009-01-02")
    market.indices["US_SMALL_VALUE"] = path({"2008-01-02": 100.0, "2008-12-31": 60.0})
    result = backtest_portfolio(weights={"small_cap_value": 1.0}, start_date="2008-01-02", end_date="2010-12-31")
    series = [s["series"] for s in _block(result, "small_cap_value")["series"]]
    assert series == ["US_SMALL_VALUE", "IJS.N"]
    assert result["result"]["worst_fall"]["pct"] == pytest.approx(-40.0, abs=0.5)


def test_gold_gap_between_frankfurt_and_the_future_is_held_flat_in_a_backtest(market):
    market.closes[("PHAU", "L")] = flat(80.0, start="2011-01-04")
    market.indices["GOLD_FRANKFURT"] = path({"2007-06-01": 100.0, "2008-06-02": 120.0}, end="2008-06-02")
    market.indices["GOLD"] = path({"2009-06-01": 500.0, "2010-06-01": 600.0}, start="2009-06-01")
    result = backtest_portfolio(weights={"gold": 1.0}, start_date="2007-06-01", end_date="2010-06-01")
    assert [s["series"] for s in _block(result, "gold")["series"]] == ["GOLD_FRANKFURT", "GOLD"]
    # +20% to the Frankfurt series' end, flat across the gap, then +20% on the future.
    assert result["result"]["final_value_gbp"] == pytest.approx(144_000, rel=0.002)


@pytest.mark.parametrize(
    "start, end, final",
    [
        ("2008-09-01", "2009-03-02", 100_000),  # wholly inside the gap
        ("2008-09-01", "2010-06-01", 120_000),  # starts inside it
        ("2007-06-01", "2009-03-02", 120_000),  # ends inside it
    ],
)
def test_a_backtest_window_inside_the_gold_gap_runs(market, start, end, final):
    # leonarduk/NestFeather#685: these windows used to fail with an IndexError in worst_fall.
    market.closes[("PHAU", "L")] = flat(80.0, start="2011-01-04")
    market.indices["GOLD_FRANKFURT"] = path({"2007-06-01": 100.0, "2008-06-02": 120.0}, end="2008-06-02")
    market.indices["GOLD"] = path({"2009-06-01": 500.0, "2010-06-01": 600.0}, start="2009-06-01")
    result = backtest_portfolio(weights={"gold": 1.0}, start_date=start, end_date=end, amount_gbp=100_000)
    assert result["result"]["final_value_gbp"] == pytest.approx(final, rel=0.002)
    assert result["result"]["worst_fall"]["pct"] == 0.0


def test_an_unpriced_component_is_a_clear_error_not_an_index_error(market, monkeypatch):
    monkeypatch.setattr(backtest_tools, "chain_window", lambda *args, **kwargs: np.full(args[3] - args[2] + 1, np.nan))
    with pytest.raises(ToolError, match="no stored value on some days .* for gold$"):
        backtest_portfolio(weights={"gold": 1.0}, start_date="2008-01-02", end_date="2008-06-02")


def test_an_index_that_stops_is_not_carried_forward_past_its_end(market):
    market.indices["GOLD_FRANKFURT"] = flat(100.0, end="2008-06-02")
    store = backtest_series.SeriesStore(None)
    store.load(backtest_tools.GOLD_FRANKFURT)
    grid = store.fix_grid(pd.Timestamp("2011-12-30"))
    values = store.values(backtest_tools.GOLD_FRANKFURT)
    assert not np.isnan(values[grid.get_loc(pd.Timestamp("2008-06-10"))])  # within the grace days
    assert np.isnan(values[grid.get_loc(pd.Timestamp("2008-07-01"))])


def test_chain_window_bridges_a_gap_only_when_asked():
    # The later array starts past the GRACE_DAYS window, so it cannot be counted from the start.
    early = np.array([1.0, 2.0] + [np.nan] * 8)
    late = np.array([np.nan] * 8 + [10.0, 20.0])
    bridged = backtest_series.chain_window([early, late], [0, 8], 0, 9)
    assert bridged.tolist() == [1.0] + [2.0] * 8 + [4.0]
    gapped = backtest_series.chain_window([early, late], [0, 8], 0, 9, bridge_gaps=False)
    assert gapped[:2].tolist() == [1.0, 2.0] and np.isnan(gapped[2:]).all()


def test_chain_window_carry_back_is_optional():
    # The later array starts two days in, within GRACE_DAYS: by default its first value is
    # carried back over the earlier array's moves; without carry-back those moves are kept.
    early = np.array([1.0, 2.0, 3.0, 3.0])
    late = np.array([np.nan, np.nan, 30.0, 60.0])
    assert backtest_series.chain_window([early, late], [0, 2], 0, 3).tolist() == [1.0, 1.0, 1.0, 2.0]
    kept = backtest_series.chain_window([early, late], [0, 2], 0, 3, carry_back=False)
    assert kept.tolist() == pytest.approx([1.0, 2.0, 3.0, 6.0])


def test_chain_window_holds_a_gap_the_window_starts_in():
    # leonarduk/NestFeather#685: the window opens after the early array stopped and before the later one starts.
    early = np.array([1.0, 2.0] + [np.nan] * 8)
    late = np.array([np.nan] * 8 + [10.0, 20.0])
    out = backtest_series.chain_window([early, late], [0, 8], 4, 9)
    assert out.tolist() == [2.0, 2.0, 2.0, 2.0, 2.0, 4.0]


def test_chain_window_holds_a_gap_the_window_ends_in():
    # leonarduk/NestFeather#685: the later array starts after the window ends.
    early = np.array([1.0, 2.0] + [np.nan] * 8)
    late = np.array([np.nan] * 8 + [10.0, 20.0])
    assert backtest_series.chain_window([early, late], [0, 8], 0, 5).tolist() == [1.0] + [2.0] * 5
    assert backtest_series.chain_window([early, late], [0, 8], 3, 5).tolist() == [2.0] * 3


def test_chain_window_leaves_gaps_open_without_bridging():
    # As the strategy stress test calls it: no return is reported across the gap.
    early = np.array([1.0, 2.0] + [np.nan] * 8)
    late = np.array([np.nan] * 8 + [10.0, 20.0])
    ends_in_gap = backtest_series.chain_window([early, late], [0, 8], 0, 5, bridge_gaps=False, carry_back=False)
    assert np.isnan(ends_in_gap[2:]).all()
    starts_in_gap = backtest_series.chain_window([early, late], [0, 8], 4, 9, bridge_gaps=False, carry_back=False)
    assert np.isnan(starts_in_gap[:4]).all()


def test_chain_window_bridges_a_gap_and_keeps_later_arrays():
    # Gold's shape: Frankfurt stops, a gap, the future starts, then PHAU takes over.
    early = np.array([1.0, 2.0] + [np.nan] * 13)
    future = np.array([np.nan] * 8 + [10.0, 20.0, 20.0, 20.0, 20.0, 20.0, 20.0])
    later = np.array([np.nan] * 13 + [5.0, 10.0])
    out = backtest_series.chain_window([early, future, later], [0, 8, 13], 0, 14)
    assert out.tolist() == [1.0] + [2.0] * 7 + [2.0, 4.0, 4.0, 4.0, 4.0, 4.0, 8.0]


def test_gilts_before_1982_use_the_monthly_yield(market):
    market.boe = {"IUDBEDR": flat(0.0), "GILT10Y_MONTHLY": path({"2007-06-01": 5.0, "2008-06-02": 4.0})}
    market.closes[("IGLT", "L")] = flat(100.0, start="2010-01-04")
    result = backtest_portfolio(weights={"intermediate_gilts": 1.0}, start_date="2007-06-01", end_date="2010-12-31")
    series = [s["series"] for s in _block(result, "intermediate_gilts")["series"]]
    assert series == ["SYN_GILT_10Y_MONTHLY", "IGLT.L"]


def test_load_boe_reads_a_long_history_file_for_a_code_the_backend_does_not_refresh(monkeypatch):
    frame = pd.DataFrame({"Date": pd.to_datetime(["1982-01-04", "1982-01-05"]), "Value": [14.1, 14.2]})
    monkeypatch.setattr(backtest_series, "_long_history", lambda name: frame if name == "IUDMNZC" else pd.DataFrame())
    assert backtest_series.load_boe("IUDMNZC").tolist() == [14.1, 14.2]
    assert backtest_series.load_index_closes("IUDMNZC").empty  # no Close column: not an index


# -- asset-class proxies (leonarduk/NestFeather#9944) --


def test_index_linked_adds_lagged_rpi_to_the_real_yield(market):
    market.boe = {
        "IUDBEDR": flat(0.0),
        "IUDMRZC": flat(0.0),  # a zero real yield: the return is inflation alone
        "RPI": pd.Series([100.0, 110.0], index=pd.to_datetime(["2006-10-01", "2007-10-01"])),
    }
    market.closes[("INXG", "L")] = flat(100.0, start="2010-01-04")
    result = backtest_portfolio(weights={"index_linked": 1.0}, start_date="2007-06-01", end_date="2008-06-02")
    assert [s["series"] for s in _block(result, "index_linked")["series"]] == ["SYN_LINKER_FROM_10Y_REAL"]
    # Lagged 8 months, the 2006-10 -> 2007-10 rise of 10% runs from 2007-06 to 2008-06.
    assert result["result"]["final_value_gbp"] == pytest.approx(110_000, rel=0.002)


def test_corporate_bonds_use_the_gilt_plus_spread_yield_before_slxx(market):
    market.boe = {"IUDBEDR": flat(0.0), "CORP_YIELD_PROXY": path({"2007-06-01": 6.0, "2008-06-02": 7.0})}
    market.closes[("SLXX", "L")] = flat(100.0, start="2010-01-04")
    result = backtest_portfolio(weights={"corporate_bonds": 1.0}, start_date="2007-06-01", end_date="2010-12-31")
    series = [s["series"] for s in _block(result, "corporate_bonds")["series"]]
    assert series == ["SYN_CORP_FROM_GILT_PLUS_US_SPREAD", "SLXX.L"]


def test_property_runs_on_us_real_estate_then_uk_property_companies(market):
    market.indices["US_REAL_ESTATE"] = flat(100.0)
    market.indices["UK_PROPERTY"] = flat(50.0, start="2009-01-02")
    result = backtest_portfolio(weights={"property": 1.0}, start_date="2008-01-02", end_date="2010-12-31")
    series = _block(result, "property")["series"]
    assert [s["series"] for s in series] == ["US_REAL_ESTATE", "UK_PROPERTY"]
    assert series[0]["basis"] == "total_return" and series[1]["basis"] == "price_only"


def test_monthly_commodities_come_before_the_gsci(market):
    market.indices["COMMODITIES_MONTHLY"] = flat(100.0)
    market.indices["SPGSCI"] = flat(50.0, start="2009-01-02")
    market.closes[("DBC", "N")] = flat(25.0, start="2010-01-04")
    result = backtest_portfolio(weights={"commodities": 1.0}, start_date="2008-01-02", end_date="2011-06-30")
    series = [s["series"] for s in _block(result, "commodities")["series"]]
    assert series == ["COMMODITIES_MONTHLY", "SPGSCI", "DBC.N"]


def test_a_property_holding_stands_in_on_the_property_block():
    assert backtest_tools._holding_block({"ticker": "LAND.L", "asset_class": "property", "name": "Land Sec"}) == (
        "property"
    )
