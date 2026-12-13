import anyio
import pytest
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from backend.common import watchlists
from backend.config import config
from nestfeather_advanced.mcp_server import watchlist_tools as wt

KNOWN = {"VOD.L": {"name": "Vodafone"}, "AZN.L": {"name": "AstraZeneca"}}


@pytest.fixture(autouse=True)
def watchlist_store(tmp_path, monkeypatch):
    monkeypatch.setenv("WATCHLISTS_STORAGE_URI", f"file://{tmp_path / 'watchlists'}")
    monkeypatch.delenv("DATA_BUCKET", raising=False)
    monkeypatch.setattr(wt, "get_instrument_meta", lambda ticker: KNOWN.get(ticker, {}))


def _save(user, lists, active="default", revision=0):
    state = watchlists.WatchlistsState(activeId=active, lists=lists)
    watchlists.save_watchlists(user, state, revision)


def _wl(id_, name, symbols):
    return watchlists.NamedWatchlist(id=id_, name=name, symbols=symbols)


def test_tools_are_registered():
    server = MCPServer("t")
    wt.register_watchlist_tools(server)

    names = {t.name for t in anyio.run(server.list_tools)}

    assert names == {"list_watchlist", "add_to_watchlist", "remove_from_watchlist"}


def test_list_is_empty_before_anything_is_saved():
    assert wt.list_watchlist("a@b.c") == {"revision": 0, "active_id": None, "lists": []}


def test_add_creates_the_default_list_and_the_ui_store_sees_it():
    result = wt.add_to_watchlist("A@B.c", "vod.l")

    assert result["status"] == "added"
    assert result["watchlist"] == {"id": "default", "name": "My watchlist", "symbols": ["VOD.L"]}
    # Read back through the backend module the UI route uses; the email is case-insensitive.
    loaded = watchlists.load_watchlists("a@b.c")
    assert loaded["revision"] == 1
    assert loaded["state"]["lists"][0]["symbols"] == ["VOD.L"]
    assert wt.list_watchlist("a@b.c")["lists"][0]["symbols"] == ["VOD.L"]


def test_add_is_idempotent_and_does_not_bump_the_revision():
    wt.add_to_watchlist("a@b.c", "VOD.L")

    again = wt.add_to_watchlist("a@b.c", "vod.l")

    assert again["status"] == "unchanged"
    assert watchlists.load_watchlists("a@b.c")["revision"] == 1


def test_add_rejects_a_ticker_without_instrument_metadata_and_writes_nothing():
    with pytest.raises(ToolError, match="unknown ticker 'NOPE.L'"):
        wt.add_to_watchlist("a@b.c", "nope.l")

    assert watchlists.load_watchlists("a@b.c")["revision"] == 0


def test_add_and_remove_target_the_named_or_active_list():
    _save("a@b.c", [_wl("default", "My watchlist", ["VOD.L"]), _wl("wl-2", "Pharma", [])], active="wl-2")

    wt.add_to_watchlist("a@b.c", "AZN.L")  # active list
    wt.add_to_watchlist("a@b.c", "AZN.L", watchlist="my WATCHLIST")  # by name, any case
    lists = {w["id"]: w["symbols"] for w in wt.list_watchlist("a@b.c")["lists"]}
    assert lists == {"default": ["VOD.L", "AZN.L"], "wl-2": ["AZN.L"]}

    wt.remove_from_watchlist("a@b.c", "azn.l", confirm=True, watchlist="wl-2")
    lists = {w["id"]: w["symbols"] for w in wt.list_watchlist("a@b.c")["lists"]}
    assert lists == {"default": ["VOD.L", "AZN.L"], "wl-2": []}


def test_unknown_watchlist_is_an_error_listing_the_names():
    wt.add_to_watchlist("a@b.c", "VOD.L")

    with pytest.raises(ToolError, match="no watchlist 'Nope'.*'My watchlist'"):
        wt.add_to_watchlist("a@b.c", "AZN.L", watchlist="Nope")
    with pytest.raises(ToolError, match="has not saved any yet"):
        wt.add_to_watchlist("new@b.c", "AZN.L", watchlist="Nope")


def test_remove_refuses_without_confirm_and_keeps_the_symbol():
    wt.add_to_watchlist("a@b.c", "VOD.L")

    for confirm in (False, "yes", 1):
        with pytest.raises(ToolError, match="requires confirm=true"):
            wt.remove_from_watchlist("a@b.c", "VOD.L", confirm=confirm)
    with pytest.raises(ToolError, match="requires confirm=true"):
        wt.remove_from_watchlist("a@b.c", "VOD.L")

    assert wt.list_watchlist("a@b.c")["lists"][0]["symbols"] == ["VOD.L"]


def test_remove_works_for_a_symbol_without_metadata_and_errors_when_absent():
    _save("a@b.c", [_wl("default", "My watchlist", ["GONE.L"])])

    removed = wt.remove_from_watchlist("a@b.c", "gone.l", confirm=True)
    assert removed["status"] == "removed"
    assert removed["watchlist"]["symbols"] == []

    with pytest.raises(ToolError, match="'GONE.L' is not on watchlist"):
        wt.remove_from_watchlist("a@b.c", "GONE.L", confirm=True)


def test_users_are_isolated():
    wt.add_to_watchlist("a@b.c", "VOD.L")

    assert wt.list_watchlist("other@b.c")["lists"] == []


def test_blank_user_or_ticker_is_rejected():
    with pytest.raises(ToolError, match="user is required"):
        wt.list_watchlist(" ")
    with pytest.raises(ToolError, match="ticker is required"):
        wt.add_to_watchlist("a@b.c", " ")


def test_add_retries_when_another_editor_saves_first(monkeypatch):
    wt.add_to_watchlist("a@b.c", "VOD.L")
    real_save = watchlists.save_watchlists
    calls = []

    def racing_save(user, state, base_revision, store=None):
        if not calls:  # another device saves between our read and write
            calls.append(1)
            other = watchlists.WatchlistsState(
                activeId="default", lists=[_wl("default", "My watchlist", ["VOD.L", "X.L"])]
            )
            real_save(user, other, base_revision)
        return real_save(user, state, base_revision, store)

    monkeypatch.setattr(watchlists, "save_watchlists", racing_save)

    wt.add_to_watchlist("a@b.c", "AZN.L")

    assert wt.list_watchlist("a@b.c")["lists"][0]["symbols"] == ["VOD.L", "X.L", "AZN.L"]


def test_add_gives_up_after_repeated_conflicts(monkeypatch):
    def always_conflict(*args, **kwargs):
        raise watchlists.WatchlistsConflict({"revision": 9, "state": None})

    monkeypatch.setattr(watchlists, "save_watchlists", always_conflict)

    with pytest.raises(ToolError, match="changed elsewhere"):
        wt.add_to_watchlist("a@b.c", "VOD.L")


def test_unavailable_store_is_reported(monkeypatch):
    def boom(*args, **kwargs):
        raise watchlists.WatchlistsUnavailable("disk on fire")

    monkeypatch.setattr(watchlists, "load_watchlists", boom)

    with pytest.raises(ToolError, match="unavailable.*disk on fire"):
        wt.list_watchlist("a@b.c")


def test_per_list_symbol_limit_is_enforced():
    _save("a@b.c", [_wl("default", "My watchlist", [f"S{i}" for i in range(watchlists.MAX_SYMBOLS_PER_LIST)])])

    with pytest.raises(ToolError, match="at most 1000"):
        wt.add_to_watchlist("a@b.c", "VOD.L")


def test_writes_are_refused_while_the_watchlist_tab_is_off(monkeypatch):
    monkeypatch.setattr(config.tabs, "watchlist", False, raising=False)

    with pytest.raises(ToolError, match="switched off"):
        wt.add_to_watchlist("a@b.c", "VOD.L")
    with pytest.raises(ToolError, match="switched off"):
        wt.remove_from_watchlist("a@b.c", "VOD.L", confirm=True)
    assert wt.list_watchlist("a@b.c")["lists"] == []


def test_store_rejects_a_stale_active_id():
    # _target relies on this invariant; pin it so a validator change cannot silently break it.
    with pytest.raises(ValueError, match="activeId must name one of the lists"):
        watchlists.WatchlistsState(activeId="gone", lists=[_wl("default", "My watchlist", [])])


def _stale_state():
    # model_construct skips validation, so this holds even if the model later validates on assignment.
    return watchlists.WatchlistsState.model_construct(activeId="gone", lists=[_wl("default", "My watchlist", [])])


def test_target_with_a_stale_active_id_is_a_value_error_not_stopiteration():
    with pytest.raises(ValueError, match="active watchlist 'gone' not found"):
        wt._target(_stale_state(), None)


def test_a_stale_active_id_reaches_the_client_as_a_tool_error(monkeypatch):
    monkeypatch.setattr(wt, "_load", lambda user: (1, _stale_state()))
    with pytest.raises(ToolError, match="active watchlist 'gone' not found"):
        wt.add_to_watchlist("me@example.com", "VOD.L")


def test_unchanged_response_ignores_mutations_made_by_change():
    _save("me@example.com", [_wl("default", "My watchlist", ["VOD.L"])])

    def change(target):
        target.symbols.append("JUNK.L")
        return "unchanged"

    result = wt._edit("me@example.com", None, change)
    assert result["status"] == "unchanged"
    assert result["watchlist"]["symbols"] == ["VOD.L"]
