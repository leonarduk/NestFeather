from datetime import date

import numpy as np
import pandas as pd
import pytest
import requests

from nestfeather_advanced.screener import Fundamentals
from nestfeather_advanced.screener import valuation as val

TODAY = date(2026, 10, 2)
TRUST_META = {"ticker": "UKW.L", "exchange": "L", "currency": "GBX", "instrument_type": "Investment Trust"}
EQUITY_META = {"ticker": "GRG.L", "exchange": "L", "currency": "GBX", "instrumentType": "Equity"}


def _closes(values, end="2026-10-02"):
    index = pd.bdate_range(end=end, periods=len(values))
    return pd.Series(np.asarray(values, dtype=float), index=index)


def _random_walk(n=1300, seed=1, scale=0.01):
    rng = np.random.default_rng(seed)
    return 100 * np.exp(np.cumsum(rng.normal(0, scale, n)))


def _loader(series_by_ticker):
    def load(ticker, days):
        return series_by_ticker.get(ticker, pd.Series(dtype=float))

    return load


@pytest.fixture(autouse=True)
def _no_stored_actions(monkeypatch):
    """Keep the default corporate-actions loader off the real data root."""
    monkeypatch.setattr(val, "load_corporate_actions", lambda *_a, **_k: pd.DataFrame())


def _actions(rows):
    return pd.DataFrame(
        [
            {"Date": pd.Timestamp(day), "Action": action, "Value": value, "Currency": ccy, "Source": "Yahoo"}
            for day, action, value, ccy in rows
        ]
    )


def _profile(fundamentals=None, meta=TRUST_META, prices=None, fetch=None):
    fund = fundamentals if fundamentals is not None else Fundamentals(ticker="UKW.L")
    return val.instrument_valuation(
        meta["ticker"],
        fetch=fetch or (lambda _t: fund),
        load_prices=_loader(prices or {}),
        meta=meta,
        today=TODAY,
    )


# ─────────────────────────── metrics ───────────────────────────


def test_max_drawdown_reports_worst_fall_and_its_dates():
    closes = _closes([100, 120, 90, 110, 60, 80])

    drawdown, peak, trough = val.max_drawdown(closes)

    assert drawdown == pytest.approx(-0.5)
    assert peak == closes.index[1].date().isoformat()
    assert trough == closes.index[4].date().isoformat()


def test_max_drawdown_is_zero_for_a_rising_series():
    assert val.max_drawdown(_closes([1, 2, 3])) == (0.0, None, None)


def test_volatility_matches_daily_scale():
    closes = _closes(_random_walk(scale=0.01))

    # 1% daily log-return noise annualises to about 16%.
    assert val.annualised_volatility(closes) == pytest.approx(0.01 * np.sqrt(252), rel=0.15)


def test_volatility_needs_enough_returns():
    assert val.annualised_volatility(_closes(_random_walk(n=30))) is None


def test_weekly_beta_recovers_known_exposure():
    bench = _closes(_random_walk(seed=3))
    bench_returns = bench.pct_change().fillna(0)
    own = 50 * (1 + 0.5 * bench_returns).cumprod()

    beta, weeks = val.weekly_beta(own, bench)

    assert beta == pytest.approx(0.5, abs=0.05)
    assert weeks >= 150


def test_weekly_beta_needs_a_year_of_overlap():
    beta, weeks = val.weekly_beta(_closes(_random_walk(n=100)), _closes(_random_walk(n=100, seed=2)))

    assert beta is None
    assert weeks < val.MIN_BETA_WEEKS


def test_suspect_moves_flags_big_one_day_jumps_newest_first():
    closes = _closes([100, 101, 10, 10.2, 100, 101])

    moves = val.suspect_moves(closes)

    assert [m.change for m in moves] == [pytest.approx(8.8039, abs=1e-3), -0.901]
    assert moves[0].date > moves[1].date


@pytest.mark.parametrize(
    "price, price_ccy, nav, nav_ccy, expected",
    [
        (112.5, "GBp", 1.341, "GBP", -0.1611),  # pence vs pounds
        (112.5, "GBX", 134.1, "GBX", -0.1611),  # both in pence
        (1.5, "GBP", 1.2, "GBP", 0.25),  # premium
        (526.0, "GBp", 2.375, "USD", None),  # needs FX
        (None, "GBp", 1.0, "GBP", None),
    ],
)
def test_premium_discount(price, price_ccy, nav, nav_ccy, expected):
    assert val.premium_discount(price, price_ccy, nav, nav_ccy) == expected


# ─────────────────────────── NAV ───────────────────────────


def test_trust_uses_reported_book_value_as_nav():
    fund = Fundamentals(
        ticker="UKW.L",
        price=112.5,
        currency="GBp",
        financial_currency="GBP",
        book_value=1.341,
        book_value_as_of="2026-06-30",
        pb_ratio=0.839,
    )

    nav = _profile(fund).nav

    assert (nav.nav_per_share, nav.currency, nav.as_of, nav.source) == (
        1.341,
        "GBP",
        "2026-06-30",
        "reported_book_value",
    )
    assert nav.premium_discount == pytest.approx(-0.1611)


def test_operating_company_gets_no_nav():
    fund = Fundamentals(ticker="GRG.L", price=2026.0, currency="GBp", financial_currency="GBP", book_value=6.2)

    profile = _profile(fund, meta=EQUITY_META)

    assert profile.is_closed_end_fund is False
    assert profile.nav.model_dump() == val.NavInfo().model_dump()


def test_metadata_nav_takes_precedence_over_book_value():
    meta = dict(TRUST_META, nav_per_share=140.0, nav_currency="GBX", nav_as_of="2026-09-30")
    fund = Fundamentals(ticker="UKW.L", price=112.0, currency="GBp", financial_currency="GBP", book_value=1.341)

    nav = _profile(fund, meta=meta).nav

    assert (nav.nav_per_share, nav.source, nav.as_of) == (140.0, "metadata", "2026-09-30")
    assert nav.premium_discount == pytest.approx(-0.2)


def test_metadata_nav_applies_to_any_instrument_type():
    meta = dict(EQUITY_META, nav_per_share=25.0, nav_currency="GBP", nav_as_of="2026-09-30")
    fund = Fundamentals(ticker="GRG.L", price=2000.0, currency="GBp")

    assert _profile(fund, meta=meta).nav.premium_discount == pytest.approx(-0.2)


def test_book_value_in_another_currency_falls_back_to_provider_pb():
    fund = Fundamentals(
        ticker="UKW.L",
        price=526.0,
        currency="GBp",
        financial_currency="USD",
        book_value=2.375,
        book_value_as_of="2026-06-30",
        pb_ratio=2.2146,
    )

    nav = _profile(fund).nav

    assert nav.premium_discount == pytest.approx(1.2146)


def test_old_or_undated_nav_is_flagged():
    fund = Fundamentals(ticker="UKW.L", price=112.5, currency="GBp", financial_currency="GBP", book_value=1.3)
    undated = _profile(fund)
    old = _profile(fund.model_copy(update={"book_value_as_of": "2025-12-31"}))

    assert (undated.nav.status, undated.nav.age_days) == ("undated", None)
    assert any(
        "NAV date unknown (provider book value)" in w and "premium/discount is unreliable" in w
        for w in undated.data_quality.warnings
    )
    assert (old.nav.status, old.nav.age_days, old.nav.max_age_days) == ("stale", 275, val.DEFAULT_NAV_MAX_AGE_DAYS)
    assert any(
        "NAV is 275 days old (as of 2025-12-31; limit 31 days)" in w and "unreliable" in w
        for w in old.data_quality.warnings
    )


def test_recent_metadata_nav_is_current_and_unflagged():
    meta = dict(TRUST_META, nav_per_share=140.0, nav_currency="GBX", nav_as_of="2026-09-30")
    profile = _profile(Fundamentals(ticker="UKW.L", price=112.0, currency="GBp"), meta=meta)

    assert (profile.nav.status, profile.nav.age_days) == ("current", 2)
    assert not any("NAV" in w for w in profile.data_quality.warnings)


def test_nav_exactly_at_the_limit_is_current():
    meta = dict(TRUST_META, nav_per_share=140.0, nav_currency="GBX", nav_as_of="2026-09-01")
    nav = _profile(Fundamentals(ticker="UKW.L", price=112.0, currency="GBp"), meta=meta).nav

    assert (nav.age_days, nav.status) == (31, "current")


def test_undated_metadata_nav_says_so():
    meta = dict(TRUST_META, nav_per_share=140.0, nav_currency="GBX")
    profile = _profile(Fundamentals(ticker="UKW.L", price=112.0, currency="GBp"), meta=meta)

    assert profile.nav.status == "undated"
    assert any("NAV date unknown (recorded NAV)" in w for w in profile.data_quality.warnings)


@pytest.mark.parametrize("as_of", ["30/09/2026", "2026-12-01"])
def test_unreadable_or_future_nav_date_is_undated(as_of):
    meta = dict(TRUST_META, nav_per_share=140.0, nav_currency="GBX", nav_as_of=as_of)
    profile = _profile(Fundamentals(ticker="UKW.L", price=112.0, currency="GBp"), meta=meta)

    assert (profile.nav.status, profile.nav.age_days) == ("undated", None)
    assert any("unreadable or in the future" in w for w in profile.data_quality.warnings)


@pytest.mark.parametrize("configured, expected", [(7, 7), (365, 365), (None, 31), (0, 31), (True, 31), ("x", 31)])
def test_nav_age_limit_comes_from_config(monkeypatch, configured, expected):
    monkeypatch.setattr(val, "_current_config", lambda: type("Cfg", (), {"nav_max_age_days": configured})())
    meta = dict(TRUST_META, nav_per_share=140.0, nav_currency="GBX", nav_as_of="2026-09-22")

    nav = _profile(Fundamentals(ticker="UKW.L", price=112.0, currency="GBp"), meta=meta).nav

    assert nav.max_age_days == expected
    assert nav.status == ("stale" if expected < 10 else "current")


def test_operating_company_nav_has_no_status():
    profile = _profile(Fundamentals(ticker="GRG.L", price=2026.0, currency="GBp"), meta=EQUITY_META)

    assert (profile.nav.status, profile.nav.max_age_days) == (None, None)


# ─────────────────────────── other sections ───────────────────────────


def test_income_and_balance_sheet_are_derived_not_invented():
    fund = Fundamentals(
        ticker="GRG.L",
        dividend_yield=0.0341,
        dividend_payout_ratio=0.5353,
        total_debt=469_200_000,
        total_cash=30_900_000,
        net_debt=438_300_000,
        book_value=6.204,
        shares_outstanding=101_975_000,
        financial_currency="GBP",
        de_ratio=74.2,
    )

    profile = _profile(fund, meta=EQUITY_META)

    assert profile.income.dividend_cover == pytest.approx(1.87)
    assert profile.balance_sheet.net_gearing == pytest.approx(438_300_000 / (6.204 * 101_975_000), abs=1e-4)
    assert profile.balance_sheet.debt_to_equity == 74.2


def test_missing_provider_values_stay_null():
    profile = _profile(Fundamentals(ticker="UKW.L"))

    assert profile.valuation.model_dump() == {"pe_ratio": None, "forward_pe": None, "pb_ratio": None, "ev_ebitda": None}
    assert profile.income.dividend_cover is None
    assert profile.balance_sheet.net_gearing is None


def test_implausible_provider_values_are_flagged():
    fund = Fundamentals(ticker="GRG.L", forward_pe=0.08, dividend_payout_ratio=17.4, dividend_yield=0.4)

    warnings = _profile(fund, meta=EQUITY_META).data_quality.warnings

    assert any("Forward P/E 0.08" in w for w in warnings)
    assert any("Payout ratio 17.40" in w for w in warnings)
    assert any("Dividend yield 40.0%" in w for w in warnings)
    # Flagged values are still reported as the provider gave them.
    assert _profile(fund, meta=EQUITY_META).valuation.forward_pe == 0.08


def test_closed_end_fund_pe_is_null_with_the_provider_value_in_a_warning():
    fund = Fundamentals(ticker="SJG.L", pe_ratio=3.2333, forward_pe=None, pb_ratio=1.11)

    profile = _profile(fund)

    assert profile.valuation.pe_ratio is None and profile.valuation.forward_pe is None
    assert profile.valuation.pb_ratio == 1.11
    assert any(
        "P/E not reported for a closed-end fund (provider gave P/E 3.23)" in w for w in profile.data_quality.warnings
    )


def test_operating_company_keeps_its_pe():
    profile = _profile(Fundamentals(ticker="GRG.L", pe_ratio=18.5, forward_pe=16.0), meta=EQUITY_META)

    assert (profile.valuation.pe_ratio, profile.valuation.forward_pe) == (18.5, 16.0)
    assert not any("closed-end" in w for w in profile.data_quality.warnings)


SJG_ACTIONS = _actions(
    [
        ("2025-10-02", "dividend", 2.85, "GBp"),  # outside the trailing year to 2026-10-02
        ("2026-01-02", "dividend", 2.93, "GBp"),
        ("2026-03-26", "dividend", 3.05, "GBp"),
        ("2026-07-02", "dividend", 3.29, "GBp"),
        ("2026-10-01", "dividend", 4.07, "GBp"),
        ("2026-06-01", "split", 2.0, "GBp"),
        ("2026-10-05", "dividend", 9.99, "GBp"),  # after "today": not yet paid
    ]
)


def _trust_profile(dividend_yield, actions, price=388.0, currency="GBp"):
    fund = Fundamentals(ticker="SJG.L", price=price, currency=currency, dividend_yield=dividend_yield)
    calls = []

    def load_actions(symbol, exchange):
        calls.append((symbol, exchange))
        return actions

    profile = val.instrument_valuation(
        "SJG.L",
        fetch=lambda _t: fund,
        load_prices=_loader({}),
        meta={**TRUST_META, "ticker": "SJG.L"},
        today=TODAY,
        load_actions=load_actions,
    )
    return profile, calls


def test_zero_provider_yield_falls_back_to_trailing_stored_dividends():
    profile, calls = _trust_profile(0.0, SJG_ACTIONS)

    # (2.93 + 3.05 + 3.29 + 4.07)p / 388p
    assert profile.income.dividend_yield == pytest.approx(0.0344, abs=1e-4)
    assert profile.income.dividend_yield_source == "stored_dividends"
    assert calls == [("SJG", "L")]
    assert any("Provider dividend yield is 0" in w for w in profile.data_quality.warnings)


def test_missing_provider_yield_falls_back_quietly():
    profile, _ = _trust_profile(None, SJG_ACTIONS)

    assert profile.income.dividend_yield == pytest.approx(0.0344, abs=1e-4)
    assert profile.income.dividend_yield_source == "stored_dividends"
    assert not any("Provider dividend yield is 0" in w for w in profile.data_quality.warnings)


def test_positive_provider_yield_wins_and_stored_dividends_are_not_read():
    profile, calls = _trust_profile(0.031, SJG_ACTIONS)

    assert profile.income.dividend_yield == 0.031
    assert profile.income.dividend_yield_source == "provider"
    assert calls == []


@pytest.mark.parametrize(
    "actions",
    [
        pd.DataFrame(),
        _actions([("2024-11-07", "dividend", 10.81, "GBp")]),  # nothing in the trailing year
        _actions([("2026-07-02", "dividend", 0.04, "USD")]),  # another currency: no FX estimate
    ],
)
def test_zero_yield_stays_zero_without_usable_stored_dividends(actions):
    profile, _ = _trust_profile(0.0, actions)

    assert profile.income.dividend_yield == 0.0
    assert profile.income.dividend_yield_source == "provider"


def test_trailing_dividend_yield_reconciles_pence_dividends_with_a_pounds_price():
    load = lambda _s, _e: SJG_ACTIONS  # noqa: E731

    assert val.trailing_dividend_yield("SJG.L", 3.88, "GBP", TODAY, load) == pytest.approx(0.0344, abs=1e-4)
    assert val.trailing_dividend_yield("SJG.L", None, "GBP", TODAY, load) is None


@pytest.mark.parametrize(
    "dividend_yield, flagged",
    [(0.00064, True), (0.002, False), (0.0, False), (None, False)],
)
def test_implausibly_low_dividend_yield_is_flagged(dividend_yield, flagged):
    warnings = _profile(Fundamentals(ticker="HICL.L", dividend_yield=dividend_yield)).data_quality.warnings

    assert any("looks implausibly low" in w for w in warnings) is flagged


def test_benchmark_defaults_by_exchange_and_honours_metadata():
    assert val.resolve_benchmark("UKW.L", TRUST_META).model_dump() == {
        "ticker": "FTAL.L",
        "name": "FTSE All-Share (SPDR FTAL ETF)",
        "source": "exchange_default",
        "asset_class": "equity",
        "asset_class_basis": "instrument type 'investment trust'",
        "note": None,
    }
    untyped = val.resolve_benchmark("AAPL.N", {})
    assert untyped.ticker == "VUSA.L" and "assumption that it is a share" in untyped.note
    assert val.resolve_benchmark("SAP.DE", {}).ticker == "VWRL.L"
    override = val.resolve_benchmark("UKW.L", dict(TRUST_META, benchmark="ftal.l", benchmark_name="All-Share"))
    assert (override.ticker, override.name, override.source) == ("FTAL.L", "All-Share", "metadata")


ETF = {"exchange": "L", "instrumentType": "ETF"}


@pytest.mark.parametrize(
    "meta, ticker, expected",
    [
        # Real metadata from the app: the name is trusted over the (often wrong) sector.
        (dict(ETF, name="iShares IV plc GBP Ultrashort Bond UCITS ETF", sector="Fixed Income"), "ERNS.L", "cash"),
        (dict(ETF, name="Goldman Sachs Access UK Gilts 1-10 Years UCITS ETF", sector="Real Estate"), "GBPG.L", "bond"),
        (
            dict(ETF, name="iShares VI plc MSCI EUR HealthCare Sect UCITS ETF", sector="Fixed Income"),
            "ESIH.L",
            "equity",
        ),
        (dict(ETF, name="iShares V plc Gold Producers UCITS ETF", sector="Materials"), "SPGP.L", "commodity"),
        (dict(ETF, name="WisdomTree Energy", sector="Commodities - Energy"), "AIGE.L", "commodity"),
        (dict(ETF, name="Vanguard FTSE All-World UCITS ETF", sector="Financials"), "VWRL.L", "equity"),
        (dict(ETF, name="Leverage Shares Public Limited", sector=None), "AAPL.L", None),
        ({"instrumentType": "MUTUALFUND", "name": "SKG.L,0P000091Q7"}, "SKG.L", None),
        ({"instrumentType": "ETC", "name": "Invesco Physical Markets"}, "SGLD.L", "commodity"),
        # A trust is a listed share unless its name or sector says otherwise.
        (
            {"instrument_type": "Investment Trust", "name": "Brunner Investment Trust", "sector": "Financials"},
            "BUT.L",
            "equity",
        ),
        (
            {"instrument_type": "Investment Trust", "name": "TwentyFour Income Fund", "sector": "Fixed Income"},
            "TFIF.L",
            "bond",
        ),
        ({"instrument_type": "Investment Trust", "name": "BioPharma Credit plc"}, "BPCR.L", "bond"),
        # An operating company's name says nothing about its asset class.
        ({"instrumentType": "Equity", "name": "Gold Fields Ltd"}, "GFI.N", "equity"),
        # A recorded asset class wins over everything else; "Fund" says nothing.
        (dict(ETF, asset_class="Fixed Income", name="Vanguard FTSE All-World"), "X.L", "bond"),
        (dict(ETF, asset_class="Property", name="Vanguard FTSE All-World"), "X.L", "property"),
        (dict(ETF, asset_class="Fund", name="iShares Core UK Gilts"), "IGLT.L", "bond"),
        ({"asset_class": "None", "instrumentType": "Cash"}, "CASH.USD", "cash"),
        ({}, "CASH.EUR", "cash"),
        ({}, "USDGBP.FX", "currency"),
        ({}, "BP.L", "equity"),
    ],
)
def test_asset_class_is_inferred_from_the_strongest_signal(meta, ticker, expected):
    assert val.classify_asset_class(meta, ticker)[0] == expected


def test_non_equity_or_unknown_fund_gets_no_default_benchmark():
    bond = val.resolve_benchmark("ERNS.L", dict(ETF, name="iShares GBP Ultrashort Bond UCITS ETF"))
    assert (bond.ticker, bond.name, bond.source, bond.asset_class) == (None, None, "none", "cash")
    assert "No comparable benchmark" in bond.note and "ultrashort" in bond.note

    unknown = val.resolve_benchmark("AAPL.L", dict(ETF, name="Leverage Shares Public Limited"))
    assert unknown.ticker is None and "asset class is unknown" in unknown.note

    # An explicit benchmark is always honoured, whatever the asset class.
    gilts = val.resolve_benchmark("IGLT.L", dict(ETF, name="iShares Core UK Gilts", benchmark="GLTS.L"))
    assert (gilts.ticker, gilts.source, gilts.asset_class, gilts.note) == ("GLTS.L", "metadata", "bond", None)


def test_bond_fund_valuation_has_no_beta_and_says_why():
    meta = {"ticker": "ERNS.L", "exchange": "L", "instrumentType": "ETF", "name": "GBP Ultrashort Bond UCITS ETF"}
    loads = []

    def load(ticker, days):
        loads.append(ticker)
        return _closes(_random_walk(seed=7)) if ticker == "ERNS.L" else _closes(_random_walk(seed=8))

    profile = val.instrument_valuation(
        "ERNS.L", fetch=lambda t: Fundamentals(ticker=t), load_prices=load, meta=meta, today=TODAY
    )

    assert profile.benchmark.ticker is None and profile.benchmark.source == "none"
    assert profile.risk.beta_3y is None
    assert profile.risk.volatility_1y is not None
    assert loads == ["ERNS.L"]
    warnings = profile.data_quality.warnings
    assert any("No comparable benchmark" in w for w in warnings)
    assert not any("beta not computed" in w for w in warnings)


def test_padded_epic_is_valued_as_its_lse_listing():
    fetched = []

    def fetch(ticker):
        fetched.append(ticker)
        return Fundamentals(ticker=ticker)

    profile = val.instrument_valuation("AV.", fetch=fetch, load_prices=_loader({}), meta={}, today=TODAY)

    assert fetched == ["AV.L"]
    assert profile.ticker == "AV.L"
    assert profile.benchmark.ticker == "FTAL.L"


def test_risk_and_data_quality_from_price_history():
    bench = _closes(_random_walk(seed=5))
    own_values = _random_walk(seed=6)
    own_values[600] = own_values[599] / 10  # a pence/pounds artefact for one day
    own = _closes(own_values)

    profile = _profile(prices={"UKW.L": own, "FTAL.L": bench})

    assert profile.risk.history_years == pytest.approx(5.0, abs=0.1)
    assert profile.risk.volatility_1y is not None
    assert profile.risk.beta_3y is not None and profile.risk.beta_weeks >= 150
    assert profile.risk.max_drawdown is not None and profile.risk.max_drawdown <= -0.9
    assert profile.data_quality.price_last_date == "2026-10-02"
    assert profile.data_quality.price_stale is False
    assert len(profile.data_quality.suspect_moves) == 2
    assert any("likely data artefacts" in w for w in profile.data_quality.warnings)


def test_stale_series_is_flagged_and_price_falls_back_to_last_close():
    own = _closes(_random_walk(n=300), end="2026-09-01")

    profile = _profile(prices={"UKW.L": own})

    assert profile.data_quality.price_stale is True
    assert profile.price == pytest.approx(own.iloc[-1])
    assert profile.price_currency == "GBX"
    assert any("stale" in w for w in profile.data_quality.warnings)
    assert any("beta not computed" in w for w in profile.data_quality.warnings)


def test_provider_and_price_failures_degrade_to_warnings():
    def boom(_ticker):
        raise RuntimeError("provider down")

    def broken_loader(_ticker, _days):
        raise OSError("cache unreadable")

    profile = val.instrument_valuation("UKW.L", fetch=boom, load_prices=broken_loader, meta=TRUST_META, today=TODAY)

    assert profile.name is None
    assert profile.nav.nav_per_share is None
    warnings = profile.data_quality.warnings
    assert any("provider down" in w for w in warnings)
    assert any("cache unreadable" in w for w in warnings)
    assert any("No price history" in w for w in warnings)


def test_provider_http_error_warning_never_echoes_the_request_url():
    url = "https://www.alphavantage.co/query?function=OVERVIEW&symbol=UKW.L&apikey=SECRET123"

    def http_error(_ticker):
        response = requests.Response()
        response.status_code = 500
        raise requests.HTTPError(f"500 Server Error for url: {url}", response=response)

    profile = val.instrument_valuation(
        "UKW.L", fetch=http_error, load_prices=lambda _t, _d: pd.Series(dtype=float), meta=TRUST_META, today=TODAY
    )

    warnings = profile.data_quality.warnings
    assert "Fundamentals could not be fetched: provider request failed (HTTP 500)" in warnings
    assert not any("SECRET123" in w or "apikey" in w for w in warnings)


def test_ticker_is_required():
    with pytest.raises(ValueError):
        val.instrument_valuation("  ", meta={})


def test_default_loader_skips_yahoo_when_offline(monkeypatch):
    monkeypatch.setattr("backend.timeseries.cache.load_meta_timeseries", lambda *a, **k: pd.DataFrame())
    monkeypatch.setattr(val, "_yahoo_closes", lambda *a: pytest.fail("must not call Yahoo offline"))

    assert val.default_price_loader("FTAL.L", 100).empty


# ─────────────────────────── nestfeather-advanced#735 ───────────────────────────


def test_undated_book_value_gives_no_headline_premium():
    # SJG.L on 2026-10-09: an undated book value read as a +11.3% premium; the trust was at a discount.
    fund = Fundamentals(ticker="UKW.L", price=111.3, currency="GBp", financial_currency="GBP", book_value=1.0)

    profile = _profile(fund)

    assert (profile.nav.source, profile.nav.status) == ("reported_book_value", "undated")
    assert profile.nav.nav_per_share == 1.0
    assert profile.nav.premium_discount is None
    assert any("book value is undated" in w and "+11.3%" in w for w in profile.data_quality.warnings)


def test_dated_book_value_and_undated_metadata_nav_keep_their_premium():
    fund = Fundamentals(
        ticker="UKW.L",
        price=112.5,
        currency="GBp",
        financial_currency="GBP",
        book_value=1.25,
        book_value_as_of="2025-12-31",
    )
    assert _profile(fund).nav.premium_discount == pytest.approx(-0.1)

    meta = dict(TRUST_META, nav_per_share=140.0, nav_currency="GBX")
    assert _profile(Fundamentals(ticker="UKW.L", price=112.0, currency="GBp"), meta=meta).nav.premium_discount == (
        pytest.approx(-0.2)
    )


@pytest.mark.parametrize(
    "sector, ticker",
    [
        ("Japan", "VJPN.L"),
        ("japanese smaller companies", "VJPN.L"),
        ("Asia Pacific", "VAPX.L"),
        ("China / Greater China", "HMCH.L"),
        ("Europe", "VERX.L"),
        ("Global Emerging Markets", "VFEM.L"),
        ("Global", "VWRL.L"),
        ("North America", "VUSA.L"),
    ],
)
def test_aic_sector_picks_a_regional_benchmark(sector, ticker):
    benchmark = val.resolve_benchmark("SJG.L", dict(TRUST_META, aic={"sector": sector}))

    assert (benchmark.ticker, benchmark.source) == (ticker, "aic_sector")
    assert benchmark.asset_class == "equity"
    assert sector in benchmark.note


@pytest.mark.parametrize("aic", [{"sector": "UK Equity Income"}, {"sector": ""}, {}, "Japan", None])
def test_unmapped_or_missing_aic_sector_keeps_the_exchange_default(aic):
    benchmark = val.resolve_benchmark("UKW.L", dict(TRUST_META, aic=aic))

    assert (benchmark.ticker, benchmark.source) == ("FTAL.L", "exchange_default")


def test_metadata_benchmark_wins_over_aic_sector():
    meta = dict(TRUST_META, aic={"sector": "Japan"}, benchmark="JPNL.L", benchmark_name="TOPIX")

    assert (val.resolve_benchmark("SJG.L", meta).ticker, val.resolve_benchmark("SJG.L", meta).source) == (
        "JPNL.L",
        "metadata",
    )


def test_aic_sector_never_gives_a_non_equity_trust_an_equity_benchmark():
    meta = dict(TRUST_META, asset_class="bond", aic={"sector": "Global"})

    assert val.resolve_benchmark("X.L", meta).source == "none"
