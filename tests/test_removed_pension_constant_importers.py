"""Import smoke tests for modules that consumed the removed
``DEFINED_CONTRIBUTION_ACCOUNT_MARKERS`` constant (#11585, follow-up to #11582).

A removed shared constant would otherwise only surface as an ``ImportError`` at
Lambda cold start or MCP server start, outside the regular test suite.
"""

import importlib
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
REMOVED = "DEFINED_CONTRIBUTION_ACCOUNT_MARKERS"


def test_scheduled_pension_report_job_imports():
    module = importlib.import_module("backend.bots.jobs.pension_report")
    assert callable(getattr(module, "_run_report", None))


def test_pension_shared_modules_do_not_export_removed_constant():
    for name in ("backend.common.pension", "backend.routes.pension", "backend.common.cash_kind"):
        module = importlib.import_module(name)
        assert not hasattr(module, REMOVED), name


def test_nestfeather_advanced_mcp_server_imports():
    # nestfeather_advanced is a private package; runs in the advanced-module tests.
    pytest.importorskip("nestfeather_advanced")
    importlib.import_module("nestfeather_advanced.mcp_server")
