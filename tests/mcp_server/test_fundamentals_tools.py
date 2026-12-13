import inspect

import anyio
import pytest
import requests
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from nestfeather_advanced.mcp_server import fundamentals_tools as ft
from nestfeather_advanced.screener import Fundamentals, screen


async def _tool_names(server):
    return {t.name for t in await server.list_tools()}


def test_all_fundamentals_tools_are_registered():
    server = MCPServer("t")

    ft.register_fundamentals_tools(server)

    assert anyio.run(_tool_names, server) == {
        "get_instrument_fundamentals",
        "get_instrument_valuation",
        "get_instrument_technicals",
        "screen_instruments",
        "screen_portfolio_valuations",
        "screen_portfolio_technicals",
        "get_peer_comparison",
    }


def test_fundamentals_tools_are_on_the_main_server():
    from nestfeather_advanced.mcp_server import tools

    names = anyio.run(_tool_names, tools.mcp)

    assert {"get_instrument_fundamentals", "screen_instruments", "get_peer_comparison"} <= names


def test_get_instrument_fundamentals_keeps_missing_values_as_null(monkeypatch):
    monkeypatch.setattr(ft, "fetch_fundamentals", lambda t: Fundamentals(ticker=t.upper(), pe_ratio=12.0))

    result = ft.get_instrument_fundamentals(" aapl.n ")

    assert result["ticker"] == "AAPL.N"
    assert result["pe_ratio"] == 12.0
    assert "pb_ratio" in result and result["pb_ratio"] is None


def test_get_instrument_fundamentals_requires_a_ticker():
    with pytest.raises(ToolError, match="ticker is required"):
        ft.get_instrument_fundamentals("  ")


def test_get_instrument_fundamentals_surfaces_provider_errors(monkeypatch):
    def boom(_ticker):
        raise requests.HTTPError("503 Service Unavailable")

    monkeypatch.setattr(ft, "fetch_fundamentals", boom)

    with pytest.raises(ToolError, match="get_instrument_fundamentals failed: 503"):
        ft.get_instrument_fundamentals("VOD.L")


def test_get_instrument_valuation_returns_the_nested_profile(monkeypatch):
    from nestfeather_advanced.screener.valuation import BenchmarkInfo, InstrumentValuation

    seen = []

    def fake(ticker):
        seen.append(ticker)
        return InstrumentValuation(ticker="UKW.L", benchmark=BenchmarkInfo(ticker="FTAL.L", source="exchange_default"))

    monkeypatch.setattr(ft, "instrument_valuation", fake)

    result = ft.get_instrument_valuation("ukw.l")

    assert seen == ["ukw.l"]
    assert result["benchmark"]["ticker"] == "FTAL.L"
    assert result["nav"]["premium_discount"] is None
    assert result["data_quality"]["warnings"] == []


def test_get_instrument_valuation_requires_a_ticker():
    with pytest.raises(ToolError, match="get_instrument_valuation failed: ticker is required"):
        ft.get_instrument_valuation(" ")


def test_screen_instruments_passes_filters_and_deduplicates_tickers(monkeypatch):
    captured = {}

    def fake_screen(tickers, **filters):
        captured["tickers"] = tickers
        captured["filters"] = filters
        return [Fundamentals(ticker="VOD.L", pb_ratio=0.8)]

    monkeypatch.setattr(ft, "screen", fake_screen)

    rows = ft.screen_instruments(["vod.l", "VOD.L", " bp.l "], {"pb_max": 1, "pe_max": 15.5})

    assert captured == {"tickers": ["VOD.L", "BP.L"], "filters": {"pb_max": 1, "pe_max": 15.5}}
    assert rows[0]["ticker"] == "VOD.L"
    assert rows[0]["pb_ratio"] == 0.8


def test_screen_instruments_without_filters_forwards_an_empty_filter_dict(monkeypatch):
    captured = {}

    def fake_screen(tickers, **filters):
        captured["filters"] = filters
        return []

    monkeypatch.setattr(ft, "screen", fake_screen)

    assert ft.screen_instruments(["VOD.L"]) == []
    assert captured["filters"] == {}


def test_screen_instruments_canonicalises_a_padded_epic_end_to_end(monkeypatch):
    # The real screen() path: AV. is fetched as its listing AV.L and keeps its data.
    seen = []

    def fake_fetch(ticker):
        seen.append(ticker)
        return Fundamentals(ticker="AV.L", pe_ratio=9.5, dividend_yield=0.07)

    monkeypatch.setattr("nestfeather_advanced.screener.fetch_fundamentals", fake_fetch)

    rows = ft.screen_instruments(["AV."], {"dividend_yield_min": 0.05})

    assert seen == ["AV."]
    assert [(r["ticker"], r["pe_ratio"]) for r in rows] == [("AV.L", 9.5)]


def test_screen_filters_match_the_screen_thresholds():
    # SCREEN_FILTERS is a hand-kept list; it must name exactly screen()'s
    # keyword-only *_min/*_max thresholds, so neither side drifts silently.
    thresholds = {
        name
        for name, param in inspect.signature(screen).parameters.items()
        if param.kind is param.KEYWORD_ONLY and name.endswith(("_min", "_max"))
    }
    assert set(ft.SCREEN_FILTERS) == thresholds
    assert len(ft.SCREEN_FILTERS) == len(set(ft.SCREEN_FILTERS))


def test_a_new_non_threshold_screen_option_is_not_a_filter(monkeypatch):
    # The allowlist is literal: an option added to screen() (here a cache flag)
    # never becomes a caller-settable filter on its own.
    def screen_with_cache(tickers, *, pe_max=None, cache=True):
        return []

    monkeypatch.setattr(ft, "screen", screen_with_cache)
    with pytest.raises(ValueError, match=r"unknown filters \['cache'\]"):
        ft._clean_filters({"cache": 0})
    assert ft._clean_filters({"pe_max": 10}) == {"pe_max": 10}


def test_get_peer_comparison_refuses_more_peers_than_it_compares():
    with pytest.raises(ToolError, match="at most 10 entries"):
        ft.get_peer_comparison("SSE.L", [f"P{i}.L" for i in range(11)])


def test_screen_filters_cover_the_new_valuation_thresholds():
    assert {"pb_max", "ps_max", "ev_ebitda_max", "revenue_growth_min", "earnings_growth_min", "pe_max"} <= set(
        ft.SCREEN_FILTERS
    )


@pytest.mark.parametrize(
    "tickers, filters, message",
    [
        ([], None, "at least one ticker"),
        ([f"T{i}" for i in range(51)], None, "at most 50"),
        (["VOD.L"], {"cheap": 1}, r"unknown filters \['cheap'\]"),
        (["VOD.L"], {"pe_max": "15"}, "pe_max must be a number"),
        (["VOD.L"], {"pe_max": True}, "pe_max must be a number"),
    ],
)
def test_screen_instruments_rejects_bad_input(tickers, filters, message):
    with pytest.raises(ToolError, match=message):
        ft.screen_instruments(tickers, filters)


def test_get_peer_comparison_delegates_with_cleaned_peers(monkeypatch):
    captured = {}

    def fake_peer_comparison(ticker, peers):
        captured.update(ticker=ticker, peers=peers)
        return {"ticker": ticker}

    monkeypatch.setattr(ft, "peer_comparison", fake_peer_comparison)

    ft.get_peer_comparison("SSE.L", ["ukw.l", "NG.L"])
    assert captured == {"ticker": "SSE.L", "peers": ["UKW.L", "NG.L"]}

    ft.get_peer_comparison("SSE.L")
    assert captured == {"ticker": "SSE.L", "peers": None}


def test_get_peer_comparison_surfaces_missing_sector(monkeypatch):
    def fake_peer_comparison(ticker, peers):
        raise ValueError(f"No sector recorded for {ticker}; pass peers explicitly to compare it.")

    monkeypatch.setattr(ft, "peer_comparison", fake_peer_comparison)

    with pytest.raises(ToolError, match="No sector recorded for X.L"):
        ft.get_peer_comparison("X.L")


def test_get_instrument_fundamentals_takes_several_tickers_and_lists_failures(monkeypatch):
    def fake(ticker):
        if ticker == "BAD.L":
            response = requests.Response()
            response.status_code = 503
            url = "https://www.alphavantage.co/query?function=OVERVIEW&symbol=BAD.L&apikey=SECRET"
            raise requests.HTTPError(f"503 Server Error for url: {url}", response=response)
        return Fundamentals(ticker=ticker, pe_ratio=10.0, source="yahoo", as_of="2026-10-03")

    monkeypatch.setattr(ft, "fetch_fundamentals", fake)

    result = ft.get_instrument_fundamentals(tickers=["vod.l", "VOD.L", "bad.l", " bp.l "])

    assert [row["ticker"] for row in result["results"]] == ["VOD.L", "BP.L"]
    assert result["results"][0]["source"] == "yahoo"
    assert result["results"][0]["as_of"] == "2026-10-03"
    # The provider URL (with its API key) is not passed on.
    assert result["failed"] == [{"ticker": "BAD.L", "error": "provider request failed (HTTP 503)"}]


def test_get_instrument_fundamentals_reports_padded_epics_under_the_requested_ticker(monkeypatch):
    # fetch_fundamentals answers a padded EPIC under its listing; the tool keeps the caller's form.
    monkeypatch.setattr(ft, "fetch_fundamentals", lambda t: Fundamentals(ticker=t.rstrip(".") + ".L", pe_ratio=9.0))

    assert ft.get_instrument_fundamentals(ticker="av.")["ticker"] == "AV."
    result = ft.get_instrument_fundamentals(tickers=["AV.", "BP.L"])
    assert [row["ticker"] for row in result["results"]] == ["AV.", "BP.L"]
    assert result["results"][0]["pe_ratio"] == 9.0


def test_get_instrument_fundamentals_returns_null_provenance_when_no_provider_has_data(monkeypatch):
    monkeypatch.setattr(ft, "fetch_fundamentals", lambda t: Fundamentals(ticker=t))

    result = ft.get_instrument_fundamentals("VOD.L")

    assert result["source"] is None and result["as_of"] is None and result["dividend_yield"] is None


@pytest.mark.parametrize(
    "kwargs, message",
    [
        ({"ticker": "VOD.L", "tickers": ["BP.L"]}, "not both"),
        ({"tickers": []}, "at least one ticker"),
        ({"tickers": [f"T{i}" for i in range(21)]}, "at most 20"),
        ({}, "ticker is required"),
    ],
)
def test_get_instrument_fundamentals_rejects_bad_ticker_arguments(kwargs, message):
    with pytest.raises(ToolError, match=message):
        ft.get_instrument_fundamentals(**kwargs)


def test_screen_portfolio_valuations_reads_the_portfolios_and_cleans_owners(monkeypatch):
    captured = {}

    def fake_screen(portfolios, **kwargs):
        captured.update(portfolios=portfolios, **kwargs)
        return {"results": []}

    monkeypatch.setattr(ft, "list_portfolios", lambda: [{"owner": "alex"}])
    monkeypatch.setattr(ft, "portfolio_valuation_screen", fake_screen)

    ft.screen_portfolio_valuations([" alex ", "alex", ""], {"pe_cheap_max": 12}, include_trusts=True)

    assert captured == {
        "portfolios": [{"owner": "alex"}],
        "owners": ["alex"],
        "thresholds": {"pe_cheap_max": 12},
        "include_trusts": True,
    }


def test_screen_portfolio_valuations_empty_owners_screens_everyone(monkeypatch):
    captured = {}
    monkeypatch.setattr(ft, "list_portfolios", lambda: [{"owner": "alex"}])
    monkeypatch.setattr(ft, "portfolio_valuation_screen", lambda portfolios, **kwargs: captured.update(kwargs))

    ft.screen_portfolio_valuations([])

    assert captured["owners"] is None


@pytest.mark.parametrize(
    "kwargs, message",
    [
        ({"owners": "alex"}, "owners must be an array of strings"),
        ({"owners": [1, 2]}, "owners must be an array of strings"),
        ({"thresholds": [1]}, "thresholds must be an object"),
        ({"owners": ["nobody"]}, "unknown owners"),
        ({"owners": ["", "  "]}, "owners must name at least one owner"),
        ({"thresholds": {"pe_max": 1}}, "unknown thresholds"),
    ],
)
def test_screen_portfolio_valuations_rejects_bad_input(monkeypatch, kwargs, message):
    monkeypatch.setattr(ft, "list_portfolios", lambda: [{"owner": "alex", "accounts": []}])

    with pytest.raises(ToolError, match=message):
        ft.screen_portfolio_valuations(**kwargs)


def test_get_instrument_technicals_returns_the_nested_readings(monkeypatch):
    from nestfeather_advanced.screener.technicals import InstrumentTechnicals, RelativeStrength
    from nestfeather_advanced.screener.valuation import BenchmarkInfo

    seen = []

    def fake(ticker):
        seen.append(ticker)
        return InstrumentTechnicals(
            ticker="ADBE.N",
            relative_strength=RelativeStrength(benchmark=BenchmarkInfo(ticker="VUSA.L", source="exchange_default")),
        )

    monkeypatch.setattr(ft, "instrument_technicals", fake)

    result = ft.get_instrument_technicals("adbe.n")

    assert seen == ["adbe.n"]
    assert result["relative_strength"]["benchmark"]["ticker"] == "VUSA.L"
    assert result["rsi"]["value"] is None
    assert result["signals"] == []


def test_get_instrument_technicals_requires_a_ticker():
    with pytest.raises(ToolError, match="get_instrument_technicals failed: ticker is required"):
        ft.get_instrument_technicals(" ")


def test_screen_portfolio_technicals_reads_the_portfolios_and_cleans_owners(monkeypatch):
    captured = {}

    def fake_screen(portfolios, **kwargs):
        captured.update(portfolios=portfolios, **kwargs)
        return {"results": []}

    monkeypatch.setattr(ft, "list_portfolios", lambda: [{"owner": "alex"}])
    monkeypatch.setattr(ft, "portfolio_technicals_screen", fake_screen)

    ft.screen_portfolio_technicals([" alex ", "alex", ""], {"rsi_zone": "oversold"}, "-excess_1y", 5)

    assert captured == {
        "portfolios": [{"owner": "alex"}],
        "owners": ["alex"],
        "filters": {"rsi_zone": "oversold"},
        "sort_by": "-excess_1y",
        "limit": 5,
    }


@pytest.mark.parametrize(
    "kwargs, message",
    [
        ({"owners": "alex"}, "owners must be an array of strings"),
        ({"owners": ["nobody"]}, "unknown owners"),
        ({"filters": {"pe_max": 1}}, "unknown filters"),
        ({"filters": {"trend": "sideways"}}, "filter trend must be one of"),
        ({"sort_by": "price"}, "unknown sort_by"),
        ({"limit": 0}, "limit must be a positive integer"),
    ],
)
def test_screen_portfolio_technicals_rejects_bad_input(monkeypatch, kwargs, message):
    monkeypatch.setattr(ft, "list_portfolios", lambda: [{"owner": "alex", "accounts": []}])

    with pytest.raises(ToolError, match=message):
        ft.screen_portfolio_technicals(**kwargs)


def test_get_instrument_fundamentals_returns_statement_fields_and_altman_z(monkeypatch):
    monkeypatch.setattr(
        ft,
        "fetch_fundamentals",
        lambda t: Fundamentals(
            ticker=t, interest_coverage=2.5033, ebit=378_000_000, statements_as_of="2026-03-31", altman_z=1.82
        ),
    )

    result = ft.get_instrument_fundamentals("BME.L")

    assert (result["interest_coverage"], result["ebit"], result["altman_z"]) == (2.5033, 378_000_000, 1.82)
    assert result["statements_as_of"] == "2026-03-31"
    # Statement fields the provider did not supply are null, never 0.
    for field in ("total_assets", "total_liabilities", "retained_earnings", "working_capital"):
        assert field in result and result[field] is None
