from datetime import UTC, date, datetime, timedelta

import pytest

import nestfeather_advanced.screener as screener_module
from nestfeather_advanced.screener import Fundamentals, fetch_fundamentals, screen


@pytest.fixture(autouse=True)
def reset_screener_cache():
    """Ensure screener cache state is clean between tests."""

    original_ttl = screener_module._CACHE_TTL_SECONDS
    screener_module._CACHE.clear()
    yield
    screener_module._CACHE.clear()
    screener_module._CACHE_TTL_SECONDS = original_ttl


@pytest.fixture(autouse=True)
def alpha_vantage_key(monkeypatch):
    """A real (non-demo) Alpha Vantage key, so the fallback is attempted; tests mock the request."""

    monkeypatch.setattr(screener_module._current_config(), "alpha_vantage_key", "test-key")


@pytest.fixture
def empty_yahoo_ticker(monkeypatch):
    class _EmptyTicker:
        info = {}

    monkeypatch.setattr("nestfeather_advanced.screener.yf.Ticker", lambda *_args, **_kwargs: _EmptyTicker())


def _make_base_fundamentals(ticker: str = "AAA") -> Fundamentals:
    return Fundamentals(
        ticker=ticker,
        name="Base Corp",
        peg_ratio=0.5,
        pe_ratio=10.0,
        de_ratio=0.5,
        lt_de_ratio=0.4,
        interest_coverage=12.0,
        current_ratio=2.0,
        quick_ratio=1.8,
        fcf=2000.0,
        eps=6.0,
        gross_margin=0.5,
        operating_margin=0.3,
        net_margin=0.2,
        ebitda_margin=0.35,
        roa=0.18,
        roe=0.25,
        roi=0.22,
        dividend_yield=0.04,
        dividend_payout_ratio=0.4,
        beta=1.1,
        shares_outstanding=1500,
        float_shares=1300,
        market_cap=8000,
        high_52w=120.0,
        low_52w=70.0,
        avg_volume=20000,
        pb_ratio=1.5,
        ps_ratio=2.0,
        ev_ebitda=8.0,
        book_value=40.0,
        revenue=50000,
        revenue_growth=0.08,
        earnings_growth=0.1,
    )


def test_fetch_fundamentals_uses_cache(monkeypatch, empty_yahoo_ticker):
    sample = {
        "Name": "Cached Corp",
        "PEG": "0.5",
    }

    calls = {"count": 0}

    class MockResp:
        def raise_for_status(self):
            pass

        def json(self):
            return sample

    def mock_get(url, params, timeout):
        calls["count"] += 1
        return MockResp()

    monkeypatch.setattr("nestfeather_advanced.screener.requests.get", mock_get)

    first = fetch_fundamentals("aapl")
    second = fetch_fundamentals("aapl")

    assert calls["count"] == 1
    assert first is second


def test_fetch_fundamentals_treats_padded_epic_as_lse_listing(monkeypatch):
    requested = []

    class _Ticker:
        def __init__(self, symbol):
            requested.append(symbol)

        info = {"shortName": "Aviva plc", "trailingPE": 39.9}

    monkeypatch.setattr("nestfeather_advanced.screener.yf.Ticker", _Ticker)
    monkeypatch.setattr(screener_module._current_config(), "offline_mode", False)
    monkeypatch.setattr("backend.common.ticker_utils._FORCE_DEMO", False)

    padded = fetch_fundamentals("AV.")
    listed = fetch_fundamentals("AV.L")

    assert requested == ["AV.L"]
    assert padded is listed
    assert (padded.ticker, padded.name, padded.pe_ratio, padded.source) == ("AV.L", "Aviva plc", 39.9, "yahoo")


def test_fetch_fundamentals_refreshes_expired_cache(monkeypatch, empty_yahoo_ticker):
    sample = {
        "Name": "Expired Corp",
        "PEG": "0.7",
    }

    calls = {"count": 0}

    class MockResp:
        def raise_for_status(self):
            pass

        def json(self):
            return sample

    def mock_get(url, params, timeout):
        calls["count"] += 1
        return MockResp()

    monkeypatch.setattr("nestfeather_advanced.screener.requests.get", mock_get)

    first = fetch_fundamentals("aapl")
    cache_key = ("PFE", date.today().isoformat())
    _, cached_value = screener_module._CACHE[cache_key]
    screener_module._CACHE[cache_key] = (
        datetime.now(UTC) - timedelta(seconds=screener_module._CACHE_TTL_SECONDS + 1),
        cached_value,
    )

    second = fetch_fundamentals("aapl")

    assert calls["count"] == 2
    assert second is not first


@pytest.mark.parametrize(
    "threshold_kwargs, failing_updates",
    [
        ({"peg_max": 1.0}, {"peg_ratio": 2.0}),
        ({"pe_max": 12.0}, {"pe_ratio": None}),
        ({"de_max": 0.6}, {"de_ratio": 0.8}),
        ({"lt_de_max": 0.5}, {"lt_de_ratio": 0.8}),
        ({"interest_coverage_min": 15.0}, {"interest_coverage": None}),
        ({"current_ratio_min": 2.5}, {"current_ratio": 2.0}),
        ({"quick_ratio_min": 2.0}, {"quick_ratio": None}),
        ({"fcf_min": 2500.0}, {"fcf": 2000.0}),
        ({"eps_min": 7.0}, {"eps": 6.0}),
        ({"gross_margin_min": 0.55}, {"gross_margin": None}),
        ({"operating_margin_min": 0.35}, {"operating_margin": 0.3}),
        ({"net_margin_min": 0.25}, {"net_margin": 0.2}),
        ({"ebitda_margin_min": 0.4}, {"ebitda_margin": 0.35}),
        ({"roa_min": 0.2}, {"roa": 0.18}),
        ({"roe_min": 0.3}, {"roe": None}),
        ({"roi_min": 0.24}, {"roi": 0.22}),
        ({"dividend_yield_min": 0.05}, {"dividend_yield": 0.04}),
        ({"dividend_payout_ratio_max": 0.35}, {"dividend_payout_ratio": None}),
        ({"beta_max": 1.0}, {"beta": 1.1}),
        ({"shares_outstanding_min": 1600}, {"shares_outstanding": 1500}),
        ({"float_shares_min": 1350}, {"float_shares": None}),
        ({"market_cap_min": 9000}, {"market_cap": 8000}),
        ({"high_52w_max": 110.0}, {"high_52w": 120.0}),
        ({"low_52w_min": 80.0}, {"low_52w": 70.0}),
        ({"avg_volume_min": 25000}, {"avg_volume": 20000}),
        ({"pb_max": 1.0}, {"pb_ratio": 1.5}),
        ({"ps_max": 3.0}, {"ps_ratio": None}),
        ({"ev_ebitda_max": 6.0}, {"ev_ebitda": 8.0}),
        ({"revenue_growth_min": 0.1}, {"revenue_growth": 0.08}),
        ({"earnings_growth_min": 0.05}, {"earnings_growth": None}),
    ],
)
def test_screen_filters_each_threshold(monkeypatch, threshold_kwargs, failing_updates):
    base = _make_base_fundamentals()
    failing = base.model_copy(update=failing_updates)

    def mock_fetch(_):
        return failing

    monkeypatch.setattr("nestfeather_advanced.screener.fetch_fundamentals", mock_fetch)

    assert screen(["AAA"], **threshold_kwargs) == []


def test_screen_skips_tickers_with_fetch_errors(monkeypatch):
    good = _make_base_fundamentals("BBB")

    def mock_fetch(ticker):
        if ticker == "AAA":
            raise RuntimeError("boom")
        return good.model_copy(update={"ticker": ticker})

    monkeypatch.setattr("nestfeather_advanced.screener.fetch_fundamentals", mock_fetch)

    results = screen(["AAA", "BBB"])

    assert [r.ticker for r in results] == ["BBB"]


def test_fetch_fundamentals_parses_values(monkeypatch, empty_yahoo_ticker):
    sample = {
        "Name": "Foo Corp",
        "PEG": "1.5",
        "PERatio": "10.2",
        "DebtToEquityTTM": "0.5",
        "LongTermDebtToEquity": "0.3",
        "InterestCoverage": "8.5",
        "CurrentRatio": "2.1",
        "QuickRatio": "1.8",
        "FreeCashFlowTTM": "1234",
        "EPS": "5.0",
        "GrossProfitTTM": "300000",
        "OperatingMarginTTM": "0.2",
        "NetProfitMarginTTM": "0.1",
        "EbitdaMarginTTM": "0.3",
        "ReturnOnAssetsTTM": "0.15",
        "ReturnOnEquityTTM": "0.25",
        "ReturnOnInvestmentTTM": "0.2",
        "DividendYield": "0.02",
        "PayoutRatio": "0.4",
        "Beta": "1.1",
        "SharesOutstanding": "1000",
        "SharesFloat": "800",
        "MarketCapitalization": "5000000",
        "52WeekHigh": "150",
        "52WeekLow": "100",
        "AverageDailyVolume10Day": "9000",
        "PriceToBookRatio": "3.2",
        "PriceToSalesRatioTTM": "4.5",
        "EVToEBITDA": "12.5",
        "BookValue": "22.1",
        "RevenueTTM": "750000",
        "QuarterlyRevenueGrowthYOY": "0.07",
        "QuarterlyEarningsGrowthYOY": "-0.03",
    }

    class MockResp:
        def raise_for_status(self):
            pass

        def json(self):
            return sample

    def mock_get(url, params, timeout):
        assert params["function"] == "OVERVIEW"
        assert params["symbol"] == "AAPL"
        return MockResp()

    monkeypatch.setattr("nestfeather_advanced.screener.requests.get", mock_get)

    f = fetch_fundamentals("aapl")
    assert f.ticker == "PFE"
    assert f.name == "Foo Corp"
    assert f.source == "alpha_vantage"
    assert f.as_of == date.today().isoformat()
    assert f.peg_ratio == 1.5
    assert f.pe_ratio == 10.2
    assert f.de_ratio == 0.5
    assert f.lt_de_ratio == 0.3
    assert f.interest_coverage == 8.5
    assert f.current_ratio == 2.1
    assert f.quick_ratio == 1.8
    assert f.fcf == 1234.0
    assert f.eps == 5.0
    assert f.gross_margin == 0.4  # GrossProfitTTM 300000 / RevenueTTM 750000
    assert f.operating_margin == 0.2
    assert f.net_margin == 0.1
    assert f.ebitda_margin == 0.3
    assert f.roa == 0.15
    assert f.roe == 0.25
    assert f.roi == 0.2
    assert f.dividend_yield == 0.02
    assert f.dividend_payout_ratio == 0.4
    assert f.beta == 1.1
    assert f.shares_outstanding == 1000
    assert f.float_shares == 800
    assert f.market_cap == 5000000
    assert f.high_52w == 150.0
    assert f.low_52w == 100.0
    assert f.avg_volume == 9000
    assert f.pb_ratio == 3.2
    assert f.ps_ratio == 4.5
    assert f.ev_ebitda == 12.5
    assert f.book_value == 22.1
    assert f.revenue == 750000
    assert f.revenue_growth == 0.07
    assert f.earnings_growth == -0.03


def test_screen_passes_tickers_meeting_valuation_thresholds(monkeypatch):
    base = _make_base_fundamentals()
    monkeypatch.setattr("nestfeather_advanced.screener.fetch_fundamentals", lambda _t: base)

    results = screen(
        ["AAA"],
        pb_max=1.5,
        ps_max=2.0,
        ev_ebitda_max=8.0,
        revenue_growth_min=0.08,
        earnings_growth_min=0.1,
    )

    assert [r.ticker for r in results] == ["AAA"]


@pytest.mark.parametrize(
    "ticker, expected",
    [
        ("AAPL.N", "AAPL"),
        ("msft.nasdaq", "MSFT"),
        ("VOD.L", "VOD.L"),
        ("SAP.DE", "SAP.DE"),
        ("BRK.B", "BRK.B"),
        ("AAPL", "AAPL"),
        # Padded LSE EPICs (#275): Yahoo only knows the ".L" form.
        ("AV.", "AV.L"),
        ("bp.", "BP.L"),
        ("SN.", "SN.L"),
    ],
)
def test_yahoo_symbol_drops_only_us_exchange_suffixes(ticker, expected):
    assert screener_module._yahoo_symbol(ticker) == expected


def test_fetch_fundamentals_from_yahoo_reads_valuation_fields(monkeypatch):
    requested = []

    class _Ticker:
        def __init__(self, symbol):
            requested.append(symbol)

        info = {
            "shortName": "Apple Inc.",
            "trailingPE": 30.5,
            "priceToBook": 45.3,
            "priceToSalesTrailing12Months": 10.4,
            "enterpriseToEbitda": 29.1,
            "bookValue": 7.36,
            "totalRevenue": 466822987776,
            "revenueGrowth": 0.164,
            "earningsGrowth": None,
        }

    monkeypatch.setattr("nestfeather_advanced.screener.yf.Ticker", _Ticker)

    f = screener_module._fetch_fundamentals_from_yahoo("AAPL.N")

    assert requested == ["AAPL"]
    assert f.ticker == "AAPL.N"
    assert (f.pe_ratio, f.pb_ratio, f.ps_ratio, f.ev_ebitda) == (30.5, 45.3, 10.4, 29.1)
    assert (f.book_value, f.revenue, f.revenue_growth) == (7.36, 466822987776, 0.164)
    assert f.earnings_growth is None


def _yahoo_info(monkeypatch, info):
    class _Ticker:
        def __init__(self, symbol):
            self.info = info

    monkeypatch.setattr("nestfeather_advanced.screener.yf.Ticker", _Ticker)


def test_yahoo_keeps_trailing_and_forward_pe_apart(monkeypatch):
    _yahoo_info(monkeypatch, {"trailingPE": "Infinity", "forwardPE": 9.7, "priceToBook": 0.84})

    f = screener_module._fetch_fundamentals_from_yahoo("UKW.L")

    # A loss-maker's "Infinity" P/E is no value, and forward P/E never stands in for it.
    assert f.pe_ratio is None
    assert f.forward_pe == 9.7


def test_yahoo_dividend_yield_percentage_becomes_fraction(monkeypatch):
    _yahoo_info(monkeypatch, {"dividendYield": 9.75, "payoutRatio": 0.5})

    f = screener_module._fetch_fundamentals_from_yahoo("TRIG.L")

    assert f.dividend_yield == pytest.approx(0.0975)
    assert f.dividend_payout_ratio == 0.5
    assert f.source == "yahoo"


@pytest.mark.parametrize(
    "info, expected",
    [
        # Current Yahoo: dividendYield is a percentage; the trailing yield (a fraction) confirms it.
        ({"dividendYield": 9.75, "trailingAnnualDividendYield": 0.095}, 0.0975),
        # Older Yahoo: dividendYield was already a fraction; dividing by 100 would be 100x too small.
        ({"dividendYield": 0.0975, "trailingAnnualDividendYield": 0.095}, 0.0975),
        # Low yields, where the percentage and fraction readings are both plausible on their own.
        ({"dividendYield": 0.41, "trailingAnnualDividendYield": 0.0042}, 0.0041),
        ({"dividendYield": 0.0041, "trailingAnnualDividendYield": 0.0042}, 0.0041),
        # Only the trailing yield: used as it is.
        ({"trailingAnnualDividendYield": 0.031}, 0.031),
        # No trailing dividends to compare with: current percentage form assumed.
        ({"dividendYield": 2.5, "trailingAnnualDividendYield": 0}, 0.025),
        ({"trailingPE": 12.0}, None),
    ],
)
def test_yahoo_dividend_yield_unit_is_checked_against_trailing_yield(monkeypatch, info, expected):
    _yahoo_info(monkeypatch, {"trailingPE": 12.0, **info})

    f = screener_module._fetch_fundamentals_from_yahoo("X.L")

    assert f.dividend_yield == (pytest.approx(expected) if expected is not None else None)


# Yahoo .info fields as returned on 2026-10-04 (#285). For a pence quote
# trailingAnnualDividendYield is the rate in pounds over the price in pence.
_HICL = {
    "currency": "GBp",
    "financialCurrency": "GBP",
    "regularMarketPrice": 131.2,
    "trailingAnnualDividendRate": 0.084,
    "trailingAnnualDividendYield": 0.00063540094,
}
_GSK = {
    "currency": "GBp",
    "financialCurrency": "GBP",
    "regularMarketPrice": 1779.5,
    "dividendYield": 3.82,
    "trailingAnnualDividendRate": 0.68,
    "trailingAnnualDividendYield": 0.0003788301,
}
_SERE = {
    "currency": "GBp",
    "financialCurrency": "EUR",
    "regularMarketPrice": 60.4,
    "trailingAnnualDividendRate": 0.059,
    "trailingAnnualDividendYield": 0.0009735974,
}
_BPCR = {
    "currency": "USD",
    "financialCurrency": "USD",
    "regularMarketPrice": 0.98,
    "trailingAnnualDividendRate": 0.07,
    "trailingAnnualDividendYield": 0.07157464,
}


@pytest.mark.parametrize(
    "info, expected",
    [
        # Pence trust with no dividendYield: recomputed from rate / price in pounds.
        (_HICL, 0.084 / 1.312),
        # Pence stock: dividendYield's percentage form, checked against the corrected trailing yield.
        (_GSK, 0.0382),
        # Old fraction-form dividendYield is now read as a fraction, not 100x too small.
        (dict(_GSK, dividendYield=0.0382), 0.0382),
        # Rate in EUR against a pence price would need FX: no yield rather than an estimate.
        (_SERE, None),
        # Pence quote without a rate: Yahoo's trailing yield is not trusted.
        ({k: v for k, v in _HICL.items() if k != "trailingAnnualDividendRate"}, None),
        # A USD line's trailing yield is already right.
        (_BPCR, 0.07157464),
    ],
)
def test_yahoo_dividend_yield_corrects_pence_quotes(monkeypatch, info, expected):
    _yahoo_info(monkeypatch, {"trailingPE": 12.0, **info})

    f = screener_module._fetch_fundamentals_from_yahoo("X.L")

    assert f.dividend_yield == (pytest.approx(expected) if expected is not None else None)


def test_yahoo_reads_balance_sheet_price_and_currencies(monkeypatch):
    _yahoo_info(
        monkeypatch,
        {
            "totalDebt": 469200000,
            "totalCash": 30900000,
            "bookValue": 6.204,
            "mostRecentQuarter": 1782518400,
            "regularMarketPrice": 2026.0,
            "currency": "GBp",
            "financialCurrency": "GBP",
        },
    )

    f = screener_module._fetch_fundamentals_from_yahoo("GRG.L")

    assert (f.total_debt, f.total_cash, f.net_debt) == (469200000, 30900000, 438300000)
    assert f.book_value_as_of == "2026-06-27"
    assert (f.price, f.currency, f.financial_currency) == (2026.0, "GBp", "GBP")


def test_yahoo_net_debt_needs_both_debt_and_cash(monkeypatch):
    _yahoo_info(monkeypatch, {"totalDebt": 100, "trailingPE": 12.0})

    assert screener_module._fetch_fundamentals_from_yahoo("X.L").net_debt is None


def test_yahoo_price_alone_is_not_fundamentals(monkeypatch):
    _yahoo_info(monkeypatch, {"regularMarketPrice": 140.7, "currency": "GBP"})

    assert screener_module._fetch_fundamentals_from_yahoo("VWRL.L") is None


def test_alpha_vantage_reads_forward_pe_and_reporting_currency(monkeypatch):
    class _Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"TrailingPE": "21.5", "PERatio": "22", "ForwardPE": "18.2", "Currency": "USD"}

    monkeypatch.setattr("nestfeather_advanced.screener.requests.get", lambda *a, **k: _Resp())

    f = screener_module._fetch_fundamentals_from_alpha_vantage("IBM", "demo")

    assert (f.pe_ratio, f.forward_pe, f.financial_currency) == (21.5, 18.2, "USD")


@pytest.mark.parametrize(
    "payload",
    [{"GrossProfitTTM": "1.2e10"}, {"GrossProfitTTM": "1.2e10", "RevenueTTM": "0"}, {"RevenueTTM": "3e10"}],
)
def test_alpha_vantage_gross_margin_is_null_without_both_amounts(monkeypatch, payload):
    class _Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"Name": "Foo", "PERatio": "10", **payload}

    monkeypatch.setattr("nestfeather_advanced.screener.requests.get", lambda *a, **k: _Resp())

    assert screener_module._fetch_fundamentals_from_alpha_vantage("IBM", "demo").gross_margin is None


@pytest.mark.parametrize("payload", [{"Information": "demo key"}, {"Note": "rate limit"}, {"Error Message": "bad"}, {}])
def test_alpha_vantage_notice_or_empty_payload_is_no_data(monkeypatch, payload):
    class _Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return payload

    monkeypatch.setattr("nestfeather_advanced.screener.requests.get", lambda *a, **k: _Resp())

    assert screener_module._fetch_fundamentals_from_alpha_vantage("VOD.L", "test-key") is None


@pytest.mark.parametrize("key", [None, "", "demo", " DEMO "])
def test_fetch_fundamentals_never_calls_alpha_vantage_without_a_real_key(monkeypatch, empty_yahoo_ticker, key):
    monkeypatch.setattr(screener_module._current_config(), "alpha_vantage_key", key)

    def fail_get(*_args, **_kwargs):
        pytest.fail("Alpha Vantage must not be called with the demo key")

    monkeypatch.setattr("nestfeather_advanced.screener.requests.get", fail_get)

    f = fetch_fundamentals("VOD.L")

    assert f.source is None and f.as_of is None
    assert f.pe_ratio is None and f.dividend_yield is None
    # No data is not cached, so a later call can still succeed.
    assert screener_module._CACHE == {}


def test_fetch_fundamentals_without_any_provider_data_returns_nulls(monkeypatch, empty_yahoo_ticker):
    class _Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"Information": "Thank you for using Alpha Vantage!"}

    monkeypatch.setattr("nestfeather_advanced.screener.requests.get", lambda *a, **k: _Resp())

    f = fetch_fundamentals("VOD.L")

    assert f.source is None
    assert all(value is None for name, value in f.model_dump().items() if name != "ticker")


def test_fetch_fundamentals_marks_yahoo_source_and_fetch_date(monkeypatch):
    monkeypatch.setattr(screener_module._current_config(), "offline_mode", False)
    monkeypatch.setattr("backend.common.ticker_utils._FORCE_DEMO", False)
    _yahoo_info(monkeypatch, {"trailingPE": 14.2, "priceToBook": 1.1})

    def fail_get(*_args, **_kwargs):
        pytest.fail("Alpha Vantage is only a fallback")

    monkeypatch.setattr("nestfeather_advanced.screener.requests.get", fail_get)

    f = fetch_fundamentals("VOD.L")

    assert (f.source, f.as_of, f.pe_ratio) == ("yahoo", date.today().isoformat(), 14.2)


@pytest.mark.parametrize("value", ["Infinity", "-Infinity", "NaN", float("inf"), float("nan")])
def test_parse_float_rejects_non_finite(value):
    assert screener_module._parse_float(value) is None


def test_screen_filters_based_on_thresholds(monkeypatch):
    def mock_fetch(ticker):
        if ticker == "AAA":
            return Fundamentals(
                ticker="AAA",
                peg_ratio=0.5,
                pe_ratio=10,
                de_ratio=0.5,
                fcf=1000,
                eps=5,
                gross_margin=0.4,
                operating_margin=0.2,
                net_margin=0.1,
                ebitda_margin=0.3,
                roa=0.15,
                roe=0.2,
                roi=0.18,
                lt_de_ratio=0.3,
                interest_coverage=10,
                current_ratio=2.0,
                quick_ratio=1.5,
                dividend_yield=0.03,
                dividend_payout_ratio=0.4,
                beta=1.0,
                shares_outstanding=1000,
                float_shares=800,
                market_cap=5000,
                high_52w=200,
                low_52w=100,
                avg_volume=10000,
            )
        return Fundamentals(
            ticker="BBB",
            peg_ratio=2.0,
            pe_ratio=15,
            de_ratio=1.5,
            fcf=500,
            eps=1,
            gross_margin=0.2,
            operating_margin=0.05,
            net_margin=0.02,
            ebitda_margin=0.1,
            roa=0.05,
            roe=0.04,
            roi=0.03,
            lt_de_ratio=2.0,
            interest_coverage=1.0,
            current_ratio=0.5,
            quick_ratio=0.4,
            dividend_yield=0.01,
            dividend_payout_ratio=0.8,
            beta=2.0,
            shares_outstanding=500,
            float_shares=300,
            market_cap=1000,
            high_52w=300,
            low_52w=50,
            avg_volume=5000,
        )

    monkeypatch.setattr("nestfeather_advanced.screener.fetch_fundamentals", mock_fetch)

    results = screen(
        ["AAA", "BBB"],
        peg_max=1.0,
        pe_max=20,
        de_max=1.0,
        fcf_min=800,
        eps_min=3,
        gross_margin_min=0.3,
        operating_margin_min=0.1,
        net_margin_min=0.05,
        ebitda_margin_min=0.2,
        roa_min=0.1,
        roe_min=0.15,
        roi_min=0.1,
        lt_de_max=1.0,
        interest_coverage_min=5.0,
        current_ratio_min=1.0,
        quick_ratio_min=1.0,
        dividend_yield_min=0.02,
        dividend_payout_ratio_max=0.5,
        beta_max=1.5,
        shares_outstanding_min=800,
        float_shares_min=700,
        market_cap_min=2000,
        high_52w_max=250,
        low_52w_min=80,
        avg_volume_min=8000,
    )
    assert [r.ticker for r in results] == ["AAA"]


def _year_of_closes(low: float, high: float, *, last: float | None = None, start_days_ago: int = 370):
    """Weekday closes from ``start_days_ago`` to today running ``low`` -> ``high`` -> ``last``."""

    import pandas as pd

    index = pd.bdate_range(end=pd.Timestamp(date.today()), periods=start_days_ago * 5 // 7)
    values = [low + (high - low) * i / (len(index) - 2) for i in range(len(index) - 1)]
    values.append(high if last is None else last)
    return pd.Series(values, index=index)


def _mid_year_gap():
    import pandas as pd

    middle = pd.Timestamp(date.today()) - pd.Timedelta(days=180)
    return pd.bdate_range(middle, middle + pd.Timedelta(days=30))


def _fetch_with_stored_closes(monkeypatch, info, closes, ticker="ERNS.L"):
    monkeypatch.setattr(screener_module._current_config(), "offline_mode", False)
    monkeypatch.setattr("backend.common.ticker_utils._FORCE_DEMO", False)
    monkeypatch.setattr(screener_module, "_stored_closes", lambda _t: closes)
    _yahoo_info(monkeypatch, info)
    return fetch_fundamentals(ticker)


def test_provider_52w_range_contradicted_by_stored_closes_is_replaced(monkeypatch):
    # ERNS.L on 2026-10-05: Yahoo's high 122.84 against stored closes of 98.21-102.50.
    info = {"fiftyTwoWeekHigh": 122.84, "fiftyTwoWeekLow": 100.01, "regularMarketPrice": 102.4, "currency": "GBP"}

    f = _fetch_with_stored_closes(monkeypatch, info, _year_of_closes(98.21, 102.5, last=102.4))

    assert f.high_52w == pytest.approx(102.5)
    # Within tolerance of the stored low (98.21), so the provider value stands.
    assert f.low_52w == 100.01


def test_provider_52w_range_checked_against_stored_closes_in_other_units(monkeypatch):
    # Stored closes in pounds, Yahoo quoting pence: compared like with like.
    info = {"fiftyTwoWeekHigh": 5399.0, "fiftyTwoWeekLow": 4159.13, "regularMarketPrice": 4360.0, "currency": "GBp"}

    f = _fetch_with_stored_closes(monkeypatch, info, _year_of_closes(41.63, 43.69, last=43.6), ticker="GBPG.L")

    assert (f.high_52w, f.low_52w) == (pytest.approx(4369.0), 4159.13)


def test_provider_52w_range_uses_a_mid_year_stored_high(monkeypatch):
    closes = _year_of_closes(98.21, 101.0, last=100.5)
    closes.iloc[len(closes) // 2] = 102.5
    info = {"fiftyTwoWeekHigh": 122.84, "fiftyTwoWeekLow": 100.01, "regularMarketPrice": 100.5}

    f = _fetch_with_stored_closes(monkeypatch, info, closes)

    assert f.high_52w == pytest.approx(102.5)


def test_provider_52w_range_agreeing_with_stored_closes_is_kept(monkeypatch):
    info = {"fiftyTwoWeekHigh": 103.1, "fiftyTwoWeekLow": 97.9, "regularMarketPrice": 102.4}

    f = _fetch_with_stored_closes(monkeypatch, info, _year_of_closes(98.21, 102.5, last=102.4))

    assert (f.high_52w, f.low_52w) == (103.1, 97.9)


@pytest.mark.parametrize(
    "closes",
    [
        pytest.param(None, id="no-history"),
        pytest.param(_year_of_closes(98.21, 102.5, last=102.4, start_days_ago=120), id="short-history"),
        pytest.param(_year_of_closes(98.21, 102.5, last=60.0), id="last-close-disagrees-with-price"),
        # e.g. stored in another currency: no x1/x100 rescale brings it near the price.
        pytest.param(_year_of_closes(98.21, 102.5, last=102.4) * 1.6, id="other-currency"),
        pytest.param(_year_of_closes(98.21, 102.5, last=102.4).drop(_mid_year_gap()), id="gap-in-history"),
    ],
)
def test_provider_52w_range_passes_through_without_usable_stored_closes(monkeypatch, closes):
    import pandas as pd

    closes = pd.Series(dtype=float) if closes is None else closes
    info = {"fiftyTwoWeekHigh": 122.84, "fiftyTwoWeekLow": 100.01, "regularMarketPrice": 102.4}

    f = _fetch_with_stored_closes(monkeypatch, info, closes)

    assert (f.high_52w, f.low_52w) == (122.84, 100.01)


def test_missing_provider_52w_range_stays_null(monkeypatch):
    info = {"trailingPE": 12.0, "regularMarketPrice": 102.4}

    f = _fetch_with_stored_closes(monkeypatch, info, _year_of_closes(98.21, 102.5, last=102.4))

    assert (f.high_52w, f.low_52w) == (None, None)


def test_alpha_vantage_52w_range_is_checked_without_a_price(monkeypatch, empty_yahoo_ticker):
    class _Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"PERatio": "20", "52WeekHigh": "260.0", "52WeekLow": "150.0"}

    monkeypatch.setattr("nestfeather_advanced.screener.requests.get", lambda *a, **k: _Resp())
    monkeypatch.setattr(screener_module, "_stored_closes", lambda _t: _year_of_closes(150.0, 200.0, last=195.0))

    f = fetch_fundamentals("IBM.N")

    assert (f.source, f.high_52w, f.low_52w) == ("alpha_vantage", pytest.approx(200.0), 150.0)


def test_stored_closes_reads_the_cache_without_fetching(monkeypatch):
    import pandas as pd

    frame = pd.DataFrame(
        {
            "Date": pd.to_datetime(["2026-01-02", "2026-01-01", "2026-01-05"]),
            "Close": [101.0, 100.0, 0.0],
            "Volume": [10, 10, 10],
        }
    )
    calls = []

    def load(ticker, exchange):
        calls.append((ticker, exchange))
        return frame

    monkeypatch.setattr("backend.timeseries.cache.load_cached_meta_timeseries_full", load)

    closes = screener_module._stored_closes("erns.l")

    assert calls == [("ERNS", "L")]
    assert list(closes) == [100.0, 101.0]
    assert screener_module._stored_closes("AAPL").empty
