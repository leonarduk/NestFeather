import anyio
import httpx2
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from nestfeather_advanced.mcp_server import price_trigger_tools as ptt

WRITE_TOOLS = {"create_price_trigger", "update_price_trigger", "delete_price_trigger"}


@pytest.fixture(autouse=True)
def trigger_store(tmp_path, monkeypatch):
    monkeypatch.setenv("PRICE_TRIGGERS_URI", f"file://{tmp_path / 'triggers.json'}")
    monkeypatch.delenv("DATA_BUCKET", raising=False)


async def _tool_names(server):
    return {t.name for t in await server.list_tools()}


def test_all_four_tools_are_registered():
    server = MCPServer("t")

    ptt.register_price_trigger_tools(server)

    assert anyio.run(_tool_names, server) == {"list_price_triggers"} | WRITE_TOOLS


def test_price_trigger_lifecycle():
    created = ptt.create_price_trigger("demo", "vod.l", "above", 1.5, mode="continuous", note="trim")
    assert created["ticker"] == "VOD.L"
    assert created["mode"] == "continuous"

    assert ptt.list_price_triggers("demo") == [created]
    assert ptt.list_price_triggers("demo", ticker="AZN.L") == []
    assert ptt.list_price_triggers("someone-else") == []

    updated = ptt.update_price_trigger("demo", created["id"], price=2.0, enabled=False)
    assert (updated["price"], updated["enabled"], updated["note"]) == (2.0, False, "trim")

    cleared = ptt.update_price_trigger("demo", created["id"], note="")
    assert cleared["note"] is None

    deleted = ptt.delete_price_trigger("demo", created["id"], confirm=True)
    assert deleted["status"] == "deleted"
    assert deleted["trigger"]["id"] == created["id"]
    assert ptt.list_price_triggers("demo") == []


def test_delete_refuses_without_confirm_and_keeps_the_trigger():
    created = ptt.create_price_trigger("demo", "VOD.L", "above", 1.0)

    with pytest.raises(ToolError, match="requires confirm=true"):
        ptt.delete_price_trigger("demo", created["id"])
    with pytest.raises(ToolError, match="requires confirm=true"):
        ptt.delete_price_trigger("demo", created["id"], confirm="yes")

    assert ptt.list_price_triggers("demo") == [created]


def test_update_can_rearm_a_spent_once_trigger():
    created = ptt.create_price_trigger("demo", "VOD.L", "above", 1.0)
    ptt.price_triggers.evaluate({"VOD.L": 2.0})
    assert ptt.list_price_triggers("demo")[0]["enabled"] is False

    revived = ptt.update_price_trigger("demo", created["id"], enabled=True)

    assert revived["enabled"] is True
    assert len(ptt.price_triggers.evaluate({"VOD.L": 2.0})) == 1


def test_errors_are_tool_errors_with_a_readable_message():
    with pytest.raises(ToolError, match=r"create_price_trigger failed: condition must be one of"):
        ptt.create_price_trigger("demo", "VOD.L", "sideways", 1.0)
    with pytest.raises(ToolError, match=r"update_price_trigger failed: .*not found"):
        ptt.update_price_trigger("demo", "nope", price=1.0)
    created = ptt.create_price_trigger("demo", "VOD.L", "above", 1.0)
    with pytest.raises(ToolError, match=r"update_price_trigger failed: no fields to update"):
        ptt.update_price_trigger("demo", created["id"])
    with pytest.raises(ToolError, match=r"delete_price_trigger failed: .*not found"):
        ptt.delete_price_trigger("demo", "nope", confirm=True)


def test_error_message_reaches_a_real_client():
    """Over the real transport only a ToolError's message reaches the client."""
    server = MCPServer("t")
    ptt.register_price_trigger_tools(server)
    app = server.streamable_http_app(stateless_http=True)

    async def scenario():
        async with app.router.lifespan_context(app):
            transport = httpx2.ASGITransport(app=app)
            async with httpx2.AsyncClient(transport=transport, base_url="http://127.0.0.1:8001") as http:
                async with streamable_http_client("http://127.0.0.1:8001/mcp", http_client=http) as (r, w):
                    async with ClientSession(r, w) as session:
                        await session.initialize()
                        return await session.call_tool(
                            "create_price_trigger",
                            {"user": "demo", "ticker": "VOD.L", "condition": "sideways", "price": 1},
                        )

    result = anyio.run(scenario)

    assert result.is_error is True
    assert "condition must be one of" in result.content[0].text
