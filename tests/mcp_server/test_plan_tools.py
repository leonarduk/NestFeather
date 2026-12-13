"""Tests for the get_investment_plan MCP tool (#557).

Plans are synthetic files under a temporary data root, loaded through the real
``backend.common.investment_plan`` loader; the portfolio builder is mocked. Tests
that need the loader skip on an nestfeather backend without it (before
leonarduk/NestFeather#9547).
"""

import datetime as dt
import json

import anyio
import pytest
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from backend.common.portfolio_loader import ACCOUNT_STEM_KEY
from nestfeather_advanced.mcp_server import plan_tools, tools
from nestfeather_advanced.mcp_server.plan_tools import get_investment_plan
from nestfeather_advanced.mcp_server.tool_switches import TOOLSET_OF

try:
    from backend.common import investment_plan
except ImportError:  # nestfeather before leonarduk/NestFeather#9547
    investment_plan = None

try:
    from backend.common.rebalance_plan import split_classes
except ImportError:  # nestfeather before leonarduk/NestFeather#9543
    split_classes = None

needs_sub_classes = pytest.mark.skipif(
    split_classes is None, reason="nestfeather backend has no sub-asset classes (leonarduk/NestFeather#9543)"
)

TODAY = dt.date.today()


def _days(offset):
    return (TODAY + dt.timedelta(days=offset)).isoformat()


def _plan(**overrides):
    plan = {
        "owner": "steve",
        "version": 1,
        "updated": _days(-1),
        "status": "draft",
        "summary": "40/20/20/20",
        "target": [
            {"class": "equity", "weight_pct": 40},
            {"class": "long_gilts", "weight_pct": 10},
            {"class": "intermediate_gilts", "weight_pct": 10},
            {"class": "short_gilts", "weight_pct": 20},
            {"class": "gold", "weight_pct": 20},
        ],
        "vehicles": {"long_gilts": ["GLTL.L"], "gold": ["PHGP.L"]},
        "assumptions": [{"key": "retirement_age", "value": 58}],
        "decisions": [{"date": _days(-1), "decision": "Adopt 40/20/20/20", "alternatives": ["60/40"]}],
        "open_questions": ["Index-linked slice?"],
        "evidence": [{"as_of": _days(-10), "metric": "max drawdown", "value": "-18%", "source": "backtest_portfolio"}],
        "review": {"next_review": _days(365), "triggers": ["drift > 5pp at any target class"]},
    }
    plan.update(overrides)
    return plan


def _holding(ticker, value, asset_class=None, instrument_type=None, sub_asset_class=None):
    return {
        "ticker": ticker,
        "market_value_gbp": value,
        "asset_class": asset_class,
        "instrument_type": instrument_type,
        "sub_asset_class": sub_asset_class,
    }


def _portfolio():
    isa = [_holding("VWRL.L", 5000.0, "equity"), _holding("CASH.GBP", 1000.0, instrument_type="Cash")]
    sipp = [
        _holding("IGLT.L", 3000.0, "bond", sub_asset_class="intermediate_gilts"),
        _holding("PHGP.L", 1000.0, "commodity", sub_asset_class="gold"),
        _holding("ODD.L", None, "equity"),  # unpriced
    ]
    return {
        "owner": "steve",
        "as_of": "2026-10-05",
        # Stable account ids, as build_owner_portfolio(include_account_stem=True) adds them.
        "accounts": [
            {"account_type": "ISA", ACCOUNT_STEM_KEY: "isa", "holdings": isa},
            {"account_type": "SIPP", ACCOUNT_STEM_KEY: "sipp", "holdings": sipp},
        ],
    }


@pytest.fixture
def data_root(tmp_path, monkeypatch):
    if investment_plan is None:
        pytest.skip("nestfeather backend has no backend.common.investment_plan (leonarduk/NestFeather#9547)")
    monkeypatch.setattr(investment_plan.config, "data_root", tmp_path)
    monkeypatch.setattr(investment_plan, "get_instrument_meta", lambda ticker: {"ticker": ticker})
    # No person.json unless a test sets a dob (see the person fixture); never the real data.
    monkeypatch.setattr(plan_tools, "load_person_meta", lambda owner: {})
    (tmp_path / "plans").mkdir()
    return tmp_path


@pytest.fixture
def portfolio(monkeypatch):
    calls = []

    def fake(owner, **kwargs):
        calls.append((owner, kwargs))
        if owner != "steve":
            raise FileNotFoundError(f"No plot for owner '{owner}'")
        return _portfolio()

    monkeypatch.setattr(plan_tools, "build_owner_portfolio", fake)
    return calls


def _write(data_root, plan, owner="steve"):
    path = data_root / "plans" / f"{owner}.json"
    path.write_text(plan if isinstance(plan, str) else json.dumps(plan), encoding="utf-8")
    return path


def _rows(result):
    return {row["class"]: row for row in result["drift"]["rows"]}


def test_present_plan_returns_record_drift_and_fresh_status(data_root, portfolio):
    _write(data_root, _plan())

    result = get_investment_plan("steve")

    assert result["plan_recorded"] is True
    assert result["owner"] == "steve"
    assert result["as_of"] == TODAY.isoformat()
    plan = result["plan"]
    assert plan["target"][1] == {"class": "long_gilts", "weight_pct": 10.0}
    assert plan["vehicles"]["gold"] == [{"ticker": "PHGP.L"}]
    assert plan["open_questions"] == ["Index-linked slice?"]
    assert plan["disclaimer"] == investment_plan.DEFAULT_DISCLAIMER
    assert result["stale"] is False
    assert result["stale_reasons"] == []
    assert result["days_until_review"] == 365
    assert result["evidence_age_days"] == 10
    # Account file stems are required by the rebalance drift (leonarduk/NestFeather#9579).
    assert portfolio == [("steve", {"include_account_stem": True})]


@pytest.fixture
def no_sub_classes(monkeypatch):
    """Behave like a backend from before leonarduk/NestFeather#9543, whatever is installed."""
    monkeypatch.setattr(plan_tools, "split_classes", None)


def test_drift_is_at_top_level_classes_with_a_note(data_root, portfolio, no_sub_classes):
    _write(data_root, _plan())

    result = get_investment_plan("steve")

    drift = result["drift"]
    assert drift["basis"] == "asset_class"
    assert drift["portfolio_as_of"] == "2026-10-05"
    assert drift["total_value_gbp"] == 10000.0
    rows = _rows(result)
    assert list(rows) == ["equity", "bond", "cash", "commodity"]  # canonical class order
    assert rows["equity"] == {
        "class": "equity",
        "parent": None,
        "label": "Equity",
        "plan_classes": ["equity"],
        "target_pct": 40.0,
        "current_pct": 50.0,
        "drift_pp": 10.0,
        "value_gbp": 5000.0,
    }
    assert rows["bond"]["plan_classes"] == ["long_gilts", "intermediate_gilts", "short_gilts"]
    assert (rows["bond"]["target_pct"], rows["bond"]["current_pct"], rows["bond"]["drift_pp"]) == (40.0, 30.0, -10.0)
    assert (rows["commodity"]["target_pct"], rows["commodity"]["drift_pp"]) == (20.0, -10.0)
    # held but not targeted: a 0 target, so the cash shows as overweight
    assert (rows["cash"]["plan_classes"], rows["cash"]["target_pct"], rows["cash"]["drift_pp"]) == ([], 0.0, 10.0)
    assert drift["max_abs_drift_pp"] == 10.0
    assert sum(r["current_pct"] for r in rows.values()) == pytest.approx(100.0)
    assert any("top-level asset classes" in note and "no sub-asset classes" in note for note in result["data_notes"])
    assert any("ODD.L" in note for note in result["data_notes"])


def _assert_matches_rebalance_page(result, targets):
    """The tool's rows equal the Rebalance page's drift table (build_plan) for the same targets."""
    from backend.common.allocation_policy import parse_policy
    from backend.common.rebalance_plan import build_plan

    page = build_plan(_portfolio(), parse_policy({"targets": targets}))
    expected = {
        row["asset_class"]: (row["target_pct"], row["current_pct"], row["drift_pct"], row["current_value"])
        for row in page["classes"]
    }
    actual = {
        row["class"]: (row["target_pct"], row["current_pct"], row["drift_pp"], row["value_gbp"])
        for row in result["drift"]["rows"]
    }
    assert actual == expected


def test_top_level_drift_matches_rebalance_page(data_root, portfolio, no_sub_classes):
    _write(data_root, _plan())

    result = get_investment_plan("steve")

    _assert_matches_rebalance_page(result, {"equity": 40, "bond": 40, "commodity": 20})


@needs_sub_classes
def test_sub_class_drift_matches_rebalance_page(data_root, portfolio):
    _write(data_root, _plan())

    result = get_investment_plan("steve")

    drift = result["drift"]
    assert drift["basis"] == "sub_asset_class"
    rows = _rows(result)
    assert rows["intermediate_gilts"]["parent"] == "bond"
    assert rows["intermediate_gilts"]["plan_classes"] == ["intermediate_gilts"]
    assert (rows["intermediate_gilts"]["target_pct"], rows["intermediate_gilts"]["drift_pp"]) == (10.0, 20.0)
    assert (rows["long_gilts"]["current_pct"], rows["long_gilts"]["drift_pp"]) == (0.0, -10.0)
    assert (rows["gold"]["target_pct"], rows["gold"]["drift_pp"]) == (20.0, -10.0)
    assert rows["equity"]["plan_classes"] == ["equity"]
    assert not any("top-level asset classes" in note for note in result["data_notes"])
    _assert_matches_rebalance_page(
        result, {"equity": 40, "long_gilts": 10, "intermediate_gilts": 10, "short_gilts": 20, "gold": 20}
    )


@needs_sub_classes
def test_split_class_holding_without_sub_class_has_no_target(data_root, monkeypatch):
    _write(data_root, _plan())
    book = _portfolio()
    book["accounts"][1]["holdings"].append(_holding("CORP.L", 500.0, "bond"))  # no sub-class
    monkeypatch.setattr(plan_tools, "build_owner_portfolio", lambda owner, **kwargs: book)

    result = get_investment_plan("steve")

    bond = _rows(result)["bond"]
    assert (bond["target_pct"], bond["drift_pp"], bond["value_gbp"]) == (None, None, 500.0)
    assert bond["plan_classes"] == []
    assert any("CORP.L" in note and "no sub-class" in note for note in result["data_notes"])


@needs_sub_classes
def test_equity_beside_small_cap_value_is_targeted_as_broad_equity(data_root, portfolio):
    if plan_tools.rebalance_weights is None:
        pytest.skip("nestfeather backend has no rebalance_weights (leonarduk/NestFeather#9680)")
    target = [
        {"class": "equity", "weight_pct": 30},
        {"class": "small_cap_value", "weight_pct": 10},
        {"class": "long_gilts", "weight_pct": 40},
        {"class": "gold", "weight_pct": 20},
    ]
    _write(data_root, _plan(target=target))

    result = get_investment_plan("steve")

    assert result["drift"]["basis"] == "sub_asset_class"
    rows = _rows(result)
    # The page can't target Equity whole and by sub-class, so the plan's equity is its broad_equity.
    assert (rows["broad_equity"]["parent"], rows["broad_equity"]["plan_classes"]) == ("equity", ["equity"])
    assert (rows["broad_equity"]["target_pct"], rows["broad_equity"]["drift_pp"]) == (30.0, -30.0)
    assert rows["small_cap_value"]["plan_classes"] == ["small_cap_value"]
    assert rows["small_cap_value"]["target_pct"] == 10.0
    assert (rows["equity"]["target_pct"], rows["equity"]["plan_classes"]) == (None, [])  # VWRL.L has no sub-class
    assert not any("top-level asset classes" in note for note in result["data_notes"])
    _assert_matches_rebalance_page(result, {"broad_equity": 30, "small_cap_value": 10, "long_gilts": 40, "gold": 20})


def test_unclassified_holdings_get_their_own_row(data_root, monkeypatch):
    _write(data_root, _plan())
    book = _portfolio()
    book["accounts"][0]["holdings"].append(_holding("MYST.L", 2000.0))
    monkeypatch.setattr(plan_tools, "build_owner_portfolio", lambda owner, **kwargs: book)

    result = get_investment_plan("steve")

    rows = _rows(result)
    assert (rows["unclassified"]["target_pct"], rows["unclassified"]["drift_pp"]) == (None, None)
    assert rows["unclassified"]["value_gbp"] == 2000.0
    assert rows["unclassified"]["current_pct"] == pytest.approx(16.67)
    assert sum(r["current_pct"] for r in rows.values()) == pytest.approx(100.0, abs=0.02)
    assert result["drift"]["max_abs_drift_pp"] == max(
        abs(r["drift_pp"]) for r in rows.values() if r["drift_pp"] is not None
    )
    assert any("unclassified" in note for note in result["data_notes"])


def test_missing_plan_is_a_clear_result_not_an_error(data_root, portfolio):
    result = get_investment_plan("steve")

    assert result["plan_recorded"] is False
    assert result["plan"] is None and result["drift"] is None and result["stale"] is None
    assert "No investment plan recorded for steve" in result["message"]
    # same keys as a recorded plan, so clients can read them unconditionally
    for key in ("next_review", "days_until_review", "newest_evidence_as_of", "evidence_age_days"):
        assert result[key] is None
    assert portfolio == []  # no portfolio build without a plan


def test_past_review_date_is_stale(data_root, portfolio):
    _write(data_root, _plan(review={"next_review": _days(-3)}))

    result = get_investment_plan("steve")

    assert result["stale"] is True
    assert result["days_until_review"] == -3
    assert result["stale_reasons"] == [f"review.next_review {_days(-3)} passed 3 days ago"]


def test_old_evidence_is_stale(data_root, portfolio):
    evidence = [
        {"as_of": _days(-400), "metric": "a", "value": 1},
        {"as_of": _days(-181), "metric": "b", "value": 2},
    ]
    _write(data_root, _plan(evidence=evidence))

    result = get_investment_plan("steve")

    assert result["stale"] is True
    assert result["newest_evidence_as_of"] == _days(-181)
    assert result["stale_reasons"] == [f"newest evidence is from {_days(-181)}, 181 days ago (over 180)"]


def test_evidence_exactly_180_days_old_is_not_stale(data_root, portfolio):
    _write(data_root, _plan(evidence=[{"as_of": _days(-180), "metric": "a", "value": 1}]))

    assert get_investment_plan("steve")["stale"] is False


def test_no_review_date_or_evidence_is_noted_not_stale(data_root, portfolio):
    _write(data_root, _plan(review={}, evidence=[]))

    result = get_investment_plan("steve")

    assert result["stale"] is False
    assert result["next_review"] is None and result["newest_evidence_as_of"] is None
    assert "The plan sets no review.next_review date." in result["data_notes"]
    assert "The plan records no evidence." in result["data_notes"]


def test_malformed_plan_is_a_tool_error_naming_the_problem(data_root, portfolio):
    target = [{"class": "equity", "weight_pct": 60}, {"class": "gold", "weight_pct": 30}]
    _write(data_root, _plan(target=target))

    with pytest.raises(ToolError) as raised:
        get_investment_plan("steve")

    assert str(raised.value) == (
        "get_investment_plan failed: could not load the investment plan for steve: "
        "Target weights must sum to 100%, got 90%"
    )


def test_unknown_class_is_a_tool_error(data_root, portfolio):
    _write(data_root, _plan(target=[{"class": "crypto", "weight_pct": 100}]))

    with pytest.raises(ToolError, match=r"for steve: target\.0\.class: Unknown class 'crypto'"):
        get_investment_plan("steve")


def test_invalid_json_is_a_tool_error(data_root, portfolio):
    _write(data_root, "{not json")

    with pytest.raises(ToolError, match="could not load the investment plan for steve"):
        get_investment_plan("steve")


def test_invalid_owner_is_a_tool_error(data_root, portfolio):
    with pytest.raises(ToolError, match="Invalid owner id"):
        get_investment_plan("../etc")


def test_blank_owner_is_a_tool_error(data_root, portfolio):
    with pytest.raises(ToolError, match="owner is required"):
        get_investment_plan("  ")


def test_plan_without_a_portfolio_reports_no_drift(data_root, portfolio):
    _write(data_root, _plan(owner="alex"), owner="alex")

    result = get_investment_plan("alex")

    assert result["plan_recorded"] is True
    assert result["drift"] is None
    assert (
        "No portfolio could be built for alex (No plot for owner 'alex'), so drift is not reported."
        in result["data_notes"]
    )


def test_vehicle_without_metadata_is_noted(data_root, portfolio, monkeypatch):
    monkeypatch.setattr(investment_plan, "get_instrument_meta", lambda ticker: None if ticker == "GLTL.L" else {})
    _write(data_root, _plan(vehicles={"long_gilts": ["GLTL.L"]}))

    result = get_investment_plan("steve")

    assert any("GLTL.L (long_gilts) has no instrument metadata" in note for note in result["data_notes"])


def test_registered_in_the_portfolio_toolset():
    assert TOOLSET_OF["get_investment_plan"] == "portfolio"
    names = {tool.name for tool in anyio.run(MCPServer.list_tools, tools.mcp)}
    assert "get_investment_plan" in names


def test_backend_without_plan_module_is_a_tool_error(monkeypatch):
    monkeypatch.setattr(plan_tools, "load_plan", None)

    with pytest.raises(ToolError, match=r"no investment plan support .*leonarduk/NestFeather#9547"):
        get_investment_plan("steve")


def test_unreadable_portfolio_reports_no_drift_with_the_reason(data_root, monkeypatch):
    _write(data_root, _plan())

    def broken(owner, **kwargs):
        raise ValueError("accounts/steve/isa.json is not valid JSON")

    monkeypatch.setattr(plan_tools, "build_owner_portfolio", broken)

    result = get_investment_plan("steve")

    assert result["plan_recorded"] is True and result["drift"] is None
    assert (
        "No portfolio could be built for steve (accounts/steve/isa.json is not valid JSON), so drift is not reported."
        in result["data_notes"]
    )


def test_unreadable_plan_file_is_a_tool_error(data_root, portfolio):
    (data_root / "plans" / "steve.json").mkdir()  # reading a directory raises an OSError

    with pytest.raises(ToolError, match="could not read the investment plan for steve"):
        get_investment_plan("steve")


def test_empty_portfolio_has_targets_but_no_spurious_rows(data_root, monkeypatch):
    _write(data_root, _plan())
    monkeypatch.setattr(plan_tools, "build_owner_portfolio", lambda owner, **kwargs: {"as_of": None, "accounts": []})

    drift = get_investment_plan("steve")["drift"]

    assert drift["total_value_gbp"] == 0.0
    assert "unclassified" not in {row["class"] for row in drift["rows"]}
    assert all(row["current_pct"] == 0.0 and row["value_gbp"] == 0.0 for row in drift["rows"])


@needs_sub_classes
def test_policy_errors_other_than_vocabulary_are_raised(data_root, portfolio, monkeypatch):
    _write(data_root, _plan())

    def strict(data):
        raise ValueError("Set Bond either as a whole or by sub-class, not both")

    monkeypatch.setattr(plan_tools, "parse_policy", strict)

    with pytest.raises(ToolError, match="either as a whole or by sub-class"):
        get_investment_plan("steve")


def test_past_review_and_old_evidence_give_both_reasons(data_root, portfolio):
    evidence = [{"as_of": _days(-200), "metric": "a", "value": 1}]
    _write(data_root, _plan(review={"next_review": _days(-1)}, evidence=evidence))

    result = get_investment_plan("steve")

    assert result["stale"] is True
    assert result["stale_reasons"] == [
        f"review.next_review {_days(-1)} passed 1 days ago",
        f"newest evidence is from {_days(-200)}, 200 days ago (over 180)",
    ]


def test_review_due_today_is_not_yet_stale(data_root, portfolio):
    _write(data_root, _plan(review={"next_review": _days(0)}))

    result = get_investment_plan("steve")

    assert (result["stale"], result["days_until_review"]) == (False, 0)


def test_malformed_account_data_reports_no_drift(data_root, monkeypatch):
    _write(data_root, _plan())

    def broken(owner, **kwargs):
        raise KeyError("holdings")

    monkeypatch.setattr(plan_tools, "build_owner_portfolio", broken)

    result = get_investment_plan("steve")

    assert result["drift"] is None
    assert any(note.startswith("No portfolio could be built for steve ('holdings')") for note in result["data_notes"])


# --- investor profile and horizon (#616, leonarduk/NestFeather#9760) ---

needs_profile = pytest.mark.skipif(
    plan_tools.profile_horizon is None,
    reason="nestfeather backend has no investor profile (leonarduk/NestFeather#9760)",
)


def _years_ago(years):
    """An ISO date ``years`` whole years before today, so the age is exact on any run date."""
    try:
        return TODAY.replace(year=TODAY.year - years).isoformat()
    except ValueError:  # 29 February
        return TODAY.replace(year=TODAY.year - years, day=28).isoformat()


@pytest.fixture
def person(monkeypatch):
    """Set the owner's person.json metadata: ``person({"dob": ...})``."""

    def set_meta(meta):
        monkeypatch.setattr(plan_tools, "load_person_meta", lambda owner: dict(meta))

    return set_meta


PROFILE = {
    "risk_tolerance": {"level": "medium", "note": "Can sit through a 20% fall"},
    "capacity_for_loss": {"level": "high"},
    "goals": [
        {"name": "Drawdown", "purpose": "retirement", "target_date": _days(round(7 * 365.25))},
        {"name": "Rainy day", "purpose": "general_wealth"},
        {"name": "House deposit", "purpose": "house_deposit", "target_date": _days(-30), "amount_gbp": 40000},
    ],
}


@needs_profile
def test_profile_and_horizon_are_reported(data_root, portfolio, person):
    person({"dob": _years_ago(51)})
    _write(data_root, _plan(profile=PROFILE))

    result = get_investment_plan("steve")

    assert result["profile"] == result["plan"]["profile"]
    assert result["profile"]["risk_tolerance"] == {"level": "medium", "note": "Can sit through a 20% fall"}
    assert result["profile"]["capacity_for_loss"] == {"level": "high"}
    assert [g["purpose"] for g in result["profile"]["goals"]] == ["retirement", "general_wealth", "house_deposit"]
    assert result["horizon"] == {
        "age": 51,
        "goals": [
            {"index": 0, "name": "Drawdown", "years_to_goal": 7.0},
            {"index": 2, "name": "House deposit", "years_to_goal": -0.1},
        ],
    }
    assert "Goals without a target_date have no years_to_goal: Rainy day." in result["data_notes"]
    assert not any("dob" in note for note in result["data_notes"])


@needs_profile
def test_plan_without_profile_still_reports_age(data_root, portfolio, person):
    person({"dob": _years_ago(19)})
    _write(data_root, _plan())

    result = get_investment_plan("steve")

    assert result["profile"] is None
    assert "profile" not in result["plan"]
    assert result["horizon"] == {"age": 19, "goals": []}


@needs_profile
def test_missing_dob_is_noted_and_age_is_null(data_root, portfolio):
    _write(data_root, _plan(profile=PROFILE))

    result = get_investment_plan("steve")

    assert result["horizon"]["age"] is None
    assert [g["index"] for g in result["horizon"]["goals"]] == [0, 2]
    assert "No dob is recorded in person.json for steve, so age is unknown." in result["data_notes"]


def test_no_plan_reports_age_and_null_profile(data_root, portfolio, person):
    person({"dob": _years_ago(16)})

    result = get_investment_plan("steve")

    assert result["plan_recorded"] is False
    assert result["profile"] is None
    assert result["horizon"] == {"age": 16, "goals": []}
    assert result["data_notes"] == []


def test_no_plan_without_dob_notes_unknown_age(data_root, portfolio):
    result = get_investment_plan("steve")

    assert result["horizon"] == {"age": None, "goals": []}
    assert result["data_notes"] == ["No dob is recorded in person.json for steve, so age is unknown."]


def test_backend_without_profile_support_notes_it(data_root, portfolio, monkeypatch):
    monkeypatch.setattr(plan_tools, "profile_horizon", None)
    _write(data_root, _plan())

    result = get_investment_plan("steve")

    assert result["horizon"] is None
    assert result["profile"] is None
    assert plan_tools.NO_PROFILE_SUPPORT in result["data_notes"]


def test_docstring_names_the_profile_fields():
    doc = get_investment_plan.__doc__
    for field in ("profile", "horizon", "risk_tolerance", "capacity_for_loss", "years_to_goal", "age"):
        assert field in doc
