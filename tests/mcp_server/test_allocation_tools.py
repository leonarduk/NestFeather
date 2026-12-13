"""Tests for the get_allocation MCP tool (#405); the portfolio builders are mocked."""

import anyio
import pytest
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from nestfeather_advanced.mcp_server import allocation_tools, tools
from nestfeather_advanced.mcp_server.allocation_tools import get_allocation


def _holding(ticker, value, *, asset_class=None, sector=None, region=None, currency="GBP", instrument_type=None):
    return {
        "ticker": ticker,
        "market_value_gbp": value,
        "asset_class": asset_class,
        "sector": sector,
        "region": region,
        "currency": currency,
        "instrument_type": instrument_type,
    }


def _isa():
    holdings = [
        _holding("VWRL.L", 1000.10, asset_class="equity", sector="Multi-sector", region="Ireland", currency="GBX"),
        _holding("AAPL.N", 500.05, asset_class="equity", sector="Technology", region="United States", currency="USD"),
        _holding("CASH.GBP", 250.25, sector="Cash", instrument_type="Cash"),
    ]
    return {
        "account_type": "ISA",
        "value_estimate_gbp": sum(h["market_value_gbp"] for h in holdings),
        "holdings": holdings,
    }


def _sipp():
    holdings = [
        _holding("IGLT.L", 333.33, asset_class="bond", sector="Fixed Income", region="Ireland"),
        _holding("MYST.L", 0.01),  # no classification at all
        _holding("ODD.L", None, asset_class="equity"),  # unpriced: counts as 0, like get_portfolio
    ]
    return {"account_type": "SIPP", "value_estimate_gbp": 333.34, "holdings": holdings}


def _owner_portfolio(owner):
    accounts = [_isa(), _sipp()]
    return {
        "owner": owner,
        "as_of": "2026-10-02",
        "accounts": accounts,
        "total_value_estimate_gbp": sum(a["value_estimate_gbp"] for a in accounts),
    }


@pytest.fixture
def owner_portfolio(monkeypatch):
    calls = []

    def fake(owner, pricing_date=None):
        calls.append((owner, pricing_date))
        if owner != "steve":
            raise FileNotFoundError(f"No plot for owner '{owner}'")
        return _owner_portfolio(owner)

    monkeypatch.setattr(allocation_tools, "build_owner_portfolio", fake)
    monkeypatch.setattr(allocation_tools, "build_group_portfolio", _not_called)
    return calls


def _not_called(*args, **kwargs):
    raise AssertionError("unexpected portfolio build")


def _buckets(view, dimension):
    return {row[dimension]: row for row in view["allocation"][dimension]}


def test_asset_class_buckets_reconcile_to_portfolio_total(owner_portfolio):
    result = get_allocation(owner="steve", by=["asset_class"])

    expected_total = round(_owner_portfolio("steve")["total_value_estimate_gbp"], 2)
    assert result["total_value_gbp"] == expected_total
    rows = result["combined"]["allocation"]["asset_class"]
    assert round(sum(r["value_gbp"] for r in rows), 2) == expected_total
    assert set(result["combined"]["allocation"]) == {"asset_class"}
    assert result["by"] == ["asset_class"]


def test_every_dimension_reconciles_combined_and_per_account(owner_portfolio):
    result = get_allocation(owner="steve")

    assert result["by"] == ["asset_class", "sector", "region", "currency"]
    views = [result["combined"], *result["accounts"]]
    for view in views:
        for rows in view["allocation"].values():
            assert round(sum(r["value_gbp"] for r in rows), 2) == view["value_gbp"]
    assert round(sum(a["value_gbp"] for a in result["accounts"]), 2) == result["total_value_gbp"]


def test_per_account_and_combined_views(owner_portfolio):
    result = get_allocation(owner="steve", by=["asset_class"])

    assert [a["account_type"] for a in result["accounts"]] == ["ISA", "SIPP"]
    isa, sipp = result["accounts"]
    assert isa["value_gbp"] == 1750.40
    assert sipp["value_gbp"] == 333.34
    assert _buckets(isa, "asset_class")["Equity"]["value_gbp"] == 1500.15
    assert _buckets(sipp, "asset_class")["Bond"]["value_gbp"] == 333.33
    combined = _buckets(result["combined"], "asset_class")
    assert combined["Equity"]["value_gbp"] == 1500.15
    assert combined["Equity"]["holdings"] == 3  # includes the unpriced SIPP equity
    assert combined["Equity"]["weight_pct"] == round(1500.15 / 2083.74 * 100, 2)
    rows = result["combined"]["allocation"]["asset_class"]
    assert [r["value_gbp"] for r in rows] == sorted((r["value_gbp"] for r in rows), reverse=True)


def test_cash_is_its_own_bucket(owner_portfolio):
    result = get_allocation(owner="steve")

    combined = result["combined"]
    assert _buckets(combined, "asset_class")["Cash"]["value_gbp"] == 250.25
    assert _buckets(combined, "sector")["Cash"]["value_gbp"] == 250.25
    assert _buckets(combined, "region")["Cash"]["value_gbp"] == 250.25
    # By currency, cash counts under its own currency; GBX (pence) is sterling.
    assert _buckets(combined, "currency")["GBP"]["value_gbp"] == round(1000.10 + 250.25 + 333.33 + 0.01, 2)
    assert _buckets(combined, "currency")["USD"]["value_gbp"] == 500.05


def test_unclassified_holdings_are_unknown(owner_portfolio):
    result = get_allocation(owner="steve", accounts=["sipp"])

    for dimension in ("asset_class", "sector", "region"):
        assert _buckets(result["combined"], dimension)["Unknown"]["value_gbp"] == 0.01


def test_region_basis_is_domicile(owner_portfolio):
    result = get_allocation(owner="steve", by=["region"])

    assert result["region_basis"] == "domicile"
    assert result["currency_basis"] == "listing"
    assert _buckets(result["combined"], "region")["Ireland"]["value_gbp"] == 1333.43


def test_accounts_filter_limits_the_view(owner_portfolio):
    result = get_allocation(owner="steve", accounts=["isa"], by=["asset_class"])

    assert [a["account_type"] for a in result["accounts"]] == ["ISA"]
    assert result["total_value_gbp"] == 1750.40


def test_unknown_account_type_is_an_error(owner_portfolio):
    with pytest.raises(ToolError, match="LISA|lisa"):
        get_allocation(owner="steve", accounts=["LISA"])


def test_unknown_owner_is_a_tool_error(owner_portfolio):
    with pytest.raises(ToolError, match="nobody"):
        get_allocation(owner="nobody")


def test_as_of_is_passed_to_the_builder(owner_portfolio):
    get_allocation(owner="steve", as_of="2026-09-30")

    assert str(owner_portfolio[-1][1]) == "2026-09-30"


@pytest.mark.parametrize(
    "kwargs",
    [{}, {"owner": "steve", "group": "family"}, {"owner": "  ", "group": ""}],
)
def test_needs_exactly_one_of_owner_or_group(owner_portfolio, kwargs):
    with pytest.raises(ToolError, match="exactly one of owner or group"):
        get_allocation(**kwargs)


@pytest.mark.parametrize("by", [["geography"], [], "sector"])
def test_bad_by_is_an_error(owner_portfolio, by):
    with pytest.raises(ToolError, match="by"):
        get_allocation(owner="steve", by=by)


def test_group_tags_accounts_with_owner(monkeypatch):
    def fake_group(slug, pricing_date=None):
        isa, sipp = _isa(), _sipp()
        isa["owner"], sipp["owner"] = "steve", "lucy"
        return {"slug": slug, "as_of": "2026-10-02", "accounts": [isa, sipp], "total_value_estimate_gbp": 2083.74}

    monkeypatch.setattr(allocation_tools, "build_group_portfolio", fake_group)
    monkeypatch.setattr(allocation_tools, "build_owner_portfolio", _not_called)

    result = get_allocation(group="family", by=["sector"])

    assert result["group"] == "family"
    assert "owner" not in result
    assert [(a["owner"], a["account_type"]) for a in result["accounts"]] == [("steve", "ISA"), ("lucy", "SIPP")]
    assert result["total_value_gbp"] == 2083.74


def test_unknown_group_is_a_tool_error(monkeypatch):
    def fake_group(slug, pricing_date=None):
        raise ValueError(f"Unknown group slug: {slug!r}")

    monkeypatch.setattr(allocation_tools, "build_group_portfolio", fake_group)
    with pytest.raises(ToolError, match="Unknown group slug"):
        get_allocation(group="nope")


def test_penny_rounding_keeps_buckets_summing_to_total(monkeypatch):
    # Three thirds of a penny-odd total: naive rounding of each bucket would drift.
    holdings = [_holding(f"T{i}.L", 1 / 3, sector=f"S{i}") for i in range(3)]
    portfolio = {"owner": "steve", "as_of": "2026-10-02", "accounts": [{"account_type": "ISA", "holdings": holdings}]}
    monkeypatch.setattr(allocation_tools, "build_owner_portfolio", lambda owner, pricing_date=None: portfolio)

    result = get_allocation(owner="steve", by=["sector"])

    rows = result["combined"]["allocation"]["sector"]
    assert result["total_value_gbp"] == 1.0
    assert round(sum(r["value_gbp"] for r in rows), 2) == 1.0
    assert sorted(r["value_gbp"] for r in rows) == [0.33, 0.33, 0.34]


def test_registered_on_the_server():
    names = {tool.name for tool in anyio.run(MCPServer.list_tools, tools.mcp)}

    assert "get_allocation" in names
