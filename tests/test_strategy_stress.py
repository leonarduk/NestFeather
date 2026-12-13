"""sleeve_forward_returns: sleeve returns for the strategy stress test (leonarduk/NestFeather#9879)."""

import datetime as dt

import pandas as pd
import pytest

from nestfeather_advanced import strategy_stress
from tests.mcp_server.test_backtest_tools import flat, market, path  # noqa: F401  (market is a fixture)

HORIZONS = {"1m": 30, "1y": 365}
EVENT = dt.date(2008, 9, 15)


def test_returns_follow_the_block_chain_and_name_the_series(market):  # noqa: F811
    # The base is the pre-event close (Friday 2008-09-12), not the event-day close.
    market.indices["US_MARKET"] = path({"2008-09-12": 100.0, "2008-10-15": 80.0, "2009-09-15": 110.0})
    market.closes[("IOO", "N")] = flat(float("nan"))
    market.closes[("IWRD", "L")] = flat(float("nan"))
    market.closes[("VWRL", "L")] = flat(float("nan"))
    returns, basis, series = strategy_stress.sleeve_forward_returns("equity", EVENT, HORIZONS)
    assert returns == pytest.approx({"1m": -0.20, "1y": 0.10})
    assert series == "US_MARKET"
    assert basis == "total"  # a total-return index


def test_policy_keys_map_to_blocks(market):  # noqa: F811
    market.boe["IUDMNPY"] = path({"2008-09-12": 5.0, "2008-10-15": 4.0})
    market.closes[("IGLT", "L")] = flat(100.0, start="2010-06-01")  # the ETF starts after the window
    returns, basis, series = strategy_stress.sleeve_forward_returns("bond", EVENT, HORIZONS)
    assert series.startswith("SYN_GILT_10Y")
    assert basis == "total"
    assert returns["1m"] > 0.07  # 1pp fall at an 8-year duration, plus carry
    assert strategy_stress.sleeve_forward_returns("broad_equity", EVENT, HORIZONS) is not None


def _usd_history(data, start="1971-01-04", end="2011-12-30"):
    """Business days ``start``..``end``, with USD FX stored over the same days."""
    days = pd.bdate_range(start, end)
    data.fx["USD"] = pd.Series(0.5, index=days)
    return days


def test_black_monday_includes_the_event_day_move(market):  # noqa: F811
    """The base is the pre-event close, so 1d is the 19 Oct 1987 crash, not the 20 Oct rebound."""
    days = _usd_history(market)
    us = pd.Series(100.0, index=days)
    us.loc["1987-10-19"] = 80.0
    us.loc["1987-10-20":] = 82.0
    market.indices["US_MARKET"] = us
    returns, _, series = strategy_stress.sleeve_forward_returns("equity", dt.date(1987, 10, 19), {"1d": 1})
    assert series.startswith("US_MARKET")
    assert returns["1d"] == pytest.approx(82.0 / 100.0 - 1.0)


@pytest.mark.parametrize("first_day", ["1987-10-19", "1987-10-21"])
def test_a_series_first_stored_on_or_after_the_event_day_has_no_base(market, first_day):  # noqa: F811
    # The backtest's grace days would carry a later close back as the base: not here.
    _usd_history(market)
    market.indices["US_MARKET"] = pd.Series(100.0, index=pd.bdate_range(first_day, "2011-12-30"))
    assert strategy_stress.sleeve_forward_returns("equity", dt.date(1987, 10, 19), {"1d": 1}) is None


def test_a_series_that_stopped_before_the_event_has_no_base(market):  # noqa: F811
    _usd_history(market)
    market.indices["US_MARKET"] = pd.Series(100.0, index=pd.bdate_range("1971-01-04", "1987-06-30"))
    assert strategy_stress.sleeve_forward_returns("equity", dt.date(1987, 10, 19), {"1d": 1}) is None


def test_an_event_after_the_stored_data_has_no_returns(market):  # noqa: F811
    # The pre-event close is the last grid day: answered, but no horizon has an end price.
    returns, _, _ = strategy_stress.sleeve_forward_returns("equity", dt.date(2011, 12, 31), {"1d": 1})
    assert returns == {"1d": None}


def test_cash_accrues_bank_rate(market):  # noqa: F811
    market.boe["IUDBEDR"] = flat(5.0)
    market.closes[("IGLS", "L")] = flat(100.0, start="2010-06-01")  # the ETF starts after the window
    returns, basis, series = strategy_stress.sleeve_forward_returns("short_gilts", dt.date(2008, 1, 2), HORIZONS)
    assert returns["1y"] == pytest.approx(0.05, abs=0.003)
    assert basis == "total" and series == "CASH_AS_SHORT_GILTS"


@pytest.mark.parametrize("sleeve", ["property", "multi_asset", "overseas_government", "nonsense"])
def test_sleeves_without_a_block_have_no_answer(market, sleeve):  # noqa: F811
    assert strategy_stress.sleeve_forward_returns(sleeve, EVENT, HORIZONS) is None


def test_no_history_on_the_event_date_has_no_answer(market):  # noqa: F811
    market.closes[("PHAU", "L")] = flat(80.0, start="2009-01-02")
    assert strategy_stress.sleeve_forward_returns("gold", EVENT, HORIZONS) is None


def test_horizon_past_the_stored_data_is_none(market):  # noqa: F811
    returns, _, _ = strategy_stress.sleeve_forward_returns("equity", dt.date(2011, 6, 1), HORIZONS)
    assert returns["1m"] == pytest.approx(0.0)
    assert returns["1y"] is None


def test_unloadable_series_has_no_answer(market):  # noqa: F811
    market.fx.pop("USD")
    market.closes[("PHAU", "L")] = flat(80.0)
    assert strategy_stress.sleeve_forward_returns("gold", EVENT, HORIZONS) is None


def test_no_horizons_has_no_answer(market):  # noqa: F811
    assert strategy_stress.sleeve_forward_returns("equity", EVENT, {}) is None


def test_event_before_the_grid_starts_has_no_answer(market):  # noqa: F811
    # The grid starts in 1970; a 1968 event must not be answered from the first 1970 day,
    # even though the US market index (like the real file) reaches back to 1926.
    market.indices["US_MARKET"] = pd.Series(100.0, index=pd.bdate_range("1965-01-04", "2011-12-30"))
    market.fx["USD"] = pd.Series(0.5, index=pd.bdate_range("1965-01-04", "2011-12-30"))
    assert strategy_stress.sleeve_forward_returns("equity", dt.date(1968, 10, 17), HORIZONS) is None


def test_a_1973_event_is_answered_from_the_1970_grid(market):  # noqa: F811
    days = pd.bdate_range("1971-01-04", "2011-12-30")
    market.fx["USD"] = pd.Series(0.5, index=days)
    market.indices["US_MARKET"] = pd.Series(100.0, index=days)
    market.indices["US_MARKET"].loc["1974-01-01":] = 70.0
    horizons = {"1d": 1, "1y": 365}
    returns, _, series = strategy_stress.sleeve_forward_returns("equity", dt.date(1973, 10, 17), horizons)
    assert series.startswith("US_MARKET")
    assert returns == pytest.approx({"1d": 0.0, "1y": -0.30})


def test_monthly_gilt_yields_answer_only_horizons_of_a_month_or_more(market):  # noqa: F811
    days = pd.bdate_range("1970-01-01", "1981-12-31")
    market.boe = {"IUDBEDR": flat(0.0), "GILT10Y_MONTHLY": pd.Series(10.0, index=days)}
    horizons = {"1d": 1, "1w": 7, "1m": 30, "1y": 365}
    returns, _, series = strategy_stress.sleeve_forward_returns("intermediate_gilts", dt.date(1973, 10, 17), horizons)
    assert series == "SYN_GILT_10Y_MONTHLY"
    assert returns["1d"] is None and returns["1w"] is None
    assert returns["1m"] == pytest.approx(0.10 * 22 / 252, rel=0.15)  # a month of carry at 10%
    assert returns["1y"] == pytest.approx(0.105, abs=0.01)


def test_no_gold_return_across_the_1999_2000_gap(market):  # noqa: F811
    market.closes[("PHAU", "L")] = flat(80.0, start="2011-01-04")
    market.indices["GOLD_FRANKFURT"] = flat(100.0, end="2008-06-02")
    market.indices["GOLD"] = flat(500.0, start="2009-06-01")
    returns, _, _ = strategy_stress.sleeve_forward_returns("gold", dt.date(2008, 3, 3), HORIZONS)
    assert returns["1m"] == pytest.approx(0.0)
    assert returns["1y"] is None


def test_the_monthly_floor_applies_only_where_the_monthly_series_is_used(market):  # noqa: F811
    # Monthly gilt yields to 1981, then the daily zero-coupon series from 1982-01-04: span
    # positions and horizon positions are both grid positions, so only horizons that touch
    # the monthly span lose their sub-month answers.
    market.boe = {
        "IUDBEDR": flat(0.0),
        "GILT10Y_MONTHLY": pd.Series(10.0, index=pd.bdate_range("1970-01-01", "1981-12-31")),
        "IUDMNZC": pd.Series(10.0, index=pd.bdate_range("1982-01-04", "2011-12-30")),
    }
    horizons = {"1d": 1, "1w": 7, "1m": 30}
    before, _, label = strategy_stress.sleeve_forward_returns("intermediate_gilts", dt.date(1981, 12, 14), horizons)
    assert label == "SYN_GILT_10Y_MONTHLY -> SYN_GILT_10Y_ZC"
    assert before["1d"] is None and before["1w"] is None and before["1m"] is not None
    after, _, label = strategy_stress.sleeve_forward_returns("intermediate_gilts", dt.date(1982, 3, 1), horizons)
    assert label == "SYN_GILT_10Y_ZC"
    assert None not in after.values()


def test_monthly_commodities_answer_only_a_month_or_more(market):  # noqa: F811
    days = pd.bdate_range("1971-01-04", "2011-12-30")
    market.fx["USD"] = pd.Series(0.5, index=days)
    market.indices["COMMODITIES_MONTHLY"] = pd.Series(100.0, index=days)
    horizons = {"1d": 1, "1w": 7, "1m": 30}
    returns, basis, series = strategy_stress.sleeve_forward_returns("commodities", dt.date(1973, 10, 17), horizons)
    assert series == "COMMODITIES_MONTHLY" and basis == "price"
    assert returns == {"1d": None, "1w": None, "1m": pytest.approx(0.0)}


def test_property_sleeve_has_a_block(market):  # noqa: F811
    # The base is the pre-event close (Friday 2008-09-12), so the series must start by then.
    market.indices["US_REAL_ESTATE"] = path({"2008-09-12": 100.0, "2008-10-15": 70.0})
    returns, _, series = strategy_stress.sleeve_forward_returns("property", EVENT, {"1m": 30})
    assert series == "US_REAL_ESTATE" and returns["1m"] == pytest.approx(-0.30)


@pytest.mark.parametrize(
    "sleeve, series, one_day",
    [
        ("equity_growth", "US_LARGE_GROWTH", -0.20),
        ("equity_value", "US_LARGE_VALUE", -0.20),
        ("equity_income", "US_HIGH_DIVIDEND_MONTHLY", None),
        ("low_volatility", "US_LOW_VARIANCE_MONTHLY", None),
    ],
)
def test_equity_styles_reach_back_on_their_french_portfolios(market, sleeve, series, one_day):  # noqa: F811
    """Monthly portfolios interpolated daily answer a month, never a day."""
    days = _usd_history(market)
    index = pd.Series(100.0, index=days)
    index.loc["1990-08-02":] = 80.0
    market.indices[series] = index
    returns, basis, used = strategy_stress.sleeve_forward_returns(sleeve, dt.date(1990, 8, 2), {"1d": 1, "1m": 30})
    assert used == series
    assert basis == "total"
    assert returns["1m"] == pytest.approx(-0.20)
    assert returns["1d"] == (None if one_day is None else pytest.approx(one_day))
