"""Snapshot of every MCP tool's name and description, as clients see them in ``list_tools``.

Descriptions are the model's only guide to which tool to call, so a change to one
should show up in review as a diff of ``tool_descriptions.json`` rather than hide in
a docstring. After an intended change, regenerate the snapshot with::

    UPDATE_TOOL_DESCRIPTIONS=1 python -m pytest tests/mcp_server/test_tool_descriptions.py

and commit the updated JSON alongside the code.
"""

import difflib
import inspect
import json
import os
from pathlib import Path

import anyio
import pytest
from mcp.server.mcpserver import MCPServer

from nestfeather_advanced.mcp_server import tools

SNAPSHOT = Path(__file__).with_name("tool_descriptions.json")
UPDATE_ENV = "UPDATE_TOOL_DESCRIPTIONS"


def _current() -> dict:
    # MCPServer.list_tools, not the SwitchableMCPServer override: the snapshot covers
    # every tool, whatever the local admin config switches off.
    listed = anyio.run(MCPServer.list_tools, tools.mcp)
    # cleandoc: Python 3.13 strips docstring indentation at compile time and 3.11/3.12
    # do not, so compare the dedented text to keep the snapshot version-independent.
    return {tool.name: inspect.cleandoc(tool.description or "") for tool in sorted(listed, key=lambda t: t.name)}


def _render(descriptions: dict) -> str:
    # One JSON string per description line, so a review diff shows the changed line only.
    lines = {name: text.splitlines() for name, text in descriptions.items()}
    return json.dumps(lines, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def test_tool_descriptions_match_snapshot():
    actual = _render(_current())
    if os.environ.get(UPDATE_ENV):
        SNAPSHOT.write_text(actual, encoding="utf-8")
        pytest.skip(f"{SNAPSHOT.name} regenerated; review and commit it")

    expected = SNAPSHOT.read_text(encoding="utf-8") if SNAPSHOT.exists() else ""
    if actual != expected:
        diff = "".join(
            difflib.unified_diff(
                expected.splitlines(keepends=True),
                actual.splitlines(keepends=True),
                fromfile=f"{SNAPSHOT.name} (checked in)",
                tofile="list_tools (current)",
            )
        )
        pytest.fail(
            "MCP tool names/descriptions differ from the checked-in snapshot. If the change is intended, "
            f"regenerate it with `{UPDATE_ENV}=1 python -m pytest tests/mcp_server/test_tool_descriptions.py` "
            f"and commit {SNAPSHOT.name}.\n\n{diff}",
            pytrace=False,
        )
