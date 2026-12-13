from datetime import UTC, datetime, timedelta

import pandas as pd
import pytest

import nestfeather_advanced.screener as screener_module
from backend import config
from nestfeather_advanced.screener import (
    Fundamentals,
    _parse_float,
    _parse_int,
    fetch_fundamentals,
    screen,
)


@pytest.fixture
def empty_yahoo_ticker(monkeypatch):
    class _EmptyTicker:
        info = {}

    monkeypatch.setattr("nestfeather_advanced.screener.yf.Ticker", lambda *_args, **_kwargs: _EmptyTicker())


def test_parse_float():
    assert _parse_float("1.23") == 1.23
    assert _parse_float("None") is None
    assert _parse_float(None) is None
    assert _parse_float("") is None
    assert _parse_float("abc") is None


def test_parse_int():
    assert _parse_int("123") == 123
    assert _parse_int("None") is None
    assert _parse_int(None) is None
    assert _parse_int("") is None
    assert _parse_int("1.2") is None
    assert _parse_int("abc") is None


def test_fetch_fundamentals_caching_and_ttl(monkeypatch, empty_yahoo_ticker):
    sample = {"Name": "Foo", "PERatio": "10.2"}
    call_count = {"n": 0}

    class MockResp:
        def raise_for_status(self):
            pass

        def json(self):
            return sample

    def mock_get(url, params, timeout):
        call_count["n"] += 1
        return MockResp()

    monkeypatch.setattr(config.settings, "alpha_vantage_key", "test-key")
    monkeypatch.setattr("nestfeather_advanced.screener.requests.get", mock_get)
    monkeypatch.setattr("nestfeather_advanced.screener._CACHE", {})
    monkeypatch.setattr("nestfeather_advanced.screener._CACHE_TTL_SECONDS", 60)

    current_time = [datetime(2024, 1, 1, tzinfo=UTC)]

    class FakeDateTime:
        @classmethod
        def now(cls, tz):
            return current_time[0]

    monkeypatch.setattr("nestfeather_advanced.screener.datetime", FakeDateTime)

    f1 = fetch_fundamentals("aapl")
    assert call_count["n"] == 1
    assert f1.pe_ratio == 10.2

    current_time[0] += timedelta(seconds=30)
    f2 = fetch_fundamentals("aapl")
    assert call_count["n"] == 1
    assert f1 is f2

    current_time[0] += timedelta(seconds=31)
    f3 = fetch_fundamentals("aapl")
    assert call_count["n"] == 2
    assert f3.pe_ratio == 10.2


@pytest.mark.parametrize(
    "kwargs, expected",
    [
        ({}, ["AAA", "BBB"]),
        ({"peg_max": 1.0, "eps_min": 2}, ["AAA"]),
        ({"peg_max": 0.4, "eps_min": 2}, []),
    ],
)
def test_screen_filters_multiple_tickers(monkeypatch, kwargs, expected):
    def mock_fetch(ticker):
        if ticker == "AAA":
            return Fundamentals(ticker="AAA", peg_ratio=0.5, eps=5)
        return Fundamentals(ticker="BBB", peg_ratio=2.0, eps=1)

    monkeypatch.setattr("nestfeather_advanced.screener.fetch_fundamentals", mock_fetch)

    result = screen(["AAA", "BBB"], **kwargs)
    assert [r.ticker for r in result] == expected


# Yahoo annual statements (#686): rows are line items, columns fiscal periods, newest first.
_FY26 = pd.Timestamp("2026-03-31")
_FY25 = pd.Timestamp("2025-03-31")
# BME.L FY2026-03 figures; revenue is illustrative.
_BME_INCOME = {"EBIT": 378e6, "Interest Expense": 151e6, "Total Revenue": 2_500e6}
_BME_BALANCE = {
    "Total Assets": 3_973e6,
    "Total Liabilities Net Minority Interest": 3_175e6,
    "Retained Earnings": 184e6,
    "Working Capital": 383e6,
}
_BME_INFO = {"trailingPE": 12.0, "marketCap": 3_000_000_000, "currency": "GBp", "financialCurrency": "GBP"}


def _statement(rows):
    """A Yahoo-shaped statement with ``rows`` for FY26 and an older, partly empty FY25."""

    return pd.DataFrame({_FY26: rows, _FY25: {key: float("nan") for key in rows}})


def _yahoo_with_statements(monkeypatch, info, income=None, balance=None, fail=False):
    class _Ticker:
        def __init__(self, symbol):
            self.info = info

        @property
        def income_stmt(self):
            if fail:
                raise RuntimeError("statements endpoint down")
            return _statement(_BME_INCOME if income is None else income)

        @property
        def balance_sheet(self):
            return _statement(_BME_BALANCE if balance is None else balance)

    monkeypatch.setattr("nestfeather_advanced.screener.yf.Ticker", _Ticker)


def _expected_bme_z(market_cap=3e9):
    ta, tl = 3_973e6, 3_175e6
    return 1.2 * 383e6 / ta + 1.4 * 184e6 / ta + 3.3 * 378e6 / ta + 0.6 * market_cap / tl + 1.0 * 2_500e6 / ta


def test_yahoo_statements_give_interest_cover_balance_totals_and_altman_z(monkeypatch):
    _yahoo_with_statements(monkeypatch, _BME_INFO)

    f = screener_module._fetch_fundamentals_from_yahoo("BME.L")

    assert f.interest_coverage == pytest.approx(378 / 151, abs=1e-4)
    assert (f.ebit, f.total_assets, f.total_liabilities) == (378_000_000, 3_973_000_000, 3_175_000_000)
    assert (f.retained_earnings, f.working_capital) == (184_000_000, 383_000_000)
    assert f.statements_as_of == "2026-03-31"
    assert f.altman_z == pytest.approx(_expected_bme_z(), abs=1e-4)
    # The info-based fields are still there.
    assert (f.pe_ratio, f.market_cap) == (12.0, 3_000_000_000)


def test_yahoo_missing_statement_rows_stay_null_not_zero(monkeypatch):
    income = {k: v for k, v in _BME_INCOME.items() if k != "Interest Expense"}
    balance = {k: v for k, v in _BME_BALANCE.items() if k != "Working Capital"}
    _yahoo_with_statements(monkeypatch, _BME_INFO, income=income, balance=balance)

    f = screener_module._fetch_fundamentals_from_yahoo("BME.L")

    assert f.interest_coverage is None
    assert f.working_capital is None
    assert f.altman_z is None
    assert f.ebit == 378_000_000


def test_yahoo_zero_interest_expense_gives_no_interest_cover(monkeypatch):
    _yahoo_with_statements(monkeypatch, _BME_INFO, income={**_BME_INCOME, "Interest Expense": 0.0})

    assert screener_module._fetch_fundamentals_from_yahoo("BME.L").interest_coverage is None


def test_yahoo_negative_interest_expense_is_taken_as_a_cost(monkeypatch):
    _yahoo_with_statements(monkeypatch, _BME_INFO, income={**_BME_INCOME, "Interest Expense": -151e6})

    assert screener_module._fetch_fundamentals_from_yahoo("BME.L").interest_coverage == pytest.approx(2.5033, abs=1e-4)


_Z_INPUTS = {
    "working_capital": 383e6,
    "retained_earnings": 184e6,
    "ebit": 378e6,
    "sales": 2_500e6,
    "total_assets": 3_973e6,
    "total_liabilities": 3_175e6,
}


@pytest.mark.parametrize(
    "overrides, market_cap",
    [
        ({"total_assets": 0.0}, 3_000_000_000),
        ({"total_assets": -1.0}, 3_000_000_000),
        ({"total_liabilities": 0.0}, 3_000_000_000),
        ({"total_liabilities": -1.0}, 3_000_000_000),
        ({}, 0),
        ({}, -1),
    ],
)
def test_altman_z_is_null_on_non_positive_totals_or_market_cap(overrides, market_cap):
    assert screener_module._altman_z({**_Z_INPUTS, **overrides}, market_cap) is None


def test_altman_z_is_computed_from_positive_inputs():
    assert screener_module._altman_z(_Z_INPUTS, 3_000_000_000) == pytest.approx(_expected_bme_z(), abs=1e-4)


def _stored_fx(monkeypatch, rates):
    """Stored GBP-per-unit rates by currency; a currency not in ``rates`` has no history."""

    def _load(curr, start=None, end=None):
        if curr not in rates:
            return pd.DataFrame(columns=["Date", "Rate"])
        return pd.DataFrame({"Date": pd.to_datetime(["2026-10-08", "2026-10-09"]), "Rate": [0.0, rates[curr]]})

    monkeypatch.setattr("backend.timeseries.cache.load_fx_history", _load)


@pytest.mark.parametrize(
    "info_update",
    [
        # Pence quote reporting in EUR with no stored EUR rate: no conversion.
        {"financialCurrency": "EUR"},
        {"financialCurrency": None},
        {"marketCap": None},
    ],
)
def test_yahoo_altman_z_needs_market_cap_in_the_reporting_currency(monkeypatch, info_update):
    _stored_fx(monkeypatch, {})
    _yahoo_with_statements(monkeypatch, {**_BME_INFO, **info_update})

    f = screener_module._fetch_fundamentals_from_yahoo("BME.L")

    assert f.altman_z is None
    assert f.interest_coverage == pytest.approx(2.5033, abs=1e-4)


def test_yahoo_altman_z_converts_a_pence_quote_to_a_usd_reporting_currency(monkeypatch):
    # BP.L-style: quoted in GBp, reports in USD. Market cap is in GBP (3bn);
    # 1 USD = 0.75 GBP, so the market cap is 4bn USD.
    _stored_fx(monkeypatch, {"USD": 0.75})
    _yahoo_with_statements(monkeypatch, {**_BME_INFO, "financialCurrency": "USD"})

    f = screener_module._fetch_fundamentals_from_yahoo("BP.L")

    assert f.altman_z == pytest.approx(_expected_bme_z(market_cap=4e9), abs=1e-4)
    assert f.market_cap_fx_rate == pytest.approx(1 / 0.75, abs=1e-6)
    assert f.market_cap == 3_000_000_000  # the reported field itself is unchanged


def test_yahoo_altman_z_converts_between_two_non_gbp_currencies(monkeypatch):
    # PBR-A.N-style: quoted in USD, reports in BRL; cross rate through GBP.
    _stored_fx(monkeypatch, {"USD": 0.75, "BRL": 0.15})
    _yahoo_with_statements(monkeypatch, {**_BME_INFO, "currency": "USD", "financialCurrency": "BRL"})

    f = screener_module._fetch_fundamentals_from_yahoo("PBR-A.N")

    assert f.market_cap_fx_rate == pytest.approx(5.0, abs=1e-6)
    assert f.altman_z == pytest.approx(_expected_bme_z(market_cap=15e9), abs=1e-4)


def test_yahoo_altman_z_stays_null_when_one_side_of_the_cross_rate_is_missing(monkeypatch):
    _stored_fx(monkeypatch, {"USD": 0.75})
    _yahoo_with_statements(monkeypatch, {**_BME_INFO, "currency": "USD", "financialCurrency": "BRL"})

    f = screener_module._fetch_fundamentals_from_yahoo("PBR-A.N")

    assert f.altman_z is None and f.market_cap_fx_rate is None


def test_yahoo_same_currency_altman_z_reports_no_fx_rate(monkeypatch):
    _yahoo_with_statements(monkeypatch, _BME_INFO)

    assert screener_module._fetch_fundamentals_from_yahoo("BME.L").market_cap_fx_rate is None


@pytest.mark.parametrize(
    ("ebitda", "net_debt_to_ebitda"),
    [(500_000_000, 4.2), (0, None), (-50_000_000, None), (None, None)],
)
def test_yahoo_ebitda_and_net_debt_to_ebitda(monkeypatch, ebitda, net_debt_to_ebitda):
    info = {**_BME_INFO, "totalDebt": 2_200_000_000, "totalCash": 100_000_000, "ebitda": ebitda}
    _yahoo_with_statements(monkeypatch, info)

    f = screener_module._fetch_fundamentals_from_yahoo("BME.L")

    assert f.ebitda == ebitda
    assert f.net_debt_to_ebitda == net_debt_to_ebitda


def test_alpha_vantage_ebitda(monkeypatch):
    class _Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"Name": "IBM", "PERatio": "20", "EBITDA": "14000000000"}

    monkeypatch.setattr("nestfeather_advanced.screener.requests.get", lambda *a, **k: _Resp())

    assert screener_module._fetch_fundamentals_from_alpha_vantage("IBM", "key").ebitda == 14_000_000_000


def test_yahoo_altman_z_for_a_major_currency_quote(monkeypatch):
    _yahoo_with_statements(monkeypatch, {**_BME_INFO, "currency": "USD", "financialCurrency": "USD"})

    assert screener_module._fetch_fundamentals_from_yahoo("X.N").altman_z == pytest.approx(_expected_bme_z(), abs=1e-4)


def test_yahoo_statements_failure_keeps_info_fields(monkeypatch, caplog):
    _yahoo_with_statements(monkeypatch, _BME_INFO, fail=True)

    with caplog.at_level("WARNING", logger="nestfeather_advanced.screener"):
        f = screener_module._fetch_fundamentals_from_yahoo("BME.L")

    assert (f.pe_ratio, f.market_cap, f.source) == (12.0, 3_000_000_000, "yahoo")
    assert f.interest_coverage is None and f.altman_z is None and f.statements_as_of is None
    assert "statements unavailable for BME.L" in caplog.text


def test_yahoo_statements_with_no_common_period_are_not_mixed(monkeypatch):
    class _Ticker:
        info = _BME_INFO
        income_stmt = pd.DataFrame({_FY26: _BME_INCOME})
        balance_sheet = pd.DataFrame({_FY25: _BME_BALANCE})

        def __init__(self, symbol):
            pass

    monkeypatch.setattr("nestfeather_advanced.screener.yf.Ticker", _Ticker)

    f = screener_module._fetch_fundamentals_from_yahoo("BME.L")

    assert f.statements_as_of is None and f.ebit is None and f.total_assets is None


def test_yahoo_income_statement_alone_still_gives_interest_cover(monkeypatch):
    _yahoo_with_statements(monkeypatch, _BME_INFO, balance={})

    f = screener_module._fetch_fundamentals_from_yahoo("BME.L")

    assert f.interest_coverage == pytest.approx(2.5033, abs=1e-4)
    assert f.total_assets is None and f.altman_z is None


def test_yahoo_skips_statements_when_info_has_no_fundamentals(monkeypatch):
    fetched = []

    class _Fund:
        info = {"regularMarketPrice": 140.7, "currency": "GBP"}

        def __init__(self, symbol):
            pass

        @property
        def income_stmt(self):
            fetched.append("income_stmt")
            return pd.DataFrame()

    monkeypatch.setattr("nestfeather_advanced.screener.yf.Ticker", _Fund)

    assert screener_module._fetch_fundamentals_from_yahoo("VWRL.L") is None
    assert fetched == []


def test_statements_are_fetched_once_per_day_through_the_cache(monkeypatch):
    calls = {"income_stmt": 0}

    class _Ticker:
        def __init__(self, symbol):
            self.info = _BME_INFO

        @property
        def income_stmt(self):
            calls["income_stmt"] += 1
            return _statement(_BME_INCOME)

        balance_sheet = _statement(_BME_BALANCE)

    monkeypatch.setattr("nestfeather_advanced.screener.yf.Ticker", _Ticker)
    monkeypatch.setattr("nestfeather_advanced.screener._CACHE", {})
    monkeypatch.setattr(screener_module._current_config(), "offline_mode", False)
    monkeypatch.setattr("backend.common.ticker_utils._FORCE_DEMO", False)
    monkeypatch.setattr("nestfeather_advanced.screener._checked_range_52w", lambda result: result)

    first = fetch_fundamentals("BME.L")
    second = fetch_fundamentals("BME.L")

    assert calls["income_stmt"] == 1
    assert first is second and first.ticker == "BME.L" and first.altman_z is not None


def test_screen_interest_coverage_min_passes_statement_derived_cover(monkeypatch):
    _yahoo_with_statements(monkeypatch, _BME_INFO)
    monkeypatch.setattr("nestfeather_advanced.screener._CACHE", {})
    monkeypatch.setattr(screener_module._current_config(), "offline_mode", False)
    monkeypatch.setattr("backend.common.ticker_utils._FORCE_DEMO", False)
    monkeypatch.setattr("nestfeather_advanced.screener._checked_range_52w", lambda result: result)

    assert [f.ticker for f in screen(["BME.L"], interest_coverage_min=2.5)] == ["BME.L"]
    assert screen(["BME.L"], interest_coverage_min=3) == []
