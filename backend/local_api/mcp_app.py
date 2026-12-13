"""
Local entry-point for nestfeather-advanced's MCP server, used by the local launchers.
Run with:  uvicorn backend.local_api.mcp_app:app --reload

Needs nestfeather-advanced on PYTHONPATH. Only the launchers use it; the AWS Lambda
imports nestfeather-advanced directly.
"""

from backend.local_api.parent_watchdog import start_parent_watchdog

# As in main.py: under `--reload` this module is imported in a worker the
# reloader spawned; exit with the reloader instead of outliving it and holding
# the MCP port (#11522). Started before the slow advanced import below, so a
# reloader killed during startup takes the worker with it too.
start_parent_watchdog()

from nestfeather_advanced.mcp_server.app import app  # noqa: E402

__all__ = ["app"]
