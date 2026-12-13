"""``get_ingest_status`` reads recorded import runs; it never imports anything (#219)."""

import json
from datetime import datetime, timedelta, timezone

import anyio
import pytest
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from backend.common import import_runs
from backend.common.import_runs import RowOutcome, record_import_run
from backend.config import config
from nestfeather_advanced.mcp_server import ingest_tools, tools
from nestfeather_advanced.mcp_server.ingest_tools import get_ingest_status

DAY = datetime(2025, 3, 1, 9, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def bots_storage(monkeypatch, tmp_path):
    """Keep the recorded runs off the checkout's real ``data/bots`` (the conftest does the same)."""
    monkeypatch.setenv("BOTS_STORAGE_URI", f"file://{tmp_path / 'bots'}")


@pytest.fixture
def owners(monkeypatch, tmp_path):
    """Invented owners with directories on disk; auth off, so every owner is readable."""
    root = tmp_path / "accounts"
    for name in ("steve", "lucy"):
        (root / name).mkdir(parents=True)
    monkeypatch.setattr(ingest_tools, "_accounts_root", lambda: root)
    monkeypatch.setattr(ingest_tools, "list_portfolios", lambda: [{"owner": "steve"}, {"owner": "lucy"}])
    monkeypatch.setattr(config, "disable_auth", True)
    monkeypatch.setattr(config, "enforce_owner_access", False, raising=False)
    return root


def _record(owner, *outcomes, provider="hargreaves", source="statement.csv", day=DAY, error=None):
    rows = [RowOutcome(owner=owner, **fields) for fields in outcomes]
    record_import_run(
        provider=provider,
        source_file=source,
        outcomes=rows,
        started_at=day,
        fallback_owner=owner,
        error=error,
    )


ACCEPTED = {"status": "accepted", "account": "isa", "ticker": "PFE"}
REJECTED = {"status": "rejected", "account": "isa", "reason": "missing date", "name": "Mystery Fund"}


def test_clean_run(owners):
    _record("steve", ACCEPTED, ACCEPTED)

    result = get_ingest_status("steve")

    [run] = result["runs"]
    assert (run["status"], run["rows_read"], run["rows_accepted"], run["rows_rejected"]) == ("succeeded", 2, 2, 0)
    assert (run["provider"], run["source_file"], run["accounts"], run["rejects"]) == (
        "hargreaves",
        "statement.csv",
        ["isa"],
        [],
    )
    assert result["owners_checked"] == ["steve"] and result["count"] == len(result["runs"]) == 1
    assert any(note.startswith("Only imports made after") for note in result["notes"])


def test_run_with_rejected_rows_gives_reasons_and_unmapped_symbols(owners):
    _record("steve", ACCEPTED, REJECTED)

    [run] = get_ingest_status("steve")["runs"]

    assert (run["status"], run["rows_read"], run["rows_accepted"], run["rows_rejected"]) == ("partial", 2, 1, 1)
    assert [(r["reason"], r["name"]) for r in run["rejects"]] == [("missing date", "Mystery Fund")]
    assert run["unmapped_symbols"] == ["Mystery Fund"]


def test_failed_run_carries_the_error(owners):
    _record("steve", error="Failed to parse file: CSV missing required columns: amount")

    [run] = get_ingest_status("steve")["runs"]

    assert run["status"] == "failed" and run["rows_read"] == 0
    assert "missing required columns" in run["error"]


def test_nothing_recorded_is_an_empty_result_not_an_error(owners):
    result = get_ingest_status("steve")

    assert (result["count"], result["runs"]) == (0, [])
    assert result["notes"]


def test_filters_by_account_and_source(owners):
    _record("steve", ACCEPTED, source="a.csv")
    _record("steve", {**ACCEPTED, "account": "sipp"}, provider="moneyhub", source="b.csv", day=DAY.replace(day=2))

    assert [r["source_file"] for r in get_ingest_status("steve", account="SIPP")["runs"]] == ["b.csv"]
    assert [r["source_file"] for r in get_ingest_status("steve", source="Hargreaves")["runs"]] == ["a.csv"]
    assert [r["source_file"] for r in get_ingest_status("steve", source="B.CSV")["runs"]] == ["b.csv"]
    assert get_ingest_status("steve", source="nothing")["runs"] == []
    # Whole names only, never a substring (list_import_runs' contract, leonarduk/NestFeather#11799).
    assert get_ingest_status("steve", source="harg")["runs"] == []
    assert get_ingest_status("steve", account="sip")["runs"] == []


def test_accounts_root_comes_from_the_real_backend_helper_without_a_request(monkeypatch, tmp_path):
    """No stand-in for _accounts_root: nestfeather's resolve_accounts_root_from_state reads config (#1005, #1008)."""
    root = tmp_path / "configured"
    (root / "Steve").mkdir(parents=True)
    monkeypatch.setattr(config, "accounts_root", root)
    monkeypatch.setattr(config, "disable_auth", True)
    monkeypatch.setattr(config, "enforce_owner_access", False, raising=False)
    _record("Steve", ACCEPTED, source="real.csv")

    assert ingest_tools._accounts_root() == root.resolve()
    result = get_ingest_status("steve")  # stored spelling found case-insensitively under the real root
    assert [r["source_file"] for r in result["runs"]] == ["real.csv"]
    assert result["owners_checked"] == ["Steve"]


@pytest.mark.parametrize("configured", [True, False])
def test_same_root_as_the_old_route_call_with_an_empty_stub_request(monkeypatch, tmp_path, configured):
    """Parity with what the removed _stub_request path returned (#1005: same root, no behaviour change)."""
    from types import SimpleNamespace

    from backend.routes._accounts import resolve_accounts_root  # the route wrapper, used here only to compare

    root = tmp_path / "configured"
    if configured:
        root.mkdir()
    monkeypatch.setattr(config, "accounts_root", root)
    stub = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace()))

    assert ingest_tools._accounts_root() == resolve_accounts_root(stub)


def test_an_nestfeather_without_the_public_accounts_helper_is_a_tool_error(owners, monkeypatch):
    monkeypatch.setattr(ingest_tools, "resolve_accounts_root_from_state", None)
    with pytest.raises(ToolError, match="no backend.common.accounts_root"):
        get_ingest_status("steve")


def test_newest_first_and_limit_across_owners(owners):
    _record("steve", ACCEPTED, source="old.csv", day=DAY.replace(day=1))
    _record("lucy", ACCEPTED, source="mid.csv", day=DAY.replace(day=2))
    _record("steve", ACCEPTED, source="new.csv", day=DAY.replace(day=3))

    everything = get_ingest_status()
    assert everything["owners_checked"] == ["lucy", "steve"]
    assert [r["source_file"] for r in everything["runs"]] == ["new.csv", "mid.csv", "old.csv"]
    limited = get_ingest_status(limit=2)
    assert [r["source_file"] for r in limited["runs"]] == ["new.csv", "mid.csv"]
    assert limited["count"] == 2  # runs returned, not the 3 that matched


def test_newest_first_orders_by_instant_not_by_offset_text(owners):
    """+01:00 text sorts after +00:00 text, but 10:00+01:00 is the earlier instant."""
    plus_one = timezone(timedelta(hours=1))
    _record("steve", ACCEPTED, source="earlier.csv", day=datetime(2025, 3, 1, 10, 0, tzinfo=plus_one))
    _record("steve", ACCEPTED, source="later.csv", day=datetime(2025, 3, 1, 9, 30, tzinfo=timezone.utc))

    assert [r["source_file"] for r in get_ingest_status("steve")["runs"]] == ["later.csv", "earlier.csv"]
    assert [r["source_file"] for r in get_ingest_status("steve", limit=1)["runs"]] == ["later.csv"]


def test_filters_are_pushed_down_to_list_import_runs(owners, monkeypatch):
    """The tool passes account/source/limit to the backend query; it does not filter afterwards."""
    _record("steve", ACCEPTED, source="a.csv")
    calls = []
    real = ingest_tools.list_import_runs

    def spy(owner, **kwargs):
        calls.append((owner, kwargs))
        return real(owner)  # unfiltered: a run the filters would exclude must still come back

    monkeypatch.setattr(ingest_tools, "list_import_runs", spy)

    result = get_ingest_status("steve", account="nope", source="nothing", limit=3)

    assert calls == [("steve", {"account": "nope", "source": "nothing", "limit": 3})]
    assert [r["source_file"] for r in result["runs"]] == ["a.csv"]


def test_owner_name_is_matched_to_its_stored_spelling(owners):
    _record("steve", ACCEPTED)

    result = get_ingest_status(" STEVE ")

    assert result["owners_checked"] == ["steve"] and len(result["runs"]) == 1


@pytest.mark.parametrize("limit", [0, 51, -1, True, "5", 2.5])
def test_bad_limit(owners, limit):
    with pytest.raises(ToolError, match="limit must be"):
        get_ingest_status("steve", limit=limit)


def test_unknown_owner(owners):
    with pytest.raises(ToolError, match="not found"):
        get_ingest_status("nobody")


def test_unreadable_owner_is_refused_and_counted_when_listing_all(owners, monkeypatch):
    from backend.common.errors import PermissionDeniedError

    def deny_lucy(identity, owner, root=None):
        if owner == "lucy":
            raise PermissionDeniedError("no access")

    monkeypatch.setattr(ingest_tools, "ensure_owner_access", deny_lucy)
    _record("steve", ACCEPTED)
    _record("lucy", ACCEPTED, source="private.csv")

    everything = get_ingest_status()
    assert everything["owners_checked"] == ["steve"] and everything["owners_not_authorised"] == 1
    assert "private.csv" not in json.dumps(everything)
    with pytest.raises(ToolError, match="no access"):
        get_ingest_status("lucy")


def test_unexpected_access_check_error_is_counted_not_fatal_when_listing_all(owners, monkeypatch, caplog):
    def broken_for_lucy(identity, owner, root=None):
        if owner == "lucy":
            raise RuntimeError("authz backend misconfigured")

    monkeypatch.setattr(ingest_tools, "ensure_owner_access", broken_for_lucy)
    _record("steve", ACCEPTED)
    _record("lucy", ACCEPTED, source="private.csv")

    everything = get_ingest_status()

    assert everything["owners_checked"] == ["steve"]
    assert (everything["owners_not_authorised"], everything["owners_errored"]) == (0, 1)
    assert [r["owner"] for r in everything["runs"]] == ["steve"]
    assert any("incomplete" in note for note in everything["notes"])
    assert "lucy" not in json.dumps(everything)
    assert "access check failed" in caplog.text and "RuntimeError" in caplog.text
    with pytest.raises(ToolError, match="misconfigured"):
        get_ingest_status("lucy")


def test_identity_failure_is_one_error_not_one_per_owner(owners, monkeypatch, caplog):
    def no_identity():
        raise ValueError("no usable identity")

    monkeypatch.setattr(ingest_tools, "request_identity", no_identity)

    with pytest.raises(ToolError, match="no usable identity"):
        get_ingest_status()
    assert "access check failed" not in caplog.text


def test_clean_listing_reports_no_errored_owners(owners):
    result = get_ingest_status()

    assert result["owners_errored"] == 0
    assert not any("incomplete" in note for note in result["notes"])


def test_import_error_inside_the_module_is_not_mistaken_for_an_old_backend():
    import importlib
    import sys

    real = sys.modules.pop("backend.common.import_runs")

    class Broken:
        def find_spec(self, name, path=None, target=None):
            if name == "backend.common.import_runs":
                raise ModuleNotFoundError("No module named 'some_dependency'", name="some_dependency")

    sys.meta_path.insert(0, Broken())
    try:
        with pytest.raises(ModuleNotFoundError, match="some_dependency"):
            importlib.reload(ingest_tools)
    finally:
        sys.meta_path.pop(0)
        sys.modules["backend.common.import_runs"] = real
        importlib.reload(ingest_tools)


def test_older_backend_is_a_tool_error(monkeypatch):
    monkeypatch.setattr(ingest_tools, "list_import_runs", None)

    with pytest.raises(ToolError, match="records no import runs"):
        get_ingest_status("steve")


def test_it_only_reads_recorded_runs(owners, monkeypatch):
    """No import is run and nothing is written: the store is byte-for-byte unchanged."""
    _record("steve", ACCEPTED)
    path = import_runs._storage("steve")
    before = path.load()

    def forbidden(*args, **kwargs):
        raise AssertionError("get_ingest_status must not import or write")

    monkeypatch.setattr(import_runs, "record_import_run", forbidden)
    monkeypatch.setattr("backend.importers.parse", forbidden)
    get_ingest_status("steve")
    get_ingest_status()

    assert path.load() == before


def test_registered_in_the_portfolio_toolset():
    listed = {tool.name: tool for tool in anyio.run(MCPServer.list_tools, tools.mcp)}

    assert "get_ingest_status" in listed
    assert "never re-runs an import" in " ".join(listed["get_ingest_status"].description.split())
