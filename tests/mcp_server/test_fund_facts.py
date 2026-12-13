import datetime as dt
import json

import anyio
import pytest
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from nestfeather_advanced.mcp_server import fund_facts_tools, tools
from nestfeather_advanced.mcp_server.fund_facts_tools import (
    FACT_FIELDS,
    STALE_AFTER_DAYS,
    fund_facts_report,
    get_fund_facts,
)

TODAY = dt.date(2026, 10, 5)
SLXX_URL = "https://www.ishares.com/uk/individual/en/products/251832/"
GBPG_URL = "https://am.gs.com/en-gb/advisors/funds/detail/PI/GBPG"

SLXX_META = {
    "ticker": "SLXX.L",
    "name": "iShares Core £ Corp Bond UCITS ETF GBP (Dist)",
    "instrumentType": "ETF",
    "fund_facts": {
        "as_of": "2026-10-02",
        "source": SLXX_URL,
        "effective_duration_years": 5.9,
        "weighted_avg_ytm_pct": 6.11,
        "distribution_yield_pct": {"value": 4.5, "as_of": "2026-09-30"},
        "ter_pct": {"value": 0.2, "as_of": None},
        "isin": "IE0005042456",
        "index": "Markit iBoxx GBP Liquid Corporates Large Cap Index",
        "maturity_band": "all maturities",
    },
}


@pytest.fixture
def metadata(monkeypatch):
    store = {}
    monkeypatch.setattr(fund_facts_tools, "get_instrument_meta", lambda ticker: store.get(ticker, {}))
    return store


def test_full_facts_carry_value_date_and_source():
    result = fund_facts_report("SLXX.L", SLXX_META, TODAY)

    assert result["is_fund"] is True
    assert result["facts_recorded"] is True
    assert set(result["facts"]) == set(FACT_FIELDS)
    assert result["missing_fields"] == []
    assert result["stale_fields"] == []
    ytm = result["facts"]["weighted_avg_ytm_pct"]
    assert ytm == {
        "value": 6.11,
        "as_of": "2026-10-02",
        "source": SLXX_URL,
        "note": None,
        "age_days": 3,
        "status": "current",
    }
    # A per-field as_of overrides the object default; the source is still inherited.
    dist = result["facts"]["distribution_yield_pct"]
    assert (dist["as_of"], dist["source"], dist["age_days"]) == ("2026-09-30", SLXX_URL, 5)
    # Static facts have no staleness status.
    assert result["facts"]["isin"]["status"] is None
    assert result["facts"]["maturity_band"]["value"] == "all maturities"


def test_explicit_null_as_of_overrides_the_default():
    ter = fund_facts_report("SLXX.L", SLXX_META, TODAY)["facts"]["ter_pct"]
    assert (ter["value"], ter["as_of"], ter["source"]) == (0.2, None, SLXX_URL)


def test_per_field_note_is_returned_with_the_value():
    meta = {
        "instrumentType": "ETF",
        "fund_facts": {
            "as_of": "2026-10-01",
            "source": SLXX_URL,
            "weighted_avg_ytm_pct": {"value": 2.95, "note": "  Yield to worst "},
            "ter_pct": 0.2,
        },
    }

    facts = fund_facts_report("SLXX.L", meta, TODAY)["facts"]

    assert (facts["weighted_avg_ytm_pct"]["value"], facts["weighted_avg_ytm_pct"]["note"]) == (2.95, "Yield to worst")
    assert facts["ter_pct"]["note"] is None


def test_partial_facts_are_null_never_zero():
    meta = {
        "instrumentType": "ETF",
        "fund_facts": {
            "as_of": "2026-09-01",
            "source": GBPG_URL,
            "maturity_band": "1-10 years",
            "effective_duration_years": None,
            "weighted_avg_ytm_pct": {"value": None, "as_of": "2026-09-01"},
        },
    }

    result = fund_facts_report("GBPG.L", meta, TODAY)

    assert result["facts"]["maturity_band"]["value"] == "1-10 years"
    for field in ("effective_duration_years", "weighted_avg_ytm_pct", "distribution_yield_pct", "ter_pct", "isin"):
        assert result["facts"][field] == {
            "value": None,
            "as_of": None,
            "source": None,
            "note": None,
            "age_days": None,
            "status": None,
        }
    assert set(result["missing_fields"]) == set(FACT_FIELDS) - {"maturity_band"}
    assert 0 not in [fact["value"] for fact in result["facts"].values()]


def test_stale_market_facts_are_flagged_but_still_returned():
    old = (TODAY - dt.timedelta(days=STALE_AFTER_DAYS + 1)).isoformat()
    edge = (TODAY - dt.timedelta(days=STALE_AFTER_DAYS)).isoformat()
    meta = {
        "instrumentType": "ETF",
        "fund_facts": {
            "source": SLXX_URL,
            "effective_duration_years": {"value": 8.17, "as_of": old},
            "weighted_avg_ytm_pct": {"value": 3.1, "as_of": edge},
            "distribution_yield_pct": 2.0,
            "ter_pct": {"value": 0.2, "as_of": "2020-01-01"},
        },
    }

    result = fund_facts_report("GILG.L", meta, TODAY)

    duration = result["facts"]["effective_duration_years"]
    assert (duration["value"], duration["status"], duration["age_days"]) == (8.17, "stale", STALE_AFTER_DAYS + 1)
    assert result["facts"]["weighted_avg_ytm_pct"]["status"] == "current"
    assert result["facts"]["distribution_yield_pct"]["status"] == "undated"
    # TER is not market-driven, so an old date is not flagged.
    assert result["facts"]["ter_pct"]["status"] is None
    assert result["stale_fields"] == ["effective_duration_years"]
    assert "effective_duration_years" in result["note"]


def test_metadata_isin_is_used_when_fund_facts_have_none():
    meta = {"instrumentType": "ETF", "isin": "GB00BMF9LJ05", "fund_facts": {"maturity_band": "1-10 years"}}
    isin = fund_facts_report("GBPG.L", meta, TODAY)["facts"]["isin"]
    assert (isin["value"], isin["source"], isin["as_of"]) == ("GB00BMF9LJ05", "instrument_metadata", None)


def test_placeholder_metadata_isin_is_ignored():
    result = fund_facts_report("X.L", {"instrumentType": "ETF", "isin": "-"}, TODAY)
    assert result["facts"]["isin"]["value"] is None


def test_malformed_values_become_null_with_warnings():
    meta = {
        "instrumentType": "ETF",
        "fund_facts": {
            "effective_duration_years": "6.6",
            "ter_pct": True,
            "isin": 123,
            "weighted_avg_ytm_pct": {"value": 4.0, "as_of": "02/10/2026"},
        },
    }

    result = fund_facts_report("X.L", meta, TODAY)

    for field in ("effective_duration_years", "ter_pct", "isin"):
        assert result["facts"][field]["value"] is None
    ytm = result["facts"]["weighted_avg_ytm_pct"]
    assert (ytm["value"], ytm["as_of"], ytm["status"]) == (4.0, None, "undated")
    assert len(result["warnings"]) == 4


def test_non_object_fund_facts_is_ignored_with_a_warning():
    result = fund_facts_report("X.L", {"instrumentType": "ETF", "fund_facts": [1, 2]}, TODAY)
    assert result["facts_recorded"] is False
    assert result["warnings"] == ["fund_facts is not an object; ignored"]


def test_fund_without_facts_says_so():
    result = fund_facts_report("IGLS.L", {"name": "iShares UK Gilts 0-5yr", "instrumentType": "ETF"}, TODAY)
    assert result["is_fund"] is True
    assert result["facts_recorded"] is False
    assert result["missing_fields"] == list(FACT_FIELDS)
    assert "No fund facts recorded" in result["note"]


def test_non_fund_instrument_returns_null_facts(metadata):
    metadata["VOD.L"] = {"name": "Vodafone Group", "instrumentType": "Equity", "isin": "GB00BH4HKS39"}

    result = get_fund_facts("vod.l")

    assert result["ticker"] == "VOD.L"
    assert result["is_fund"] is False
    assert result["instrument_type"] == "Equity"
    assert "Not recorded as a fund" in result["note"]
    assert result["facts"]["effective_duration_years"]["value"] is None


def test_investment_trust_counts_as_a_fund():
    assert fund_facts_report("X.L", {"instrumentType": "Investment Trust"}, TODAY)["is_fund"] is True


def test_unknown_ticker_is_an_error(metadata):
    with pytest.raises(ToolError, match="no instrument metadata recorded for NOPE.L"):
        get_fund_facts("NOPE.L")


def test_ticker_without_exchange_gets_a_hint(metadata):
    with pytest.raises(ToolError, match="include the exchange suffix"):
        get_fund_facts("SLXX")


def test_blank_ticker_is_an_error(metadata):
    with pytest.raises(ToolError, match="ticker is required"):
        get_fund_facts("  ")


def test_reads_fund_facts_from_the_data_root(tmp_path, monkeypatch):
    """End to end through the real metadata loader, against a fixture instruments folder."""

    from backend.common import instruments

    folder = tmp_path / "instruments" / "L"
    folder.mkdir(parents=True)
    (folder / "SLXX.json").write_text(json.dumps(SLXX_META), encoding="utf-8")
    monkeypatch.setattr(instruments, "_INSTRUMENTS_DIR", tmp_path / "instruments")
    monkeypatch.setattr(instruments, "_s3_location", lambda: None)
    instruments.get_instrument_meta.cache_clear()
    try:
        result = get_fund_facts("SLXX.L")
    finally:
        instruments.get_instrument_meta.cache_clear()

    assert result["facts"]["weighted_avg_ytm_pct"]["value"] == 6.11
    assert result["facts"]["weighted_avg_ytm_pct"]["source"] == SLXX_URL


def test_tool_is_registered():
    names = {tool.name for tool in anyio.run(MCPServer.list_tools, tools.mcp)}
    assert "get_fund_facts" in names
