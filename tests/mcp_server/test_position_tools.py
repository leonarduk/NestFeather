"""Tests for the validate_position MCP tool (#222); the account, price and metadata lookups are mocked."""

import math

import anyio
import pytest
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from backend.data_quality.price_scale import SCALE_STEP_LOG10_TOLERANCE as TOLERANCE
from backend.data_quality.price_scale import is_scale_step
from nestfeather_advanced.mcp_server import position_tools, tools
from nestfeather_advanced.mcp_server.position_tools import validate_position


class _Record:
    def __init__(self, holdings):
        self.holdings = holdings


def _holding(ticker="VWRL.L", units=100, cost=10000.0, value=10500.0, currency="GBP"):
    return {"ticker": ticker, "units": units, "cost_basis_gbp": cost, "value_gbp": value, "currency": currency}


@pytest.fixture
def position(monkeypatch):
    """Patch the lookups; the test sets ``state['holdings']``, ``['price']`` and ``['currency']``."""
    state = {"holdings": [_holding()], "price": 105.0, "currency": "GBX"}

    def load(owner, account):
        if (owner, account) != ("steve", "isa"):
            raise FileNotFoundError(f"no account {owner}/{account}")
        return _Record(state["holdings"])

    monkeypatch.setattr(position_tools, "load_account_record", load)
    monkeypatch.setattr(
        position_tools,
        "get_price_snapshot",
        lambda tickers: {t: {"last_price": state["price"], "price_currency": "GBP"} for t in tickers},
    )
    monkeypatch.setattr(position_tools, "get_instrument_meta", lambda ticker: {"currency": state["currency"]})
    return state


def _codes(result):
    return [flag["code"] for flag in result["flags"]]


def test_clean_position_has_no_flags(position):
    result = validate_position("steve", "isa", "VWRL.L")

    assert result["ok"] is True
    assert result["flags"] == []
    assert result["market_price_gbp"] == 105.0
    assert result["price_currency"] == "GBP"
    lot = result["holdings"][0]
    assert lot["implied_cost_per_unit_gbp"] == 100.0
    assert lot["implied_value_per_unit_gbp"] == 105.0
    assert lot["cost_to_price_ratio"] == pytest.approx(100 / 105)
    assert lot["checks_skipped"] == []


def test_cost_recorded_in_pence_is_flagged_as_gbx_gbp_error(position):
    position["holdings"] = [_holding(cost=1_000_000.0)]  # 10,000 GBP of cost entered as pence

    result = validate_position("steve", "isa", "VWRL.L")

    assert result["ok"] is False
    assert _codes(result) == ["cost_per_unit_out_of_band"]
    reason = result["flags"][0]["reason"]
    assert "pence recorded as pounds" in reason
    assert "10,000.0000 GBP per unit" in reason


def test_value_recorded_in_pounds_for_a_pence_price_is_flagged(position):
    position["holdings"] = [_holding(value=105.0)]  # value 100x too small

    result = validate_position("steve", "isa", "VWRL.L")

    assert _codes(result) == ["value_per_unit_out_of_band"]
    assert "pounds recorded as pence" in result["flags"][0]["reason"]


def test_x100_is_flagged_even_when_the_band_is_wide(position):
    position["holdings"] = [_holding(cost=1_000_000.0)]

    result = validate_position("steve", "isa", "VWRL.L", band=1000)

    assert _codes(result) == ["cost_per_unit_out_of_band"]


def test_ratio_outside_the_band_but_not_pence_sized_is_flagged_with_the_band(position):
    position["holdings"] = [_holding(cost=50_000.0)]  # 500 per unit: ~4.76x the price

    assert validate_position("steve", "isa", "VWRL.L")["ok"] is True  # inside the default band of 20
    result = validate_position("steve", "isa", "VWRL.L", band=2)

    assert _codes(result) == ["cost_per_unit_out_of_band"]
    assert "outside the allowed band of 0.5x to 2x" in result["flags"][0]["reason"]


@pytest.mark.parametrize("bad", [1, 0.5, 0, -3, "wide", None, float("nan")])
def test_band_must_be_above_one(position, bad):
    with pytest.raises(ToolError, match="band must be a number above 1"):
        validate_position("steve", "isa", "VWRL.L", band=bad)


def test_zero_cost_is_flagged_and_skips_the_cost_ratio(position):
    position["holdings"] = [_holding(cost=0.0)]

    result = validate_position("steve", "isa", "VWRL.L")

    assert _codes(result) == ["non_positive_cost"]
    assert "Cost basis is 0.00 GBP" in result["flags"][0]["reason"]
    assert result["holdings"][0]["cost_to_price_ratio"] is None


def test_negative_cost_and_missing_cost_are_flagged(position):
    position["holdings"] = [_holding(cost=-5.0), {"ticker": "VWRL.L", "units": 10, "value_gbp": 1050.0}]

    result = validate_position("steve", "isa", "VWRL.L")

    assert _codes(result) == ["non_positive_cost", "non_positive_cost"]
    assert "-5.00" in result["holdings"][0]["flags"][0]["reason"]
    assert "missing" in result["holdings"][1]["flags"][0]["reason"]


@pytest.mark.parametrize("units, shown", [(0, "0"), (-4, "-4"), (None, "missing")])
def test_zero_negative_or_missing_units_are_flagged_without_dividing_by_them(position, units, shown):
    position["holdings"] = [_holding(units=units)]

    result = validate_position("steve", "isa", "VWRL.L")

    assert _codes(result) == ["non_positive_units"]
    assert f"Units are {shown};" in result["flags"][0]["reason"]
    assert result["holdings"][0]["implied_cost_per_unit_gbp"] is None


def test_currency_mismatch_with_instrument_metadata(position):
    position["holdings"] = [_holding(currency="USD")]

    result = validate_position("steve", "isa", "VWRL.L")

    assert _codes(result) == ["currency_mismatch"]
    assert result["flags"][0]["reason"] == (
        "The holding is recorded in USD but the instrument metadata says GBP; one of them is wrong."
    )
    assert result["instrument_currency"] == "GBP"


@pytest.mark.parametrize("holding_ccy, meta_ccy", [("GBP", "GBX"), ("GBp", "GBP"), ("gbx", "GBp"), ("usd", "USD")])
def test_pence_and_sterling_and_case_do_not_count_as_a_mismatch(position, holding_ccy, meta_ccy):
    position["holdings"] = [_holding(currency=holding_ccy)]
    position["currency"] = meta_ccy

    assert validate_position("steve", "isa", "VWRL.L")["ok"] is True


def test_absent_currency_on_either_side_is_not_a_mismatch(position):
    position["holdings"] = [_holding(currency=None)]
    assert validate_position("steve", "isa", "VWRL.L")["ok"] is True

    position["holdings"] = [_holding(currency="USD")]
    position["currency"] = None
    assert validate_position("steve", "isa", "VWRL.L")["ok"] is True


def test_no_price_skips_the_price_checks_and_says_so(position):
    position["price"] = None
    position["holdings"] = [_holding(cost=1_000_000.0)]

    result = validate_position("steve", "isa", "VWRL.L")

    assert result["ok"] is None  # unknown, not a pass
    assert result["market_price_gbp"] is None
    assert "no market price" in result["holdings"][0]["checks_skipped"][0]


def test_a_price_not_in_gbp_is_not_compared(position, monkeypatch):
    monkeypatch.setattr(
        position_tools,
        "get_price_snapshot",
        lambda tickers: {t: {"last_price": 1.05, "price_currency": "USD"} for t in tickers},
    )
    position["holdings"] = [_holding(cost=1_000_000.0)]

    result = validate_position("steve", "isa", "VWRL.L")

    assert result["ok"] is None
    assert result["market_price_gbp"] is None
    assert result["price_currency"] == "USD"
    assert result["holdings"][0]["checks_skipped"][0] == (
        "the market price is quoted in USD, not GBP, so the per-unit price checks were not run"
    )


def test_a_price_missing_from_the_snapshot_is_unknown_not_ok(position, monkeypatch):
    monkeypatch.setattr(position_tools, "get_price_snapshot", lambda tickers: {})

    assert validate_position("steve", "isa", "VWRL.L")["ok"] is None


def test_holding_without_a_stored_value_skips_only_the_value_check(position):
    position["holdings"] = [{"ticker": "VWRL.L", "units": 100, "cost_basis_gbp": 10000.0}]

    result = validate_position("steve", "isa", "VWRL.L")

    assert result["ok"] is True
    assert "no stored value" in result["holdings"][0]["checks_skipped"][0]


def test_each_lot_of_a_ticker_is_checked_separately(position):
    position["holdings"] = [
        _holding(),
        _holding(ticker="vwrl.l", units=10, cost=100_000.0, value=1050.0),  # case-insensitive match, bad cost
        _holding(ticker="OTHER.L", cost=0.0),  # a different ticker is ignored
    ]

    result = validate_position("steve", "isa", "VWRL.L")

    assert len(result["holdings"]) == 2
    assert result["holdings"][0]["flags"] == []
    assert [f["code"] for f in result["holdings"][1]["flags"]] == ["cost_per_unit_out_of_band"]
    assert _codes(result) == ["cost_per_unit_out_of_band"]


def test_account_name_is_case_insensitive(position, monkeypatch):
    monkeypatch.setattr(position_tools, "resolve_account_name", lambda owner, account: "isa")

    assert validate_position("steve", "ISA", "VWRL.L")["ok"] is True


def test_unknown_account_and_unheld_ticker_are_tool_errors(position, monkeypatch):
    def unresolved(owner, account):
        raise FileNotFoundError(f"account {account!r} does not exist for {owner}")

    monkeypatch.setattr(position_tools, "resolve_account_name", unresolved)
    with pytest.raises(ToolError, match="validate_position failed: account 'sipp' does not exist"):
        validate_position("steve", "sipp", "VWRL.L")

    with pytest.raises(ToolError, match=r"'NOPE.L' is not held in steve/isa; held tickers: VWRL.L"):
        validate_position("steve", "isa", "NOPE.L")


def test_unreadable_account_file_is_not_reported_as_an_unknown_account(position, monkeypatch):
    # Only a FileNotFoundError on the first load goes to the name resolver; a file that exists
    # but does not parse surfaces its own error, never "account ... does not exist".
    resolver_calls = []

    def corrupt(owner, account):
        raise ValueError("Expecting value: line 1 column 1 (char 0) in accounts/steve/isa.json")

    monkeypatch.setattr(position_tools, "load_account_record", corrupt)
    monkeypatch.setattr(position_tools, "resolve_account_name", lambda o, a: resolver_calls.append(a) or a)

    with pytest.raises(ToolError, match="validate_position failed: Expecting value") as info:
        validate_position("steve", "isa", "VWRL.L")
    assert "does not exist" not in str(info.value)
    assert resolver_calls == []


def test_missing_resolved_file_keeps_its_own_error(position, monkeypatch):
    # The name resolves (case differs), but the resolved file's own load fails: report that load, not the resolver.
    def load(owner, account):
        if account == "ISA":
            raise FileNotFoundError("no ISA file")
        raise FileNotFoundError(f"file for {account} is missing from disk")

    monkeypatch.setattr(position_tools, "load_account_record", load)
    monkeypatch.setattr(position_tools, "resolve_account_name", lambda owner, account: "isa")

    with pytest.raises(ToolError, match="validate_position failed: file for isa is missing from disk") as info:
        validate_position("steve", "ISA", "VWRL.L")
    assert "no ISA file" not in str(info.value)


@pytest.mark.parametrize("args", [("", "isa", "VWRL.L"), ("steve", " ", "VWRL.L"), ("steve", "isa", "")])
def test_blank_arguments_are_rejected(position, args):
    with pytest.raises(ToolError, match="needs owner, account and ticker"):
        validate_position(*args)


def test_tool_is_registered_with_a_description():
    listed = anyio.run(MCPServer.list_tools, tools.mcp)

    tool = next(t for t in listed if t.name == "validate_position")
    assert "Sanity-check one stored position" in tool.description


# --- scale-step coupling (#990, #1033, #939, #926) -------------------------------------------


@pytest.mark.parametrize("ratio", [100.0, 100 * 10**0.09, 100 * 10**-0.09])
def test_pence_factor_covers_every_x100_the_backend_step_test_accepts(ratio):
    assert is_scale_step(ratio)
    assert position_tools._pence_factor(ratio) == "x100"


@pytest.mark.parametrize("ratio", [0.01, 0.01 * 10**0.09, 0.01 * 10**-0.09])
def test_pence_factor_covers_every_x0_01_the_backend_step_test_accepts(ratio):
    assert is_scale_step(ratio)
    assert position_tools._pence_factor(ratio) == "x0.01"


@pytest.mark.parametrize("ratio", [100 * 10**0.2, 0.01 * 10**0.2, 20.0, 1.0, 0.0, -100.0, float("inf"), float("nan")])
def test_pence_factor_is_none_outside_the_two_decade_tolerance(ratio):
    assert position_tools._pence_factor(ratio) is None


def test_pence_factor_agrees_with_is_scale_step_on_the_two_decade_steps_including_the_edge():
    """Sweep ratios across 10^-4..10^4, plus the exact tolerance edges, so a boundary divergence (< vs <=) fails."""
    edges = [10**e for e in (2 + TOLERANCE, 2 - TOLERANCE, -2 + TOLERANCE, -2 - TOLERANCE)]
    edges += [math.nextafter(r, 0) for r in edges] + [math.nextafter(r, math.inf) for r in edges]
    sweep = [10 ** (i / 200) for i in range(-800, 801)]
    for ratio in sweep + edges:
        two_decades = round(math.log10(ratio)) in (2, -2)
        assert (position_tools._pence_factor(ratio) is not None) == (is_scale_step(ratio) and two_decades), ratio


@pytest.mark.parametrize("ratio", [10.0, 0.1, 1000.0, 0.001])
def test_other_powers_of_ten_are_scale_steps_but_not_pence_hints(ratio):
    # is_scale_step is broader than the GBX/GBP error; only +/-2 decades gets the hint (and is flagged in a wide band).
    assert is_scale_step(ratio)
    assert position_tools._pence_factor(ratio) is None


def test_x1000_is_flagged_with_the_band_reason_not_the_pence_hint(position):
    position["holdings"] = [_holding(cost=10_500_000.0)]  # 1000x the price

    result = validate_position("steve", "isa", "VWRL.L")

    assert _codes(result) == ["cost_per_unit_out_of_band"]
    assert "pence" not in result["flags"][0]["reason"]
    assert "outside the allowed band" in result["flags"][0]["reason"]


def test_x10_inside_a_wide_band_is_not_flagged(position):
    position["holdings"] = [_holding(cost=105_000.0)]  # 10x the price

    assert validate_position("steve", "isa", "VWRL.L", band=20)["ok"] is True


def test_x100_just_inside_the_step_tolerance_is_still_flagged_as_pence(position):
    position["holdings"] = [_holding(cost=100 * 10**0.09 * 105.0 * 100)]

    result = validate_position("steve", "isa", "VWRL.L", band=10_000)

    assert _codes(result) == ["cost_per_unit_out_of_band"]
    assert "pence recorded as pounds" in result["flags"][0]["reason"]


# --- band boundaries (#1034) -----------------------------------------------------------------


@pytest.mark.parametrize("field", ["cost", "value"])
@pytest.mark.parametrize("per_unit", [2000.0, 5.0])  # exactly band x price and price / band, price 100, band 20
def test_a_ratio_exactly_on_the_band_is_inclusive_and_not_flagged(position, field, per_unit):
    position["price"] = 100.0
    position["holdings"] = [_holding(units=1, **{field: per_unit})]
    if field == "cost":
        position["holdings"][0]["value_gbp"] = 100.0
    else:
        position["holdings"][0]["cost_basis_gbp"] = 100.0

    result = validate_position("steve", "isa", "VWRL.L", band=20)

    assert result["flags"] == []
    assert result["ok"] is True


@pytest.mark.parametrize("field", ["cost", "value"])
@pytest.mark.parametrize("per_unit", [2000.01, 4.99])
def test_a_ratio_just_outside_the_band_is_flagged_with_the_band_reason(position, field, per_unit):
    position["price"] = 100.0
    position["holdings"] = [_holding(units=1, cost=100.0, value=100.0)]
    position["holdings"][0]["cost_basis_gbp" if field == "cost" else "value_gbp"] = per_unit

    result = validate_position("steve", "isa", "VWRL.L", band=20)

    assert _codes(result) == [f"{field}_per_unit_out_of_band"]
    assert "outside the allowed band of 0.05x to 20x" in result["flags"][0]["reason"]


# --- whitespace-stripped arguments (#1034) ---------------------------------------------------


@pytest.mark.parametrize(
    "args", [("  steve ", "isa", "VWRL.L"), ("steve", "\tisa\n", "VWRL.L"), ("steve", "isa", "  VWRL.L\n")]
)
def test_owner_account_and_ticker_are_stripped_before_lookup(position, args):
    result = validate_position(*args)

    assert result == validate_position("steve", "isa", "VWRL.L")
    assert (result["owner"], result["account"], result["ticker"]) == ("steve", "isa", "VWRL.L")


@pytest.mark.parametrize("args", [("  ", "isa", "VWRL.L"), ("steve", "\t", "VWRL.L"), ("steve", "isa", " \n ")])
def test_whitespace_only_arguments_are_rejected_as_blank(position, args):
    with pytest.raises(ToolError, match="needs owner, account and ticker"):
        validate_position(*args)


# --- silent-pass paths (#925, #985, #940) ----------------------------------------------------


def test_snapshot_miss_is_reported_differently_from_no_price(position, monkeypatch):
    monkeypatch.setattr(position_tools, "get_price_snapshot", lambda tickers: {"SOMETHING.ELSE": {}})
    missed = validate_position("steve", "isa", "VWRL.L")
    monkeypatch.setattr(
        position_tools, "get_price_snapshot", lambda tickers: {t: {"price_currency": "GBP"} for t in tickers}
    )
    no_price = validate_position("steve", "isa", "VWRL.L")

    assert missed["ok"] is None and no_price["ok"] is None
    assert "VWRL.L is missing from the price snapshot" in missed["checks_skipped"][0]
    assert "no market price is available" in no_price["checks_skipped"][0]
    assert "snapshot" not in no_price["checks_skipped"][0]


def test_snapshot_keyed_by_the_canonical_ticker_is_priced(position):
    result = validate_position("steve", "isa", " vwrl.l ")

    assert result["market_price_gbp"] == 105.0
    assert result["ok"] is True
    assert result["checks_skipped"] == []


@pytest.mark.parametrize("value", [0.0, -50.0])
def test_zero_or_negative_stored_value_is_reported_as_a_skipped_check(position, value):
    position["holdings"] = [_holding(value=value)]

    result = validate_position("steve", "isa", "VWRL.L")

    lot = result["holdings"][0]
    assert lot["value_to_price_ratio"] is None
    assert len(lot["checks_skipped"]) == 1
    assert "not above zero" in lot["checks_skipped"][0]
    assert result["checks_skipped"] == lot["checks_skipped"]
    assert result["ok"] is True  # nothing flagged; the skip is what tells the caller the value check never ran


@pytest.mark.parametrize("units", [0, -4, None])
def test_non_positive_units_record_the_skipped_per_unit_checks(position, units):
    position["holdings"] = [_holding(units=units)]

    result = validate_position("steve", "isa", "VWRL.L")

    assert _codes(result) == ["non_positive_units"]
    assert any("per-unit checks were not run" in note for note in result["holdings"][0]["checks_skipped"])


# --- top-level checks_skipped roll-up (#1035) ------------------------------------------------


def test_clean_position_has_an_empty_top_level_checks_skipped(position):
    assert validate_position("steve", "isa", "VWRL.L")["checks_skipped"] == []


def test_missing_stored_value_is_rolled_up_and_ok_stays_true(position):
    position["holdings"] = [{"ticker": "VWRL.L", "units": 100, "cost_basis_gbp": 10000.0}]

    result = validate_position("steve", "isa", "VWRL.L")

    assert result["ok"] is True
    assert result["checks_skipped"] == result["holdings"][0]["checks_skipped"]
    assert "no stored value" in result["checks_skipped"][0]


def test_rollup_is_the_first_seen_union_of_the_lots_without_duplicates(position):
    no_value = {"ticker": "VWRL.L", "units": 100, "cost_basis_gbp": 10000.0}
    position["holdings"] = [dict(no_value), _holding(value=0.0), dict(no_value)]

    result = validate_position("steve", "isa", "VWRL.L")

    assert len(result["checks_skipped"]) == 2
    assert "no stored value" in result["checks_skipped"][0]
    assert "not above zero" in result["checks_skipped"][1]


# --- robustness (#989, #987) -----------------------------------------------------------------


@pytest.mark.parametrize("exc", [KeyError("last_price"), TypeError("'NoneType' object is not subscriptable")])
def test_a_malformed_price_snapshot_is_a_tool_error(position, monkeypatch, exc):
    def broken(tickers):
        raise exc

    monkeypatch.setattr(position_tools, "get_price_snapshot", broken)

    with pytest.raises(ToolError, match="validate_position failed:"):
        validate_position("steve", "isa", "VWRL.L")


def test_a_malformed_instrument_meta_is_a_tool_error(position, monkeypatch):
    def broken(ticker):
        raise TypeError("'NoneType' object is not subscriptable")

    monkeypatch.setattr(position_tools, "get_instrument_meta", broken)

    with pytest.raises(ToolError, match="validate_position failed:"):
        validate_position("steve", "isa", "VWRL.L")


@pytest.mark.parametrize("exc", [KeyError("x"), TypeError("x")])
def test_a_key_or_type_error_outside_the_market_data_reads_is_not_masked_as_a_tool_error(position, monkeypatch, exc):
    def buggy(value):
        raise exc

    monkeypatch.setattr(position_tools, "canonical_ticker", buggy)

    with pytest.raises(type(exc)):
        validate_position("steve", "isa", "VWRL.L")


def test_holdings_with_missing_or_empty_tickers_are_ignored_not_fatal(position):
    position["holdings"] = [{"units": 1}, {"ticker": None}, {"ticker": ""}, "junk", _holding()]

    result = validate_position("steve", "isa", "VWRL.L")

    assert len(result["holdings"]) == 1
    assert result["ok"] is True


def test_a_ticker_that_canonicalises_to_nothing_does_not_match_blank_holdings(position):
    position["holdings"] = [{"ticker": "", "units": 1}, _holding()]

    with pytest.raises(ToolError, match="not a usable ticker"):
        validate_position("steve", "isa", ".")
