from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.chat import mcp_tools_client


def test_mcp_http_timeout_allows_slow_tools():
    # httpx2's 5s default read timeout cut get_data_quality_report (~100s) off
    # mid-stream with "SSE stream ended without a response" (#10471).
    assert mcp_tools_client.MCP_HTTP_TIMEOUT.read == 300.0
    assert mcp_tools_client.MCP_HTTP_TIMEOUT.connect == 30.0


@pytest.mark.asyncio
async def test_mcp_session_uses_a_preconfigured_httpx2_client():
    # Pins the mcp 2.x / httpx2 migration (#8131): the long read timeout must be
    # passed via a pre-configured httpx2.AsyncClient (the `http_client` kwarg).
    url = "http://localhost:8001/mcp"
    fake_read_stream = MagicMock(name="read_stream")
    fake_write_stream = MagicMock(name="write_stream")
    fake_session = AsyncMock()

    @asynccontextmanager
    async def fake_streamable_http_client(mcp_server_url, *, http_client):
        assert mcp_server_url == url
        assert http_client is fake_http_client
        yield (fake_read_stream, fake_write_stream)

    fake_http_client = AsyncMock()
    fake_http_client.__aenter__.return_value = fake_http_client

    with (
        patch(
            "backend.chat.mcp_tools_client.httpx2.AsyncClient",
            return_value=fake_http_client,
        ) as mock_async_client_cls,
        patch(
            "backend.chat.mcp_tools_client.streamable_http_client",
            side_effect=fake_streamable_http_client,
        ),
        patch(
            "backend.chat.mcp_tools_client.ClientSession",
            return_value=fake_session,
        ),
    ):
        fake_session.__aenter__.return_value = fake_session
        async with mcp_tools_client.mcp_session(url) as session:
            assert session is fake_session

    mock_async_client_cls.assert_called_once_with(timeout=mcp_tools_client.MCP_HTTP_TIMEOUT)
    fake_session.initialize.assert_awaited_once()
