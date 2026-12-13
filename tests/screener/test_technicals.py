from datetime import date

import numpy as np
import pandas as pd
import pytest

from nestfeather_advanced.screener import technicals as tech

TODAY = date(2026, 10, 2)
META = {"ticker": "ADBE.N", "exchange": "N", "currency": "USD", "name": "Adobe"}


def _closes(values, end="2026-10-02"):
    index = pd.bdate_range(end=end, periods=len(values))
    return pd.Series(np.asarray(values, dtype=float), index=index)


def _loader(series_by_ticker):
    def load(ticker, days):
        return series_by_ticker.get(ticker, pd.Series(dtype=float))

    return load


def _profile(prices, meta=META, today=TODAY):
    return tech.instrument_technicals(meta["ticker"], load_prices=_loader(prices), meta=meta, today=today)


# ─────────────────────────── indicators ───────────────────────────


def test_rsi_is_100_for_only_gains_and_0_for_only_losses():
    assert tech.rsi(_closes(np.arange(1, 40))) == 100.0
    assert tech.rsi(_closes(np.arange(40, 1, -1))) == pytest.approx(0.0)


def test_rsi_matches_wilder_reference_series():
    # The worked example StockCharts uses for Wilder's RSI: 70.53 at the 15th close,
    # then 66.32 after the next one.
    closes = [
        44.3389,
        44.0902,
        44.1497,
        43.6124,
        44.3278,
        44.8264,
        45.0955,
        45.4245,
        45.8433,
        46.0826,
        45.8931,
        46.0328,
        45.6140,
        46.2820,
        46.2820,
    ]
    assert tech.rsi(_closes(closes)) == pytest.approx(70.53, abs=0.01)
    assert tech.rsi(_closes(closes + [46.0028])) == pytest.approx(66.32, abs=0.01)


def test_rsi_needs_more_closes_than_its_period():
    assert tech.rsi(_closes(np.arange(1, 15))) is None


def test_moving_averages_mark_an_uptrend_and_the_golden_cross():
    closes = _closes(np.r_[np.linspace(200, 100, 250), np.linspace(100, 260, 250)])

    ma = tech.moving_averages(closes)

    assert ma.trend == "uptrend"
    assert ma.cross_state == "golden"
    assert ma.last_cross == "golden"
    assert ma.last_cross_date is not None
    assert ma.vs_sma_200 > ma.vs_sma_50 > 0


def test_moving_averages_mark_a_downtrend_and_the_death_cross():
    closes = _closes(np.r_[np.linspace(100, 200, 250), np.linspace(200, 80, 250)])

    ma = tech.moving_averages(closes)

    assert ma.trend == "downtrend"
    assert ma.cross_state == "death"
    assert ma.last_cross == "death"


def test_long_average_is_none_without_200_closes():
    ma = tech.moving_averages(_closes(np.linspace(100, 120, 120)))

    assert ma.sma_50 is not None
    assert ma.sma_200 is None
    assert ma.trend is None and ma.cross_state is None


def test_macd_reports_the_latest_crossover_direction():
    falling_then_rising = _closes(np.r_[np.linspace(150, 100, 100), np.linspace(100, 140, 60)])

    result = tech.macd(falling_then_rising)

    assert result.last_crossover == "bullish"
    assert result.histogram > 0
    assert result.macd == pytest.approx(result.signal + result.histogram, abs=1e-3)


def test_bollinger_percent_b_is_above_one_after_a_breakout():
    closes = _closes([100.0] * 19 + [130.0])

    result = tech.bollinger(closes)

    assert result.upper > result.middle > result.lower
    assert result.percent_b > 1


def test_range_52w_position_and_distance_from_high():
    closes = _closes([100, 150, 50, 75])

    result = tech.range_52w(closes)

    assert result.high == 150 and result.low == 50
    assert result.position == pytest.approx(0.25)
    assert result.from_high == pytest.approx(-0.5)


def test_period_return_is_none_when_history_is_too_short():
    closes = _closes(np.linspace(100, 110, 30))

    assert tech.period_return(closes, 365) is None
    assert tech.period_return(closes, 7) is not None


# ─────────────────────────── profile ───────────────────────────


def test_profile_assembles_readings_relative_strength_and_signals():
    own = _closes(np.r_[np.linspace(200, 100, 300), np.linspace(100, 260, 300)])
    bench = _closes(np.linspace(100, 110, 600))

    result = _profile({"ADBE.N": own, "VUSA.L": bench})

    assert result.ticker == "ADBE.N"
    assert result.price == pytest.approx(260)
    assert result.price_currency == "USD"
    assert result.as_of == "2026-10-02"
    assert result.relative_strength.benchmark.ticker == "VUSA.L"
    assert result.relative_strength.excess_1y > 0
    assert result.rsi.zone == "overbought"
    assert set(result.returns) == {"1m", "3m", "6m", "1y"}
    assert any("uptrend" in s for s in result.signals)
    assert any("outperformed" in s for s in result.signals)
    assert result.data_quality.price_stale is False
    assert result.data_quality.data_points == 600


def test_profile_without_history_returns_empty_readings_and_a_warning():
    result = _profile({})

    assert result.price is None
    assert result.rsi.value is None
    assert result.signals == []
    assert "No price history" in result.data_quality.warnings[0]


def test_profile_flags_stale_and_short_history():
    own = _closes(np.linspace(100, 120, 60), end="2026-09-01")

    result = _profile({"ADBE.N": own})

    assert result.data_quality.price_stale is True
    warnings = " ".join(result.data_quality.warnings)
    assert "2026-09-01" in warnings and "Only 60 closes" in warnings
    # A missing benchmark leaves relative strength empty without failing.
    assert result.relative_strength.excess_3m is None


def test_profile_survives_a_failing_benchmark_loader():
    own = _closes(np.linspace(100, 120, 300))

    def load(ticker, days):
        if ticker == "VUSA.L":
            raise RuntimeError("offline")
        return own

    result = tech.instrument_technicals("ADBE.N", load_prices=load, meta=META, today=TODAY)

    assert result.price == pytest.approx(120)
    assert any("VUSA.L" in w and "offline" in w for w in result.data_quality.warnings)


def test_instrument_that_is_its_own_benchmark_reuses_its_series():
    meta = dict(META, benchmark="ADBE.N", benchmark_name="Adobe")
    own = _closes(np.linspace(100, 130, 600))
    loads = []

    def load(ticker, days):
        loads.append(ticker)
        return own if ticker == "ADBE.N" else pd.Series(dtype=float)

    result = tech.instrument_technicals("ADBE.N", load_prices=load, meta=meta, today=TODAY)

    rs = result.relative_strength
    assert rs.benchmark.ticker == "ADBE.N"
    assert loads == ["ADBE.N"]  # the benchmark is not loaded a second time
    assert rs.benchmark_return_basis == result.return_basis
    assert rs.excess_3m == pytest.approx(0.0) and rs.excess_1y == pytest.approx(0.0)


def test_bond_fund_is_not_compared_with_an_equity_index():
    meta = {"ticker": "ERNS.L", "exchange": "L", "instrumentType": "ETF", "name": "GBP Ultrashort Bond UCITS ETF"}
    own = _closes(np.linspace(100, 104, 600))
    equity = _closes(np.linspace(100, 125, 600))

    result = _profile({"ERNS.L": own, "FTAL.L": equity}, meta=meta)

    rs = result.relative_strength
    assert rs.benchmark.ticker is None and rs.benchmark.asset_class == "cash"
    assert rs.excess_3m is None and rs.excess_1y is None
    assert result.returns["1y"] is not None
    assert not any("underperformed" in s or "outperformed" in s for s in result.signals)
    assert any("No comparable benchmark" in w for w in result.data_quality.warnings)


def test_bond_fund_with_a_metadata_benchmark_is_compared_with_it():
    meta = {"ticker": "IGLT.L", "exchange": "L", "instrumentType": "ETF", "name": "iShares Core UK Gilts"}
    meta = dict(meta, benchmark="GLTS.L", benchmark_name="UK gilts")
    own = _closes(np.linspace(100, 104, 600))

    result = _profile({"IGLT.L": own, "GLTS.L": _closes(np.linspace(100, 102, 600))}, meta=meta)

    assert result.relative_strength.benchmark.ticker == "GLTS.L"
    assert result.relative_strength.excess_1y > 0
    assert any("outperformed UK gilts" in s for s in result.signals)


def test_profile_requires_a_ticker():
    with pytest.raises(ValueError, match="ticker is required"):
        tech.instrument_technicals(" ", load_prices=_loader({}), meta={})


# ─────────────────────────── total return (nestfeather#9370) ───────────────────────────


def _dividend_loader(by_symbol):
    """``load_dividends`` stand-in: a Series per symbol, ``None`` ("no history") otherwise."""

    calls = []

    def load(symbol, exchange):
        calls.append((symbol, exchange))
        return by_symbol.get(symbol)

    load.calls = calls
    return load


def test_returns_reinvest_dividends_but_price_readings_stay_on_price():
    own = _closes(np.full(600, 100.0))
    bench = _closes(np.full(600, 100.0))
    # A 1.00 quarterly dividend on a flat price: price return 0, total return ~4% a year.
    ex_dates = own.index[-260::65]
    loader = _dividend_loader({"ADBE": pd.Series(1.0, index=ex_dates), "VUSA": pd.Series(dtype=float)})

    result = tech.instrument_technicals(
        "ADBE.N", load_prices=_loader({"ADBE.N": own, "VUSA.L": bench}), meta=META, today=TODAY, load_dividends=loader
    )
    price_only = _profile({"ADBE.N": own, "VUSA.L": bench})

    assert result.return_basis == "total"
    assert result.returns["1y"] == pytest.approx(1.01**4 - 1, abs=1e-4)
    assert price_only.returns["1y"] == pytest.approx(0.0)
    # VUSA has a stored history with no dividends: a genuine total return equal to its price return.
    assert result.relative_strength.benchmark_return_basis == "total"
    assert result.relative_strength.excess_1y == pytest.approx(1.01**4 - 1, abs=1e-4)
    assert result.price == price_only.price == pytest.approx(100.0)
    assert result.moving_averages == price_only.moving_averages
    assert result.rsi == price_only.rsi
    assert result.bollinger == price_only.bollinger
    assert result.range_52w == price_only.range_52w
    assert ("ADBE", "N") in loader.calls


def test_missing_dividend_history_falls_back_to_price_return_with_a_warning():
    own = _closes(np.linspace(100, 110, 600))
    bench = _closes(np.linspace(100, 105, 600))

    result = tech.instrument_technicals(
        "ADBE.N",
        load_prices=_loader({"ADBE.N": own, "VUSA.L": bench}),
        meta=META,
        today=TODAY,
        load_dividends=_dividend_loader({}),
    )

    assert result.return_basis == "price"
    assert result.relative_strength.benchmark_return_basis == "price"
    assert result.returns["1y"] == pytest.approx(tech.period_return(own, 365))
    warnings = " ".join(result.data_quality.warnings)
    assert "No dividend history is stored for ADBE.N" in warnings
    assert "No dividend history is stored for VUSA.L" in warnings


def test_benchmark_basis_is_empty_without_a_benchmark():
    meta = {"ticker": "ERNS.L", "exchange": "L", "instrumentType": "ETF", "name": "GBP Ultrashort Bond UCITS ETF"}
    own = _closes(np.linspace(100, 104, 600))

    result = tech.instrument_technicals(
        "ERNS.L",
        load_prices=_loader({"ERNS.L": own}),
        meta=meta,
        today=TODAY,
        load_dividends=_dividend_loader({"ERNS": pd.Series(dtype=float)}),
    )

    assert result.return_basis == "total"
    assert result.relative_strength.benchmark_return_basis is None


def _series(values):
    return pd.Series(values, index=pd.date_range("2026-01-01", periods=len(values), freq="D"), dtype=float)


def test_last_cross_ignores_a_touch_that_turns_back():
    slow = _series([10, 10, 10, 10, 10])

    assert tech._last_cross(_series([9, 9.5, 10, 9.5, 9]), slow) == (None, None)


def test_last_cross_through_an_equal_day_is_dated_to_the_new_side():
    slow = _series([10, 10, 10, 10, 10])

    assert tech._last_cross(_series([9, 9.5, 10, 10.5, 11]), slow) == ("up", "2026-01-04")
    assert tech._last_cross(_series([11, 10, 10, 9, 8]), slow) == ("down", "2026-01-04")
