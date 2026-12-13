import anyio
import pytest
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from nestfeather_advanced.mcp_server import credit_risk_tools
from nestfeather_advanced.mcp_server.credit_risk_tools import assess, get_credit_risk, market_context
from nestfeather_advanced.mcp_server.tool_switches import TOOLSET_OF
from nestfeather_advanced.screener import Fundamentals
from nestfeather_advanced.screener.technicals import InstrumentTechnicals, MovingAverages, Range52w, RelativeStrength
from nestfeather_advanced.screener.valuation import BenchmarkInfo

# A healthy company: every signal on the safe side of its threshold.
SAFE = dict(
    source="yahoo",
    as_of="2026-10-10",
    statements_as_of="2025-12-31",
    altman_z=4.0,
    interest_coverage=12.0,
    net_debt_to_ebitda=1.0,
    current_ratio=1.5,
    fcf=100.0,
    net_debt=500,
)
COMPANY = {"sector": "Industrials", "instrument_type": "Equity"}


def _f(**overrides):
    return Fundamentals(ticker="X.L", name="X plc", **{**SAFE, **overrides})


def _t(from_high=-0.10, vs_200=0.05):
    return InstrumentTechnicals(
        ticker="X.L",
        as_of="2026-10-09",
        moving_averages=MovingAverages(vs_sma_200=vs_200),
        range_52w=Range52w(from_high=from_high),
        relative_strength=RelativeStrength(benchmark=BenchmarkInfo(source="none")),
    )


def test_healthy_company_is_low_with_no_reasons():
    row = assess("X.L", _f(), _t(), COMPANY)

    assert row["band"] == "low"
    assert row["reasons"] == [] and row["data_gaps"] == []
    assert row["signals"]["altman_z"] == {"value": 4.0, "threshold": 1.8, "as_of": "2025-12-31", "source": "yahoo"}


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"altman_z": 1.79}, "Altman Z 1.79 is below the 1.8 distress line"),
        ({"interest_coverage": 1.49}, "interest cover 1.49x is below 1.5x"),
        ({"interest_coverage": -6.8}, "interest cover -6.80x is below 1.5x"),
    ],
)
def test_high_band_boundaries(overrides, reason):
    row = assess("X.L", _f(**overrides), _t(), COMPANY)

    assert row["band"] == "high"
    assert reason in row["reasons"]


@pytest.mark.parametrize(
    ("overrides", "technicals", "reason"),
    [
        ({"altman_z": 1.8}, None, "Altman Z 1.80 is in the 1.8-3.0 grey zone"),
        ({"altman_z": 2.99}, None, "Altman Z 2.99 is in the 1.8-3.0 grey zone"),
        ({"net_debt_to_ebitda": 4.01}, None, "net debt is 4.0x EBITDA (above 4.0x)"),
        ({"fcf": -1.0}, None, "free cash flow is negative"),
        ({}, (-0.41, -0.01), "price is 41% below its 52-week high and under its 200-day average"),
    ],
)
def test_watch_band_boundaries(overrides, technicals, reason):
    tech = _t(*technicals) if technicals else _t()
    row = assess("X.L", _f(**overrides), tech, COMPANY)

    assert row["band"] == "watch"
    assert row["reasons"] == [reason]


@pytest.mark.parametrize(
    ("overrides", "technicals"),
    [
        ({"altman_z": 3.0}, None),
        ({"net_debt_to_ebitda": 4.0}, None),
        ({"current_ratio": 1.0}, None),
        ({"fcf": 0.0}, None),
        # A deep fall above the 200-day average, or a shallow one below it, is not flagged.
        ({}, (-0.50, 0.01)),
        ({}, (-0.39, -0.20)),
    ],
)
def test_values_on_the_safe_side_of_each_boundary_stay_low(overrides, technicals):
    tech = _t(*technicals) if technicals else _t()

    assert assess("X.L", _f(**overrides), tech, COMPANY)["band"] == "low"


def test_a_low_current_ratio_alone_does_not_flag():
    row = assess("X.L", _f(current_ratio=0.5), _t(), COMPANY)

    assert row["band"] == "low"
    assert row["reasons"] == []
    assert row["signals"]["current_ratio"]["value"] == 0.5


def test_a_low_current_ratio_supports_another_watch_flag():
    row = assess("X.L", _f(current_ratio=0.99, fcf=-1.0), _t(), COMPANY)

    assert row["band"] == "watch"
    assert row["reasons"] == ["free cash flow is negative", "current ratio 0.99 is below 1.0"]


def test_a_low_current_ratio_supports_a_high_flag():
    row = assess("X.L", _f(altman_z=1.0, current_ratio=0.5), _t(), COMPANY)

    assert row["band"] == "high"
    assert row["reasons"][-1] == "current ratio 0.50 is below 1.0"


def test_high_reasons_also_list_watch_reasons():
    row = assess("X.L", _f(altman_z=1.0, fcf=-5.0), _t(), COMPANY)

    assert row["band"] == "high"
    assert row["reasons"] == ["Altman Z 1.00 is below the 1.8 distress line", "free cash flow is negative"]


def test_missing_core_inputs_are_unknown_never_low():
    row = assess("X.L", _f(altman_z=None, interest_coverage=None), _t(), COMPANY)

    assert row["band"] == "unknown"
    assert {"altman_z", "interest_coverage"} <= set(row["data_gaps"])


def test_missing_core_inputs_with_a_watch_signal_are_still_unknown_with_the_reason():
    row = assess("X.L", _f(altman_z=None, interest_coverage=None, fcf=-1.0), _t(), COMPANY)

    assert row["band"] == "unknown"
    assert "free cash flow is negative" in row["reasons"]


def test_one_core_input_is_enough_to_band():
    assert assess("X.L", _f(altman_z=None), _t(), COMPANY)["band"] == "low"


@pytest.mark.parametrize("sector", ["Financials", "Real Estate", "Banks", "Insurance"])
def test_financial_and_property_sectors_skip_altman_z_and_interest_cover(sector):
    row = assess("X.L", _f(altman_z=0.5, interest_coverage=0.5), _t(), {"sector": sector})

    assert row["not_applicable"] is True
    assert row["band"] == "low"
    assert row["reasons"] == [f"Altman Z and interest cover not applied to sector {sector!r}"]
    assert "altman_z" not in row["data_gaps"]


def test_not_applicable_sector_still_bands_on_the_other_signals():
    row = assess("X.L", _f(altman_z=0.5, net_debt_to_ebitda=7.4), _t(), {"sector": "Real Estate"})

    assert row["band"] == "watch"
    assert row["reasons"][0] == "net debt is 7.4x EBITDA (above 4.0x)"


def test_not_applicable_sector_with_no_other_inputs_is_unknown():
    row = assess("X.L", _f(net_debt_to_ebitda=None, current_ratio=None, fcf=None), _t(), {"sector": "Financials"})

    assert row["band"] == "unknown"


def test_missing_technicals_are_a_data_gap_not_a_failure():
    row = assess("X.L", _f(), None, COMPANY)

    assert row["band"] == "low"
    assert set(row["data_gaps"]) == {"from_52w_high", "vs_sma_200"}


def test_net_cash_is_reported_as_a_mitigation():
    row = assess("X.L", _f(interest_coverage=-16.0, net_debt=-296), _t(), COMPANY)

    assert row["band"] == "high"
    assert row["mitigations"] == ["the company holds more cash than debt (net cash)"]


# --- tool-level behaviour --------------------------------------------------------------

PORTFOLIOS = [
    {
        "owner": "steve",
        "accounts": [
            {
                "holdings": [
                    {"ticker": "SAFE.L", "units": 10},
                    {"ticker": "RISKY.L", "units": 10},
                    {"ticker": "GREY.L", "units": 10},
                    {"ticker": "NODATA.L", "units": 10},
                    {"ticker": "ETF.L", "units": 10},
                    {"ticker": "TRUST.L", "units": 10},
                    {"ticker": "BROKEN.L", "units": 10},
                    {"ticker": "CASH.GBP", "units": 1000},
                ]
            }
        ],
    },
    {"owner": "alex", "accounts": [{"holdings": [{"ticker": "ALEX.L", "units": 1}]}]},
]
FUNDAMENTALS = {
    "SAFE.L": {},
    "RISKY.L": {"altman_z": 1.2},
    "GREY.L": {"altman_z": 2.5},
    "NODATA.L": {"altman_z": None, "interest_coverage": None},
    "ALEX.L": {},
}
META = {
    "ETF.L": {"instrument_type": "ETF"},
    "TRUST.L": {"instrument_type": "Investment Trust"},
}


@pytest.fixture
def wired(monkeypatch):
    fetched = []

    def _fetch(ticker):
        fetched.append(ticker)
        if ticker == "BROKEN.L":
            raise RuntimeError("provider down")
        return _f(**FUNDAMENTALS.get(ticker, {})).model_copy(update={"ticker": ticker})

    spreads_calls = []

    def _spreads(series=None, **_):
        spreads_calls.append(series)
        return {"latest": {name: {"value": 3.0, "date": "2026-10-08", "percentile": 40.0} for name in series}}

    monkeypatch.setattr(credit_risk_tools, "fetch_fundamentals", _fetch)
    monkeypatch.setattr(credit_risk_tools, "instrument_technicals", lambda t: _t())
    monkeypatch.setattr(credit_risk_tools, "get_instrument_meta", lambda t: META.get(t, COMPANY))
    monkeypatch.setattr(credit_risk_tools, "list_portfolios", lambda: PORTFOLIOS)
    monkeypatch.setattr(credit_risk_tools, "get_credit_spreads", _spreads)
    return {"fetched": fetched, "spreads_calls": spreads_calls}


def test_owners_mode_sorts_by_band_and_skips_funds_and_trusts(wired):
    out = get_credit_risk(owners=["steve"])

    assert [r["ticker"] for r in out["results"]] == ["RISKY.L", "GREY.L", "SAFE.L", "NODATA.L"]
    assert [r["band"] for r in out["results"]] == ["high", "watch", "low", "unknown"]
    assert {s["ticker"] for s in out["skipped"]} == {"ETF.L", "TRUST.L"}
    assert out["failed"] == [{"ticker": "BROKEN.L", "error": "provider down"}]
    assert out["counts"] == {"high": 1, "watch": 1, "low": 1, "unknown": 1}
    assert all(r["owners"] == ["steve"] for r in out["results"])
    assert "ETF.L" not in wired["fetched"] and "ALEX.L" not in wired["fetched"]


def test_market_context_is_read_once_per_call(wired):
    out = get_credit_risk(owners=["steve"])

    assert len(wired["spreads_calls"]) == 1
    assert out["market_context"]["available"] is True
    assert out["market_context"]["series"]["us_high_yield"]["value"] == 3.0


def test_single_ticker_mode(wired):
    out = get_credit_risk(ticker="risky.l")

    assert [r["ticker"] for r in out["results"]] == ["RISKY.L"]
    assert out["results"][0]["band"] == "high"
    assert "owners" not in out["results"][0]
    assert out["thresholds"]["altman_z_distress_below"] == 1.8


@pytest.mark.parametrize(
    "kwargs",
    [{}, {"ticker": "A.L", "owners": ["steve"]}, {"ticker": "A.L", "tickers": ["B.L"]}],
)
def test_exactly_one_mode_is_required(wired, kwargs):
    with pytest.raises(ToolError, match="exactly one of ticker, tickers or owners"):
        get_credit_risk(**kwargs)


def test_too_many_tickers_is_an_error(wired):
    with pytest.raises(ToolError, match="at most 20"):
        get_credit_risk(tickers=[f"T{i}.L" for i in range(21)])


def test_unknown_owner_is_an_error(wired):
    with pytest.raises(ToolError, match="unknown owners"):
        get_credit_risk(owners=["nobody"])


def test_market_context_unavailable_when_nothing_is_stored():
    def _empty(series=None, **_):
        return {"latest": {name: {"value": None} for name in series}}

    context = market_context(_empty)

    assert context["available"] is False
    assert context["reason"] == "no credit spread series stored yet"


def test_market_context_unavailable_when_the_spreads_tool_fails():
    def _fail(series=None, **_):
        raise ToolError("store unreadable")

    assert market_context(_fail) == {"available": False, "reason": "store unreadable"}


def test_tool_is_registered_in_the_market_toolset():
    server = MCPServer("test")
    credit_risk_tools.register_credit_risk_tools(server)

    names = [tool.name for tool in anyio.run(server.list_tools)]

    assert names == ["get_credit_risk"]
    assert TOOLSET_OF["get_credit_risk"] == "market"
