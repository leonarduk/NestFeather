import os

import anyio
import pytest
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from backend import config_module
from nestfeather_advanced.mcp_server import tool_switches as ts
from nestfeather_advanced.mcp_server import tools


@pytest.fixture
def switches(monkeypatch):
    """Set the admin config's mcp_tools map without touching config.yaml."""
    monkeypatch.setattr(ts, "_refresh_config", lambda: None)

    def set_switches(value):
        monkeypatch.setattr(config_module.config, "mcp_tools", value, raising=False)

    return set_switches


def _server():
    server = ts.SwitchableMCPServer("t")

    @server.tool()
    def alpha() -> str:
        return "a"

    @server.tool()
    def beta() -> str:
        return "b"

    return server


async def _names(server):
    return {tool.name for tool in await server.list_tools()}


@pytest.mark.parametrize("value", [None, {}, "not-a-map"])
def test_every_tool_is_on_by_default(switches, value):
    switches(value)

    assert ts.tool_enabled("alpha") is True
    assert anyio.run(_names, _server()) == {"alpha", "beta"}


def test_switched_off_tool_is_hidden_and_refused(switches):
    switches({"beta": False, "alpha": True})
    server = _server()

    assert anyio.run(_names, server) == {"alpha"}
    with pytest.raises(ToolError, match="beta is switched off in the admin config"):
        anyio.run(server.call_tool, "beta", {})


def test_enabled_tool_still_runs(switches):
    switches({"beta": False})

    result = anyio.run(_server().call_tool, "alpha", {})

    assert "a" in str(result)


def test_config_is_reloaded_when_config_yaml_changes(tmp_path, monkeypatch):
    path = tmp_path / "config.yaml"
    path.write_text("x: 1\n")
    reloads = []
    monkeypatch.setattr(config_module, "_project_config_path", lambda: path)
    monkeypatch.setattr(config_module, "reload_config", lambda: reloads.append(1))
    monkeypatch.setattr(ts, "_seen_mtime", None)

    ts._refresh_config()  # first sight only records the mtime
    ts._refresh_config()
    assert reloads == []

    mtime = path.stat().st_mtime + 5
    os.utime(path, (mtime, mtime))
    ts._refresh_config()
    ts._refresh_config()
    assert reloads == [1]


def test_bad_reload_keeps_serving(tmp_path, monkeypatch):
    path = tmp_path / "config.yaml"
    path.write_text("x: 1\n")

    def broken():
        raise ValueError("bad yaml")

    monkeypatch.setattr(config_module, "_project_config_path", lambda: path)
    monkeypatch.setattr(config_module, "reload_config", broken)
    monkeypatch.setattr(ts, "_seen_mtime", 0.0)

    ts._refresh_config()  # must not raise


# --- Legacy names of tools merged in #249 -----------------------------------


@pytest.fixture
def fresh_warnings(monkeypatch):
    monkeypatch.setattr(ts, "_warned_legacy_keys", set())


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("get_group_portfolio", "get_portfolio"),
        ("list_owner_groups", "list_owners"),
        ("get_instrument_metadata", "get_instrument"),
        ("get_instrument_timeseries", "get_instrument"),
    ],
)
def test_legacy_key_switches_off_the_merged_tool(switches, fresh_warnings, old, new):
    switches({old: False})

    assert ts.tool_enabled(new) is False
    assert old not in ts.tool_switches()


def test_legacy_key_true_leaves_merged_tool_on(switches, fresh_warnings):
    switches({"get_group_portfolio": True})

    assert ts.tool_switches() == {"get_portfolio": True}


@pytest.mark.parametrize(
    ("tool", "config", "expected"),
    [
        ("get_portfolio", {"get_portfolio": True, "get_group_portfolio": False}, True),
        ("get_portfolio", {"get_portfolio": False, "get_group_portfolio": True}, False),
        (
            "get_instrument",
            {"get_instrument": True, "get_instrument_metadata": False, "get_instrument_timeseries": False},
            True,
        ),
    ],
)
def test_new_key_wins_over_legacy_keys(switches, fresh_warnings, tool, config, expected):
    switches(config)

    assert ts.tool_enabled(tool) is expected


@pytest.mark.parametrize(
    "config",
    [
        {"get_instrument_metadata": False, "get_instrument_timeseries": True},
        {"get_instrument_metadata": True, "get_instrument_timeseries": False},
    ],
)
def test_disagreeing_legacy_keys_switch_the_merged_tool_off(switches, fresh_warnings, config):
    # Conservative: never re-enable a capability an admin switched off.
    switches(config)

    assert ts.tool_enabled("get_instrument") is False


def test_both_legacy_keys_true_leave_merged_tool_on(switches, fresh_warnings):
    switches({"get_instrument_metadata": True, "get_instrument_timeseries": True})

    assert ts.tool_enabled("get_instrument") is True


def test_unrelated_switches_pass_through(switches, fresh_warnings):
    switches({"delete_price_trigger": False, "list_owner_groups": False})

    assert ts.tool_switches() == {"delete_price_trigger": False, "list_owners": False}


def test_legacy_key_warns_once_per_key(switches, fresh_warnings, caplog):
    switches({"get_instrument_metadata": False, "get_portfolio": True, "get_group_portfolio": False})

    with caplog.at_level("WARNING", logger=ts.__name__):
        for _ in range(3):
            ts.tool_switches()

    messages = [record.getMessage() for record in caplog.records]
    assert len(messages) == 2
    assert any("'get_instrument_metadata' is deprecated" in m and "applied to 'get_instrument'" in m for m in messages)
    assert any("'get_group_portfolio' is deprecated" in m and "ignored because 'get_portfolio'" in m for m in messages)


def test_legacy_switch_hides_and_refuses_merged_tool_on_server(switches, fresh_warnings):
    switches({"list_owner_groups": False})
    server = ts.SwitchableMCPServer("t")

    @server.tool()
    def list_owners() -> str:
        return "owners"

    @server.tool()
    def get_portfolio() -> str:
        return "p"

    assert anyio.run(_names, server) == {"get_portfolio"}
    with pytest.raises(ToolError, match="list_owners is switched off"):
        anyio.run(server.call_tool, "list_owners", {})


# --- Toolsets (#250) ---------------------------------------------------------


@pytest.fixture
def toolsets(monkeypatch):
    """Set the admin config's mcp_toolsets map (absent until nestfeather's parser knows it)."""
    monkeypatch.setattr(ts, "_refresh_config", lambda: None)
    monkeypatch.setattr(ts, "_warned_toolset_keys", set())

    def set_toolsets(value):
        monkeypatch.setattr(config_module.config, "mcp_toolsets", value, raising=False)

    return set_toolsets


def _registered_tool_names():
    # MCPServer.list_tools, not the switchable override: every registered tool, whatever
    # the local admin config switches off.
    return {tool.name for tool in anyio.run(MCPServer.list_tools, tools.mcp)}


def _toolset_server():
    """A server with one tool from each of two toolsets, named like the real tools."""
    server = ts.SwitchableMCPServer("t")

    @server.tool()
    def list_owners() -> str:
        return "owners"

    @server.tool()
    def get_portfolio() -> str:
        return "p"

    @server.tool()
    def delete_price_trigger() -> str:
        return "deleted"

    return server


def test_every_registered_tool_belongs_to_exactly_one_toolset():
    registered = _registered_tool_names()
    listed = [tool for names in ts.TOOLSETS.values() for tool in names]

    missing = sorted(registered - set(listed))
    assert not missing, (
        f"MCP tool(s) {missing} are registered but belong to no toolset. Add each one to exactly one "
        "toolset in TOOLSETS in nestfeather_advanced/mcp_server/tool_switches.py (and to the toolset table "
        "in nestfeather_advanced/mcp_server/README.md)."
    )
    duplicated = sorted({tool for tool in listed if listed.count(tool) > 1})
    assert not duplicated, f"MCP tool(s) {duplicated} are in more than one toolset in TOOLSETS; keep each in one."
    stale = sorted(set(listed) - registered)
    assert not stale, f"TOOLSETS in tool_switches.py names tool(s) {stale} that are not registered; remove them."


def test_legacy_names_map_to_tools_with_a_toolset():
    assert set(ts.LEGACY_TOOL_NAMES.values()) <= set(ts.TOOLSET_OF)


@pytest.mark.parametrize("value", [None, {}, {"portfolio": True}])
def test_toolsets_are_on_by_default(switches, toolsets, value):
    switches(None)
    toolsets(value)

    assert anyio.run(_names, _toolset_server()) == {"list_owners", "get_portfolio", "delete_price_trigger"}


def test_toolsets_are_on_when_config_has_no_attribute(switches, monkeypatch):
    # Today's nestfeather config parser drops mcp_toolsets, so the attribute is absent.
    switches(None)
    monkeypatch.delattr(config_module.config, "mcp_toolsets", raising=False)

    assert ts.toolset_switches() == {}
    assert ts.tool_enabled("get_portfolio") is True


def test_toolset_off_hides_and_refuses_all_its_tools(switches, toolsets):
    switches(None)
    toolsets({"portfolio": False})
    server = _toolset_server()

    assert anyio.run(_names, server) == {"delete_price_trigger"}
    for name in ("list_owners", "get_portfolio"):
        assert ts.tool_enabled(name) is False
        with pytest.raises(ToolError, match=f"{name} is switched off in the admin config .*toolset 'portfolio'"):
            anyio.run(server.call_tool, name, {})
    assert "deleted" in str(anyio.run(server.call_tool, "delete_price_trigger", {}))


def test_tool_false_wins_inside_an_enabled_toolset(switches, toolsets):
    switches({"get_portfolio": False})
    toolsets({"portfolio": True})
    server = _toolset_server()

    assert anyio.run(_names, server) == {"list_owners", "delete_price_trigger"}
    with pytest.raises(ToolError, match=r"get_portfolio is switched off in the admin config \(MCP tools\)"):
        anyio.run(server.call_tool, "get_portfolio", {})


def test_tool_true_does_not_override_a_disabled_toolset(switches, toolsets):
    switches({"get_portfolio": True, "list_owners": True})
    toolsets({"portfolio": False})

    assert anyio.run(_names, _toolset_server()) == {"delete_price_trigger"}
    assert ts.tool_enabled("get_portfolio") is False


def test_legacy_key_true_does_not_override_a_disabled_toolset(switches, toolsets, fresh_warnings):
    switches({"get_group_portfolio": True})
    toolsets({"portfolio": False})

    assert ts.tool_enabled("get_portfolio") is False


def test_legacy_key_false_still_applies_inside_an_enabled_toolset(switches, toolsets, fresh_warnings):
    switches({"list_owner_groups": False})
    toolsets({"portfolio": True})

    assert anyio.run(_names, _toolset_server()) == {"get_portfolio", "delete_price_trigger"}


def test_unknown_toolset_is_ignored_with_one_warning(switches, toolsets, caplog):
    switches(None)
    toolsets({"fundamentalz": False, "triggers": False})

    with caplog.at_level("WARNING", logger=ts.__name__):
        for _ in range(3):
            assert ts.toolset_switches() == {"triggers": False}

    messages = [record.getMessage() for record in caplog.records]
    assert len(messages) == 1
    assert "unknown toolset 'fundamentalz'" in messages[0]
    assert anyio.run(_names, _toolset_server()) == {"list_owners", "get_portfolio"}


@pytest.mark.parametrize("value", ["portfolio", ["portfolio"], {"portfolio": "false"}, {"portfolio": None}])
def test_malformed_toolset_config_is_ignored(switches, toolsets, caplog, value):
    # Raw values, as they would arrive if the nestfeather parser passed the key through unvalidated.
    switches(None)
    toolsets(value)

    with caplog.at_level("WARNING", logger=ts.__name__):
        assert ts.toolset_switches() == {}
    assert caplog.records
    assert ts.tool_enabled("get_portfolio") is True


def test_toolset_names_are_stripped(switches, toolsets):
    switches(None)
    toolsets({" admin ": False})

    assert ts.toolset_switches() == {"admin": False}


def test_toolset_change_is_picked_up_on_config_reload(tmp_path, monkeypatch):
    # The mtime check reloads the whole config, so mcp_toolsets is refreshed with mcp_tools.
    path = tmp_path / "config.yaml"
    path.write_text("x: 1\n")

    def reload():
        config_module.config.mcp_toolsets = {"triggers": False}

    monkeypatch.setattr(config_module.config, "mcp_tools", {}, raising=False)
    monkeypatch.setattr(config_module.config, "mcp_toolsets", {}, raising=False)
    monkeypatch.setattr(ts, "_warned_toolset_keys", set())
    monkeypatch.setattr(config_module, "_project_config_path", lambda: path)
    monkeypatch.setattr(config_module, "reload_config", reload)
    monkeypatch.setattr(ts, "_seen_mtime", path.stat().st_mtime)
    server = _toolset_server()

    assert anyio.run(_names, server) == {"list_owners", "get_portfolio", "delete_price_trigger"}

    mtime = path.stat().st_mtime + 5
    os.utime(path, (mtime, mtime))

    assert anyio.run(_names, server) == {"list_owners", "get_portfolio"}
    with pytest.raises(ToolError, match="toolset 'triggers'"):
        anyio.run(server.call_tool, "delete_price_trigger", {})


def test_configuration_check_marks_listed_tool_and_keeps_existing_meta(switches):
    switches({})
    server = _server()

    @server.tool(meta={"origin": "test"})
    def gamma() -> str:
        return "g"

    server.add_configuration_check("alpha", lambda: "alpha needs a key")
    server.add_configuration_check("beta", lambda: None)
    server.add_configuration_check("gamma", lambda: "gamma needs a key")

    listed = {tool.name: tool for tool in anyio.run(server.list_tools)}

    assert listed["alpha"].meta == {ts.NOT_CONFIGURED_META_KEY: "alpha needs a key"}
    assert ts.NOT_CONFIGURED_META_KEY not in (listed["beta"].meta or {})
    assert listed["gamma"].meta == {"origin": "test", ts.NOT_CONFIGURED_META_KEY: "gamma needs a key"}
    # Still callable: the marker is informational; the tool reports its own error.
    assert anyio.run(server.call_tool, "alpha", {}) is not None


def test_configuration_marker_survives_wire_serialisation(switches):
    switches({})
    server = _server()
    server.add_configuration_check("alpha", lambda: "alpha needs a key")

    listed = {tool.name: tool for tool in anyio.run(server.list_tools)}
    wire = listed["alpha"].model_dump(by_alias=True, exclude_none=True)

    assert wire["_meta"] == {ts.NOT_CONFIGURED_META_KEY: "alpha needs a key"}


def test_switched_off_tool_is_not_listed_even_with_a_configuration_check(switches):
    switches({"alpha": False})
    server = _server()
    server.add_configuration_check("alpha", lambda: "alpha needs a key")

    assert anyio.run(_names, server) == {"beta"}


# ─────── default-off tools (#218) ───────


def _default_off_server():
    server = ts.SwitchableMCPServer("t")

    @server.tool()
    def get_portfolio() -> str:
        return "p"

    @server.tool()
    def recompute_cost_basis() -> str:
        return "recomputed"

    return server


def test_recompute_cost_basis_is_off_by_default():
    assert "recompute_cost_basis" in ts.DEFAULT_OFF_TOOLS
    assert ts.TOOLSET_OF["recompute_cost_basis"] == "portfolio"


@pytest.mark.parametrize("value", [None, {}, {"recompute_cost_basis": False}, {"recompute_cost_basis": "yes"}])
def test_default_off_tool_is_hidden_and_refused_until_switched_on(switches, toolsets, value):
    switches(value)
    toolsets(None)
    server = _default_off_server()

    assert anyio.run(_names, server) == {"get_portfolio"}
    assert ts.tool_enabled("recompute_cost_basis") is False
    with pytest.raises(
        ToolError, match=r"recompute_cost_basis is off by default .*mcp\.mcp_tools\.recompute_cost_basis"
    ):
        anyio.run(server.call_tool, "recompute_cost_basis", {})


def test_default_off_tool_runs_once_switched_on(switches, toolsets):
    switches({"recompute_cost_basis": True})
    toolsets(None)
    server = _default_off_server()

    assert anyio.run(_names, server) == {"get_portfolio", "recompute_cost_basis"}
    assert "recomputed" in str(anyio.run(server.call_tool, "recompute_cost_basis", {}))


def test_default_off_tool_true_does_not_override_a_disabled_toolset(switches, toolsets):
    switches({"recompute_cost_basis": True})
    toolsets({"portfolio": False})

    assert ts.tool_enabled("recompute_cost_basis") is False
    with pytest.raises(ToolError, match="toolset 'portfolio'"):
        anyio.run(_default_off_server().call_tool, "recompute_cost_basis", {})


def test_default_off_tool_is_not_on_the_main_server_unless_switched_on(switches, toolsets):
    toolsets(None)
    switches(None)
    assert "recompute_cost_basis" not in anyio.run(_names, tools.mcp)
    switches({"recompute_cost_basis": True})
    assert "recompute_cost_basis" in anyio.run(_names, tools.mcp)
