"""End-to-end check that the MCP server app serves its tools over streamable HTTP.

test_tools.py calls the tool functions directly, so it can't catch the server
failing to import or wire up against the installed ``mcp`` SDK (mcp 2.x
renamed FastMCP to MCPServer, which broke the import outright). This drives
the real ASGI app through the SDK's own client, as the nestfeather chat
backend's MCP client does.
"""

import contextlib

import anyio
import httpx2
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from nestfeather_advanced.mcp_server import tools

EXPECTED_TOOLS = {
    "list_owners",
    "get_portfolio",
    "get_account",
    "get_live_prices",
    "get_instrument",
    "get_transactions",
    "get_cost_basis",
    "summarise_transactions",
    "get_pension_forecast",
    "get_retirement_readiness",
    "get_allocation",
    "get_investment_plan",
    "get_ingest_status",
    "backtest_portfolio",
    "validate_position",
    "list_price_triggers",
    "get_data_freshness",
    "get_data_coverage",
    "get_run_log",
    "list_unmapped_symbols",
    "get_data_quality_report",
    "list_data_files",
    "read_data_file",
    "create_github_issue",
    "add_instrument",
    "create_price_trigger",
    "update_price_trigger",
    "delete_price_trigger",
    "list_watchlist",
    "add_to_watchlist",
    "remove_from_watchlist",
    "get_instrument_fundamentals",
    "get_instrument_valuation",
    "get_instrument_technicals",
    "screen_instruments",
    "screen_portfolio_valuations",
    "screen_portfolio_technicals",
    "screen_risk_adjusted",
    "get_peer_comparison",
    "get_fund_facts",
    "get_fx_history",
    "get_market_rates",
    "get_credit_spreads",
    "get_credit_risk",
    "search_web",
    "fetch_web_page",
}


@contextlib.asynccontextmanager
async def _client_session():
    # A fresh app per session: the streamable-HTTP session manager behind
    # the module-level ``app`` can only be run once per instance.
    app = tools.mcp.streamable_http_app(stateless_http=True)
    async with app.router.lifespan_context(app):
        transport = httpx2.ASGITransport(app=app)
        # Host 127.0.0.1 matches the DNS-rebinding allow-list MCPServer
        # enables for its default localhost host.
        async with httpx2.AsyncClient(transport=transport, base_url="http://127.0.0.1:8001") as http_client:
            async with streamable_http_client("http://127.0.0.1:8001/mcp", http_client=http_client) as (
                read_stream,
                write_stream,
            ):
                async with ClientSession(read_stream, write_stream) as session:
                    await session.initialize()
                    yield session


async def _list_tool_names() -> set:
    async with _client_session() as session:
        result = await session.list_tools()
    return {tool.name for tool in result.tools}


async def _call_tool(name: str, arguments: dict):
    async with _client_session() as session:
        return await session.call_tool(name, arguments)


def test_app_module_exposes_asgi_app():
    from nestfeather_advanced.mcp_server.app import app

    assert callable(app)


def test_app_serves_its_tools_over_streamable_http():
    assert anyio.run(_list_tool_names) == EXPECTED_TOOLS


def test_wrapped_data_error_message_reaches_client(monkeypatch):
    def unknown_owner(owner, pricing_date=None):
        raise FileNotFoundError(f"no such owner {owner}")

    monkeypatch.setattr(tools, "build_owner_portfolio", unknown_owner)
    result = anyio.run(_call_tool, "get_portfolio", {"owner": "bob"})

    assert result.is_error
    text = " ".join(block.text for block in result.content)
    assert "get_portfolio failed (owner='bob', group=None, as_of=None)" in text
    assert "no such owner bob" in text


def test_malformed_date_message_reaches_client():
    result = anyio.run(_call_tool, "get_portfolio", {"owner": "alice", "as_of": "not-a-date"})

    assert result.is_error
    text = " ".join(block.text for block in result.content)
    assert "get_portfolio failed (owner='alice', group=None, as_of='not-a-date')" in text


def test_argument_validation_message_reaches_client():
    result = anyio.run(_call_tool, "get_portfolio", {"owner": "alice", "group": "all"})

    assert result.is_error
    text = " ".join(block.text for block in result.content)
    assert "get_portfolio needs exactly one of owner or group" in text


def test_list_owners_include_groups_round_trips_over_streamable_http(monkeypatch):
    monkeypatch.setattr(tools, "list_portfolios", lambda: [{"owner": "alice", "accounts": []}])
    monkeypatch.setattr(tools, "list_groups", lambda: [{"slug": "all", "name": "All", "members": ["alice"]}])

    default = anyio.run(_call_tool, "list_owners", {})
    grouped = anyio.run(_call_tool, "list_owners", {"include_groups": True})

    assert not default.is_error and not grouped.is_error
    assert default.structured_content == {"result": [{"owner": "alice", "accounts": []}]}
    assert grouped.structured_content == {
        "result": {
            "owners": [{"owner": "alice", "accounts": []}],
            "groups": [{"slug": "all", "name": "All", "members": ["alice"]}],
        }
    }


def test_list_owners_drops_the_loader_internal_account_stem(monkeypatch):
    # nestfeather-advanced#646: list_portfolios() tags each account with _account_stem for the loader.
    stored = [{"owner": "alice", "accounts": [{"account_type": "isa", "_account_stem": "isa", "holdings": []}]}]
    monkeypatch.setattr(tools, "list_portfolios", lambda: stored)
    monkeypatch.setattr(tools, "list_groups", lambda: [])

    default = anyio.run(_call_tool, "list_owners", {})
    grouped = anyio.run(_call_tool, "list_owners", {"include_groups": True})

    expected = [{"owner": "alice", "accounts": [{"account_type": "isa", "holdings": []}]}]
    assert default.structured_content == {"result": expected}
    assert grouped.structured_content == {"result": {"owners": expected, "groups": []}}
    assert stored[0]["accounts"][0]["_account_stem"] == "isa"  # the loader's data is not mutated


def test_unexpected_exception_stays_generic(monkeypatch):
    def bug():
        raise KeyError("secret internal detail")

    monkeypatch.setattr(tools, "list_portfolios", bug)
    result = anyio.run(_call_tool, "list_owners", {})

    assert result.is_error
    text = " ".join(block.text for block in result.content)
    assert "secret internal detail" not in text
    # The generic message, not an empty one, reaches the client (#200).
    assert "Error executing tool list_owners" in text
