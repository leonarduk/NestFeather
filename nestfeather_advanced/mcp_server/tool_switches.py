"""Tool and toolset on/off switches, read from the admin config (``mcp.mcp_tools`` and
``mcp.mcp_toolsets`` in config.yaml).

Every tool belongs to exactly one toolset (:data:`TOOLSETS`). A tool is on iff its
toolset is on *and* its own switch is not ``false``; missing names are on, so a
per-tool ``true`` never re-enables a tool whose toolset is off. The exception is
:data:`DEFAULT_OFF_TOOLS`: tools that rewrite stored data in bulk, which stay off
until the admin config sets them ``true``. There are no environment switches.
:class:`SwitchableMCPServer` hides a switched-off tool from ``list_tools`` and
refuses to call it, so the switch holds for every MCP client, not just the
nestfeather chat panel.

A listed tool can also carry a "not configured" reason in its ``_meta``
(:data:`NOT_CONFIGURED_META_KEY`), from a check registered with
:meth:`SwitchableMCPServer.add_configuration_check` -- e.g. ``search_web`` without its
API key. The tool stays listed and callable (the call reports the same reason); the
marker lets the admin page show it without calling the tool (leonarduk/NestFeather#9198).

The admin page writes config.yaml from the backend process, so this process
re-reads the file when its modification time changes rather than only at import.

Tools merged in #249 keep their old switch keys working (:data:`LEGACY_TOOL_NAMES`):
an old key switches the tool it was merged into, with a deprecation warning logged
once per key. An explicit key for the new tool always wins over its old keys. When
the new key is absent and the old keys merged into one tool disagree, the tool is
off if *any* of them is false -- an admin who switched off part of a capability
never gets it switched back on by the merge, at the cost of also switching off
the part that was on. Set the new key explicitly to choose otherwise.
"""

from __future__ import annotations

import logging
import threading
from typing import Any, Callable, Dict, FrozenSet, Optional, Set, Tuple

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from backend import config_module

logger = logging.getLogger(__name__)

_seen_mtime: Optional[float] = None
_refresh_lock = threading.Lock()


def _refresh_config() -> None:
    """Reload the backend config if config.yaml changed since it was last read."""
    global _seen_mtime
    try:
        mtime = config_module._project_config_path().stat().st_mtime
    except OSError:
        return
    with _refresh_lock:  # one reload per change, even with concurrent tool calls
        if _seen_mtime is None:
            _seen_mtime = mtime
            return
        if mtime == _seen_mtime:
            return
        _seen_mtime = mtime
        try:
            config_module.reload_config()
        except Exception:  # keep serving with the last good config
            logger.warning(
                "config.yaml changed but failed to reload; keeping the previous tool switches", exc_info=True
            )


def _initial_mtime() -> Optional[float]:
    try:
        return config_module._project_config_path().stat().st_mtime
    except OSError:
        return None


# The backend read config.yaml when it was imported (with this module), so start
# from that file's mtime: an edit before the first tool call then still counts.
_seen_mtime = _initial_mtime()


# The one place each tool's toolset is declared (#250). Tools are registered with
# plain @server.tool() in several modules, so a tag at each registration would scatter
# this map; keeping it here, next to the switches that read it, needs no imports of
# the tool modules. tests/mcp_server/test_tool_switches.py fails if a registered
# tool is missing from it.
TOOLSETS: Dict[str, Tuple[str, ...]] = {
    "portfolio": (
        "list_owners",
        "get_portfolio",
        "get_account",
        "get_transactions",
        "get_cost_basis",
        "recompute_cost_basis",
        "summarise_transactions",
        "get_pension_forecast",
        "get_retirement_readiness",
        "get_allocation",
        "get_investment_plan",
        "get_ingest_status",
        "backtest_portfolio",
        "validate_position",
    ),
    "market": (
        "get_live_prices",
        "get_instrument",
        "get_data_freshness",
        "get_data_coverage",
        "list_unmapped_symbols",
        "get_data_quality_report",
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
    ),
    "triggers": ("list_price_triggers", "create_price_trigger", "update_price_trigger", "delete_price_trigger"),
    "watchlists": ("list_watchlist", "add_to_watchlist", "remove_from_watchlist"),
    "admin": ("list_data_files", "read_data_file", "create_github_issue", "add_instrument", "get_run_log"),
    "web": ("search_web", "fetch_web_page"),
}

TOOLSET_OF: Dict[str, str] = {tool: toolset for toolset, names in TOOLSETS.items() for tool in names}

# Off unless ``mcp_tools`` sets them ``true`` (#218): they rewrite an account's stored
# holdings, which no other tool does, so a deployment opts in rather than out. The
# toolset rule still applies on top: ``true`` here never beats a switched-off toolset.
DEFAULT_OFF_TOOLS: FrozenSet[str] = frozenset({"recompute_cost_basis"})

# Old switch key -> the tool it was merged into (#249).
LEGACY_TOOL_NAMES: Dict[str, str] = {
    "get_group_portfolio": "get_portfolio",
    "list_owner_groups": "list_owners",
    "get_instrument_metadata": "get_instrument",
    "get_instrument_timeseries": "get_instrument",
}

_warned_legacy_keys: Set[str] = set()


def _warn_legacy_key(old: str, new: str, ignored: bool) -> None:
    if old in _warned_legacy_keys:  # tool_switches() runs on every list/call; warn once per key
        return
    _warned_legacy_keys.add(old)
    effect = f"ignored because {new!r} is also set" if ignored else f"applied to {new!r}"
    logger.warning(
        "mcp_tools key %r is deprecated (merged into %r) and is %s; rename it in the admin config (MCP tools).",
        old,
        new,
        effect,
    )


def _apply_legacy_names(switches: Dict[str, Any]) -> Dict[str, Any]:
    """Translate old tool names to the tools they were merged into (rules in the module docstring)."""
    result = {name: value for name, value in switches.items() if name not in LEGACY_TOOL_NAMES}
    legacy_off: Dict[str, bool] = {}
    for old, value in switches.items():
        new = LEGACY_TOOL_NAMES.get(old)
        if new is None:
            continue
        _warn_legacy_key(old, new, ignored=new in switches)
        if new not in switches:
            legacy_off[new] = legacy_off.get(new, False) or value is False
    for new, off in legacy_off.items():
        result[new] = not off
    return result


def tool_switches() -> Dict[str, bool]:
    """The admin config's ``mcp_tools`` map (tool name -> enabled); missing names are on.

    Old names of merged tools are translated (see :data:`LEGACY_TOOL_NAMES`).
    """
    _refresh_config()
    return _read_tool_switches()


def _read_tool_switches() -> Dict[str, bool]:
    switches = getattr(config_module.config, "mcp_tools", None)
    return _apply_legacy_names(dict(switches)) if isinstance(switches, dict) else {}


_warned_toolset_keys: Set[Tuple[str, str]] = set()


def _warn_toolset_once(kind: str, key: str, message: str, *args: Any) -> None:
    if (kind, key) in _warned_toolset_keys:  # read on every list/call; warn once per problem
        return
    _warned_toolset_keys.add((kind, key))
    logger.warning(message, *args)


def toolset_switches() -> Dict[str, bool]:
    """The admin config's ``mcp_toolsets`` map (toolset name -> enabled); missing names are on.

    Unknown toolset names and non-boolean values are ignored with a warning logged once.
    """
    _refresh_config()
    return _read_toolset_switches()


def _read_toolset_switches() -> Dict[str, bool]:
    # getattr: the nestfeather config parser may not know mcp_toolsets yet. When it does
    # not, the attribute is absent and every toolset is on; it is validated here too
    # in case it arrives unparsed.
    raw = getattr(config_module.config, "mcp_toolsets", None)
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        _warn_toolset_once("shape", "", "mcp_toolsets must be a mapping of toolset name to true/false; ignoring it.")
        return {}
    switches: Dict[str, bool] = {}
    for name, enabled in raw.items():
        key = name.strip() if isinstance(name, str) else name
        if key not in TOOLSETS:
            _warn_toolset_once(
                "unknown",
                str(name),
                "mcp_toolsets has unknown toolset %r; ignoring it (known: %s).",
                name,
                ", ".join(TOOLSETS),
            )
        elif not isinstance(enabled, bool):
            _warn_toolset_once("value", key, "mcp_toolsets[%r] is not true/false; ignoring it.", name)
        else:
            switches[key] = enabled
    return switches


def _disabled_by(name: str, tools: Dict[str, bool], toolsets: Dict[str, bool]) -> Optional[str]:
    """Why ``name`` is off (``"toolset"``, ``"tool"`` or ``"default"``), or ``None`` when it is on."""
    toolset = TOOLSET_OF.get(name)
    if toolset is not None and toolsets.get(toolset, True) is False:
        return "toolset"
    if name in DEFAULT_OFF_TOOLS:
        return None if tools.get(name) is True else "default"
    if tools.get(name, True) is False:
        return "tool"
    return None


def _current_switches() -> Tuple[Dict[str, bool], Dict[str, bool]]:
    _refresh_config()  # once for both maps
    return _read_tool_switches(), _read_toolset_switches()


def tool_enabled(name: str) -> bool:
    return _disabled_by(name, *_current_switches()) is None


# _meta key whose value says why a listed tool cannot work yet (a message safe to show).
NOT_CONFIGURED_META_KEY = "nestfeather/not_configured"

ConfigurationCheck = Callable[[], Optional[str]]


class SwitchableMCPServer(MCPServer):
    """An ``MCPServer`` that honours the admin config's toolset and per-tool switches."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._configuration_checks: Dict[str, ConfigurationCheck] = {}

    def add_configuration_check(self, name: str, check: ConfigurationCheck) -> None:
        """Mark tool ``name`` as not configured in listings whenever ``check()`` returns a reason.

        Run on every listing, so fixing the configuration needs no re-registration.
        """
        self._configuration_checks[name] = check

    def _with_configuration(self, tool: Any) -> Any:
        check = self._configuration_checks.get(tool.name)
        reason = check() if check is not None else None
        if not reason:
            return tool
        return tool.model_copy(update={"meta": {**(tool.meta or {}), NOT_CONFIGURED_META_KEY: reason}})

    async def list_tools(self) -> list[Any]:
        tools, toolsets = _current_switches()
        return [
            self._with_configuration(tool)
            for tool in await super().list_tools()
            if _disabled_by(tool.name, tools, toolsets) is None
        ]

    async def call_tool(self, name: str, arguments: dict[str, Any], context: Any = None) -> Any:
        reason = _disabled_by(name, *_current_switches())
        if reason == "toolset":
            raise ToolError(f"{name} is switched off in the admin config (MCP toolset {TOOLSET_OF[name]!r} is off).")
        if reason == "tool":
            raise ToolError(f"{name} is switched off in the admin config (MCP tools).")
        if reason == "default":
            raise ToolError(
                f"{name} is off by default because it rewrites stored data; set mcp.mcp_tools.{name}: true "
                "in the admin config (config.yaml) to switch it on."
            )
        return await super().call_tool(name, arguments, context)
