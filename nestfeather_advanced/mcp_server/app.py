from __future__ import annotations

from nestfeather_advanced.mcp_server.tools import mcp

# Stateless Streamable HTTP transport: no session/SSE state to keep across
# requests, so this ASGI app runs unchanged under `uvicorn` locally and
# as the desktop app's local sidecar. Local runs are unauthenticated by design.
app = mcp.streamable_http_app(stateless_http=True)
