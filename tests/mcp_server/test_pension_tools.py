import datetime as dt
import importlib.util
import json
import sys

import anyio
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from backend.config import config
from backend.retirement import history
from backend.routes import pension
from backend.routes.pension import router
from backend.routes.retirement_readiness import router as readiness_router
from backend.routes.transactions import Transaction
from nestfeather_advanced.mcp_server import pension_tools, tools
from nestfeather_advanced.mcp_server.pension_tools import (
    MIN_INVESTMENT_GROWTH_PCT,
    PENSION_ANNUAL_ALLOWANCE_GBP,
    annual_allowance_for,
    carry_forward_view,
    get_pension_forecast,
    get_retirement_readiness,
)

TODAY = dt.date(2026, 10, 5)  # tax year 2026-2027


def _tx(**fields):
    return Transaction(**{"owner": "steve", "account": "sipp", "currency": "GBP", "type": "DEPOSIT", **fields})


def _contribution(date, gbp):
    return _tx(date=date, amount_minor=round(gbp * 100), comments="SIPP contribution (debit card)")


def _relief(date, gbp):
    return _tx(date=date, amount_minor=round(gbp * 100), comments="SIPP tax relief claim (relief at source)")


def _year(view, label):
    matches = [row for row in view["tax_years"] if row["tax_year"] == label]
    assert len(matches) == 1, view["tax_years"]
    return matches[0]


DOBS = {"steve": "1970-06-15", "lucy": "1972-03-01"}


@pytest.fixture
def backend_owner(monkeypatch, tmp_path):
    """Invented owners with real person/settings files; each holds a 100k SIPP and a 50k ISA."""
    root = tmp_path / "accounts"
    for owner, dob in DOBS.items():
        (root / owner).mkdir(parents=True)
        (root / owner / "person.json").write_text(json.dumps({"dob": dob, "viewers": []}), encoding="utf-8")

    def portfolio(owner, accounts_root=None, **_):
        return {
            "accounts": [
                {"account_type": "sipp", "value_estimate_gbp": 100_000},
                {"account_type": "isa", "value_estimate_gbp": 50_000},
            ]
        }

    monkeypatch.setattr(pension, "build_owner_portfolio", portfolio)
    # The pension_page import is guarded in the tool; patch the module it bound from.
    monkeypatch.setattr("backend.pension_page.plan.build_owner_portfolio", portfolio)
    monkeypatch.setattr(pension_tools, "_accounts_root", lambda: root)
    monkeypatch.setattr(config, "disable_auth", True)
    monkeypatch.setattr(config, "enforce_owner_access", False, raising=False)
    return root


def _save(root, owner, settings):
    (root / owner / "settings.json").write_text(json.dumps({"pension_forecast": settings}), encoding="utf-8")


def _route(root, params):
    app = FastAPI()
    app.state.accounts_root = root
    app.include_router(router)
    with TestClient(app) as client:
        resp = client.get("/pension/forecast", params=params)
    assert resp.status_code == 200, resp.text
    return resp.json()


def _comparable(forecast):
    forecast = json.loads(json.dumps(forecast))
    forecast.pop("assumptions", None)
    forecast.pop("current_age")  # derived from today's date, to the second
    return forecast


@pytest.fixture
def rows(monkeypatch):
    data = []
    monkeypatch.setattr(pension_tools, "load_all_transactions", lambda: data)
    return data


# --- forecast parity with the HTTP route -----------------------------------------


# A negative growth rate is a falling market; the route accepts it, so the tool does too.
@pytest.mark.parametrize("growth", [4.5, -2.0])
def test_forecast_with_arguments_matches_http_route(backend_owner, rows, growth):
    shared = {
        "owner": "steve",
        "death_age": 92,
        "retirement_age": 63,
        "contribution_monthly": 5000.0,
        "investment_growth_pct": growth,
        "desired_income_annual": 40_000.0,
        "state_pension_annual": 11_500.0,
    }
    result = get_pension_forecast(**shared, db_income_annual=3_000.0, db_normal_retirement_age=65)
    route = _route(backend_owner, {**shared, "db_pension": ["3000:65"]})
    assert _comparable(result["forecast"]) == _comparable({**route, "assumptions": []})
    assert route["pension_pot_gbp"] == 100_000
    assert route["contribution_annual"] == 60_000.0


def test_saved_page_settings_are_the_default(backend_owner, rows):
    _save(
        backend_owner,
        "steve",
        {
            "death_age": 93,
            "retirement_age": 62,
            "state_pension_annual": 10_000,
            "savings_basis": "percent",
            "employer_basis": "percent",
            "savings_percent": 10,
            "current_salary_annual": 48_000,
            "monthly_spending": 2_500,
            "career_path": "accelerated",
            "db_pensions": [
                {"name": "First", "annual_income_gbp": 4_000, "normal_retirement_age": 60},
                {"name": "Second", "annual_income_gbp": 1_500, "normal_retirement_age": 65},
            ],
            "expense_items": [{"label": "Rent", "amount": 1_000, "frequency": "monthly"}],
            "lump_sums": [{"year": 2090, "amount": 10, "label": "later"}],
        },
    )
    result = get_pension_forecast("steve")
    # What the page sends for these settings: 10% own + 3% employer of 48,000 a month,
    # and retirement spending of 12,000 a year, not the saved 2,500 a month x 12 = 30,000:
    # since leonarduk/NestFeather#11611 a budget kept as expense items is what the household
    # spends, so it sets retirement spending even when a monthly figure is saved (the
    # page's expenses.ts retirementMonthlySpending, mirrored by backend.pension_page's
    # _household_inputs). Here that budget is the one Rent line, 1,000 a month.
    route = _route(
        backend_owner,
        {
            "owner": "steve",
            "death_age": 93,
            "retirement_age": 62,
            "state_pension_annual": 10_000,
            "contribution_monthly": 520,
            "db_pension": ["4000:60", "1500:65"],
            "desired_income_annual": 12_000,
            "investment_growth_pct": 7,
        },
    )
    assert _comparable(result["forecast"]) == _comparable({**route, "assumptions": []})
    saved = result["inputs"]["saved_settings"]
    assert saved["current_salary_annual"] == 48_000
    assert saved["expense_items"][0]["label"] == "Rent"
    assert saved["lump_sums"][0]["year"] == 2090
    assert result["household"]["budget"]["current_monthly_gbp"] == 1_000
    assert result["household"]["isa_savings"]["total_gbp"] == 50_000
    assert result["household"]["cashflow"]
    text = " ".join(result["forecast"]["assumptions"])
    assert "retirement_age: 62 (saved page setting)" in text
    assert "4000.0 GBP a year from 60" in text
    assert "520.0 (saved page setting)" in text
    assert "desired_income_annual: 12000 (the household budget)" in text


def test_page_defaults_and_sources_when_nothing_is_saved(backend_owner, rows):
    result = get_pension_forecast("steve")
    values = result["inputs"]["inputs"]
    assert values["death_age"] == 90
    assert values["state_pension_annual"] == 12_548
    assert values["contribution_monthly"] == 400
    assert values["desired_income_annual"] == 24_000
    assert values["investment_growth_pct"] == 5
    assert set(result["inputs"]["input_sources"].values()) == {"page default"}
    text = " ".join(result["forecast"]["assumptions"])
    assert "death_age: 90 (page default)" in text and "db_pensions: none (page default)" in text
    assert "not advice" in text
    assert result["partner"] is None


def test_arguments_override_saved_settings(backend_owner, rows):
    _save(
        backend_owner,
        "steve",
        {"retirement_age": 62, "db_pensions": [{"name": "A", "annual_income_gbp": 9, "normal_retirement_age": 60}]},
    )
    result = get_pension_forecast(
        "steve",
        retirement_age=64,
        contribution_annual=12_000,
        db_pensions=[{"annual_income_gbp": 100, "normal_retirement_age": 60}],
        db_income_annual=200,
        db_normal_retirement_age=64,
    )
    assert result["forecast"]["retirement_age"] == 64
    assert result["forecast"]["contribution_annual"] == 12_000
    assert result["forecast"]["retirement_income_breakdown"]["defined_benefit_annual"] == 300
    text = " ".join(result["forecast"]["assumptions"])
    assert "retirement_age: 64 (argument)" in text
    none = get_pension_forecast("steve", db_pensions=[])
    assert none["forecast"]["retirement_income_breakdown"]["defined_benefit_annual"] == 0


def test_saved_partner_is_planned_together_and_can_be_left_out(backend_owner, rows):
    _save(backend_owner, "steve", {"partner": "lucy", "household": "couple"})
    together = get_pension_forecast("steve")
    assert together["partner"]["owner"] == "lucy"
    assert together["partner"]["forecast"]["pension_pot_gbp"] == 100_000
    assert together["household"]["isa_savings"]["total_gbp"] == 100_000
    assert len(together["household"]["cashflow"][0]["people"]) == 2
    alone = get_pension_forecast("steve", partner="", include_cashflow=False)
    assert alone["partner"] is None
    assert "cashflow" not in alone["household"]
    assert alone["household"]["income_milestones"]


@pytest.mark.parametrize("saved_partner", ["nobody", "Steve"])  # no such owner; the owner themself
def test_saved_partner_not_an_owner_is_dropped_with_note(backend_owner, rows, saved_partner):
    _save(backend_owner, "steve", {"partner": saved_partner, "household": "couple"})
    result = get_pension_forecast("steve")
    assert result["partner"] is None
    assert result["notes"][0] == "The saved partner is not included: they are not another owner on file."
    assert len(result["household"]["cashflow"][0]["people"]) == 1


@pytest.mark.parametrize(
    "kwargs, message",
    [
        ({"death_age": -1}, "must not be negative"),
        ({"death_age": 90, "contribution_annual": -5}, "must not be negative"),
        ({"death_age": 90, "retirement_age": 101}, "at most 100"),
        ({"death_age": 90, "db_income_annual": 5000}, "together"),
        ({"death_age": 90, "contribution_annual": 1, "contribution_monthly": 1}, "not both"),
        ({"death_age": 60, "retirement_age": 65}, "death_age must exceed retirement_age"),
        ({"death_age": 90, "retirement_age": 30}, "retirement_age must not be before current_age"),
        ({"db_pensions": [{"annual_income_gbp": -1, "normal_retirement_age": 60}]}, "greater than or equal"),
        ({"db_pensions": [{"annual_income_gbp": 1, "normal_retirement_age": 60}] * 21}, "at most 20"),
        ({"partner": "nobody"}, "not another owner"),
        ({"investment_growth_pct": -101}, "investment_growth_pct must be at least -100"),
        ({"investment_growth_pct": MIN_INVESTMENT_GROWTH_PCT - 0.0001}, "investment_growth_pct must be at least"),
    ],
)
def test_bad_inputs_raise_tool_error(backend_owner, rows, kwargs, message):
    with pytest.raises(ToolError, match=message):
        get_pension_forecast("steve", **kwargs)


def test_growth_floor_is_inclusive(backend_owner, rows):
    # Exactly the floor is accepted (the check is `<`, not `<=`); the case just below it is
    # rejected in test_bad_inputs_raise_tool_error.
    result = get_pension_forecast("steve", investment_growth_pct=MIN_INVESTMENT_GROWTH_PCT)
    assert result["forecast"]["pension_pot_gbp"] > 0


def test_blank_owner_is_tool_error(rows):
    with pytest.raises(ToolError, match="owner is required"):
        get_pension_forecast("  ", death_age=90)


def test_unknown_owner_is_tool_error(backend_owner, rows):
    with pytest.raises(ToolError, match="not found"):
        get_pension_forecast("nobody")


def test_owner_without_dob_is_tool_error(backend_owner, rows):
    (backend_owner / "steve" / "person.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ToolError, match="missing or invalid dob"):
        get_pension_forecast("steve")


def test_owner_access_is_checked_when_auth_is_on(backend_owner, rows, monkeypatch):
    monkeypatch.setattr(config, "disable_auth", False)
    for tool in (get_pension_forecast, get_retirement_readiness):
        with pytest.raises(ToolError, match="Not authorized"):
            tool("steve")
    monkeypatch.setattr(pension_tools, "request_identity", lambda: "steve")
    _save(backend_owner, "steve", {"partner": "lucy"})
    result = get_pension_forecast("steve")
    assert result["partner"] is None and "not authorised" in result["notes"][0]
    with pytest.raises(ToolError, match="Not authorized"):
        get_pension_forecast("steve", partner="lucy")


def test_older_backend_is_a_tool_error(monkeypatch):
    monkeypatch.setattr(pension_tools, "household_plan", None)
    with pytest.raises(ToolError, match="no Pension Forecast page support"):
        get_pension_forecast("steve")


def _import_pension_tools_without(monkeypatch, blocked):
    """A fresh import of the pension tools module with the ``blocked`` backend modules missing.

    ``None`` in ``sys.modules`` makes importing that name raise ImportError, as on an
    nestfeather checkout without the module. The copy is loaded under its own name, so
    the module the other tests use is untouched.
    """
    for name in blocked:
        monkeypatch.setitem(sys.modules, name, None)
    spec = importlib.util.spec_from_file_location("pension_tools_on_older_backend", pension_tools.__file__)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _FailingInside:
    """A meta-path finder whose named module is found, but fails while it executes.

    That is a backend module present on disk whose own import breaks (a missing
    dependency, say), as opposed to a module the checkout does not have at all.
    """

    def __init__(self, target, error):
        self.target = target
        self.error = error

    def find_spec(self, fullname, path=None, target=None):
        return importlib.util.spec_from_loader(fullname, self) if fullname == self.target else None

    def create_module(self, spec):
        return None

    def exec_module(self, module):
        raise self.error


@pytest.mark.parametrize("target", ["backend.pension_page.plan", "backend.retirement.history"])
@pytest.mark.parametrize(
    "error",
    [
        ModuleNotFoundError("No module named 'fake_dependency'", name="fake_dependency"),
        ImportError("cannot import name 'thing' from 'fake_dependency'"),
    ],
    ids=["missing-dependency", "other-import-error"],
)
def test_a_failure_inside_a_backend_module_is_not_an_old_backend(monkeypatch, target, error):
    """The narrowed guards re-raise a fault inside the module rather than degrading to a ToolError."""
    parent, _, leaf = target.rpartition(".")
    # Force a fresh execution of the module: drop the loaded copy and the attribute the parent holds.
    monkeypatch.delitem(sys.modules, target, raising=False)
    monkeypatch.delattr(sys.modules[parent], leaf, raising=False)
    monkeypatch.setattr(sys, "meta_path", [_FailingInside(target, error), *sys.meta_path])
    spec = importlib.util.spec_from_file_location("pension_tools_with_broken_dependency", pension_tools.__file__)
    module = importlib.util.module_from_spec(spec)
    with pytest.raises(type(error)) as caught:
        spec.loader.exec_module(module)
    assert caught.value is error


@pytest.mark.parametrize(
    "blocked, forecast_error, readiness_error",
    [
        (
            ["backend.pension_page", "backend.pension_page.plan", "backend.retirement",
             "backend.retirement.history"],
            "no Pension Forecast page support",
            "no retirement readiness store",
        ),
        (["backend.retirement", "backend.retirement.history"], None, "no retirement readiness store"),
        (["backend.common.accounts_root"], "no backend.common.accounts_root", "no backend.common.accounts_root"),
    ],
)  # fmt: skip
def test_server_module_imports_against_an_older_backend(
    monkeypatch, backend_owner, rows, blocked, forecast_error, readiness_error
):
    # An unguarded import of a blocked module fails here, at import, before any tool runs.
    module = _import_pension_tools_without(monkeypatch, blocked)
    if forecast_error is None:  # the forecast does not need the missing module
        assert module.household_plan is not None and module.resolve_accounts_root_from_state is not None
        # Positive path through the copy's own, unpatched _accounts_root and load_all_transactions
        # (both resolve from config.accounts_root), so a dependency on a blocked module reached
        # through either would fail here. It must agree with the normally imported module.
        monkeypatch.setattr(config, "accounts_root", str(backend_owner))
        forecast = module.get_pension_forecast("steve")["forecast"]
        assert forecast["pension_pot_gbp"] > 0
        assert _comparable(forecast) == _comparable(get_pension_forecast("steve")["forecast"])
    else:
        with pytest.raises(ToolError, match=forecast_error):
            module.get_pension_forecast("steve")
    with pytest.raises(ToolError, match=readiness_error):
        module.get_retirement_readiness("steve")


# --- retirement readiness ---------------------------------------------------------


def test_readiness_returns_latest_stored_report_and_trend(backend_owner, monkeypatch, tmp_path):
    store = tmp_path / "readiness"
    store.mkdir()
    monkeypatch.setenv("RETIREMENT_READINESS_URI", str(store))
    empty = get_retirement_readiness("Steve")
    assert empty["owner"] == "steve" and empty["report"] is None and empty["trend"] == []
    runs = [
        {"run_date": day, "headline": {"survival_pct": 90, "income_gbp": income}, "inputs": {"pot_gbp": 1}}
        for day, income in (("2026-01-01", 10), ("2026-04-01", 11))
    ]
    (store / "steve.json").write_text(json.dumps({"runs": runs}), encoding="utf-8")
    result = get_retirement_readiness("steve")
    assert result["report"]["run_date"] == "2026-04-01"
    assert [point["sustainable_income_gbp"] for point in result["trend"]] == [10, 11]
    assert "not advice" in " ".join(result["notes"])
    assert (store / "steve.json").read_text(encoding="utf-8") == json.dumps({"runs": runs})


@pytest.mark.parametrize("owner, message", [(" ", "owner is required"), ("nobody", "not found")])
def test_readiness_bad_owner(backend_owner, owner, message):
    with pytest.raises(ToolError, match=message):
        get_retirement_readiness(owner)


def test_readiness_does_not_reveal_whether_an_owner_exists(backend_owner, monkeypatch):
    # With auth on, an owner the caller may not see and one that does not exist give the same error.
    monkeypatch.setattr(config, "disable_auth", False)
    monkeypatch.setattr(pension_tools, "request_identity", lambda: "steve")
    for owner in ("lucy", "nobody"):
        with pytest.raises(ToolError, match="Not authorized"):
            get_retirement_readiness(owner)


def _data_root(tmp_path, monkeypatch, name):
    """A configured data root holding the steve owner, as a deployment lays it out."""
    data = tmp_path / name
    (data / "accounts" / "steve").mkdir(parents=True)
    (data / "accounts" / "steve" / "person.json").write_text(json.dumps({"dob": DOBS["steve"]}), encoding="utf-8")
    monkeypatch.setattr(config, "data_root", data)
    monkeypatch.setattr(config, "accounts_root", data / "accounts")
    return data


def test_readiness_reads_the_store_the_monitor_writes_and_the_route_reads(monkeypatch, tmp_path):
    # No RETIREMENT_READINESS_URI and no patched accounts root: both the owner directory
    # and the run store come from config, as in a deployment. The store is not under the
    # accounts root; it is <data_root>/retirement_readiness/<owner directory name>.json.
    monkeypatch.delenv("RETIREMENT_READINESS_URI", raising=False)
    monkeypatch.setattr(config, "disable_auth", True)
    monkeypatch.setattr(config, "enforce_owner_access", False, raising=False)
    # history resolves its base from config at each call (history._base), so re-pointing
    # config.data_root between the two writes sends them to different stores.
    elsewhere = _data_root(tmp_path, monkeypatch, "other")
    history.save_run("steve", {"run_date": "2026-01-01", "headline": {"income_gbp": 1}, "inputs": {}})
    data = _data_root(tmp_path, monkeypatch, "data")
    run = {"run_date": "2026-04-01", "headline": {"survival_pct": 95, "income_gbp": 20}, "inputs": {"pot_gbp": 5}}
    history.save_run("steve", run)  # the monitor's write path
    assert (data / "retirement_readiness" / "steve.json").exists()

    result = get_retirement_readiness("STEVE")
    assert result["owner"] == "steve"
    assert result["report"] == run  # not the run stored under the other data root
    assert [point["run_date"] for point in result["trend"]] == ["2026-04-01"]
    app = FastAPI()
    app.include_router(readiness_router)
    with TestClient(app) as client:
        assert client.get("/retirement-readiness/STEVE/latest").json() == result["report"]
        assert client.get("/retirement-readiness/steve/history").json()["trend"] == result["trend"]
    assert (elsewhere / "retirement_readiness" / "steve.json").exists()


def test_response_carries_allowance_view_for_owner_only(backend_owner, rows):
    rows += [
        _contribution("2025-05-01", 800),
        _relief("2025-06-01", 200),
        Transaction(owner="lucy", account="sipp", currency="GBP", type="DEPOSIT", date="2025-05-01",
                    amount_minor=5_000_000, comments="SIPP contribution"),
    ]  # fmt: skip
    result = get_pension_forecast("Steve", death_age=95)
    assert result["owner"] == "steve"
    view = result["annual_allowance"]
    assert _year(view, "2025-2026")["gross_contributions_gbp"] == 1000.0
    assert view["visibility_warning"]
    assert view["assumptions"]


# --- annual allowance / carry forward ---------------------------------------------


def test_allowance_figures_are_labelled_by_tax_year():
    assert annual_allowance_for("2022-2023") == {"annual_allowance_gbp": 40_000.0, "annual_allowance_assumed": False}
    assert annual_allowance_for("2023-2024")["annual_allowance_gbp"] == 60_000.0
    assert annual_allowance_for("2013-2014")["annual_allowance_gbp"] == 50_000.0
    later = annual_allowance_for("2031-2032")
    assert later == {"annual_allowance_gbp": 60_000.0, "annual_allowance_assumed": True}
    with pytest.raises(ValueError):
        annual_allowance_for("2005-2006")
    assert all("-" in label for label in PENSION_ANNUAL_ALLOWANCE_GBP)


def test_view_lists_current_and_three_previous_tax_years():
    view = carry_forward_view([], today=TODAY)
    assert view["current_tax_year"] == "2026-2027"
    assert [row["tax_year"] for row in view["tax_years"]] == ["2023-2024", "2024-2025", "2025-2026", "2026-2027"]
    assert view["carry_forward_from_tax_years"] == ["2023-2024", "2024-2025", "2025-2026"]
    assert view["carry_forward_available_gbp"] == 180_000.0
    assert view["total_headroom_this_tax_year_gbp"] == 240_000.0


def test_carry_forward_arithmetic_across_tax_years():
    txs = [
        _contribution("2023-05-01", 8_000),
        _relief("2023-06-01", 2_000),  # 2023-24: 10,000 gross
        _contribution("2025-04-05", 400),
        _relief("2025-04-05", 100),  # 5 April: still 2024-25, 500 gross
        _contribution("2025-04-06", 1_600),
        _relief("2025-05-01", 400),  # 2025-26: 2,000 gross
        _contribution("2026-04-10", 288),
        _relief("2026-05-10", 72),  # 2026-27 so far: 360 gross
    ]
    view = carry_forward_view(txs, today=TODAY)
    assert _year(view, "2023-2024")["unused_allowance_gbp"] == 50_000.0
    assert _year(view, "2024-2025")["gross_contributions_gbp"] == 500.0
    assert _year(view, "2024-2025")["unused_allowance_gbp"] == 59_500.0
    assert _year(view, "2025-2026")["unused_allowance_gbp"] == 58_000.0
    current = _year(view, "2026-2027")
    assert current["is_current_tax_year"] is True
    assert current["personal_contributions_gbp"] == 288.0
    assert current["tax_relief_gbp"] == 72.0
    assert view["current_year_allowance_remaining_gbp"] == 59_640.0
    assert view["carry_forward_available_gbp"] == 167_500.0
    assert view["total_headroom_this_tax_year_gbp"] == 227_140.0


def test_transfers_in_are_not_contributions():
    txs = [
        _tx(date="2025-07-01", amount_minor=26_493_697, comments="SIPP transfer in (BACS)"),
        _tx(date="2025-07-02", type="TRANSFER_IN", amount_minor=1_000_000),
        _contribution("2025-08-01", 1_000),
    ]
    row = _year(carry_forward_view(txs, today=TODAY), "2025-2026")
    assert row["gross_contributions_gbp"] == 1_000.0
    assert row["transfers_in_gbp_excluded"] == 274_936.97
    assert row["unused_allowance_gbp"] == 59_000.0


def test_salary_sacrifice_only_owner_uses_allowance():
    # Before employer contributions had a category these rows were excluded, overstating headroom.
    txs = [_tx(date=f"2026-{month:02d}-28", amount_minor=500_000, comments="Salary sacrifice contribution")
           for month in (4, 5, 6)]  # fmt: skip
    view = carry_forward_view(txs, today=TODAY)
    current = _year(view, "2026-2027")
    assert current["employer_contributions_gbp"] == 15_000.0
    assert current["gross_contributions_gbp"] == 15_000.0
    assert view["current_year_allowance_remaining_gbp"] == 45_000.0


def test_current_year_excess_uses_earliest_carry_forward_first():
    txs = [_contribution("2026-05-01", 100_000)]  # 40k over the 2026-27 allowance
    view = carry_forward_view(txs, today=TODAY)
    current = _year(view, "2026-2027")
    assert current["excess_over_allowance_gbp"] == 40_000.0
    assert current["excess_not_covered_by_carry_forward_gbp"] == 0.0
    assert _year(view, "2023-2024")["unused_allowance_gbp"] == 20_000.0
    assert _year(view, "2024-2025")["unused_allowance_gbp"] == 60_000.0
    assert view["current_year_allowance_remaining_gbp"] == 0.0
    assert view["carry_forward_available_gbp"] == 140_000.0


def test_earlier_excess_consumes_older_unused_allowance():
    # 2021-22 (40k allowance) has 70k gross: its 30k excess is carried forward from
    # 2018-19 (earliest first). Only the years in range for 2026-27 are reported.
    txs = [_contribution("2021-06-01", 70_000), _contribution("2024-06-01", 100_000)]
    view = carry_forward_view(txs, today=TODAY)
    # 2024-25 is 40k over: it draws on 2021-22 (0 unused), 2022-23 (40k) and stops there.
    assert _year(view, "2024-2025")["excess_not_covered_by_carry_forward_gbp"] == 0.0
    assert _year(view, "2023-2024")["unused_allowance_gbp"] == 60_000.0
    assert view["carry_forward_available_gbp"] == 120_000.0


def test_excess_beyond_carry_forward_is_reported():
    txs = [_contribution("2023-06-01", 300_000)]
    row = _year(carry_forward_view(txs, today=TODAY), "2023-2024")
    assert row["excess_over_allowance_gbp"] == 240_000.0
    assert row["excess_not_covered_by_carry_forward_gbp"] == 240_000.0 - 3 * 40_000.0


def test_disclaimers_and_assumptions_present():
    view = carry_forward_view([], today=TODAY)
    warning = view["visibility_warning"].lower()
    assert "only pension contributions recorded in nestfeather" in warning
    assert "salary sacrifice" in warning and "employer" in warning
    text = " ".join(view["assumptions"]).lower()
    for phrase in ("membership", "tapered annual allowance", "money purchase annual allowance", "not advice"):
        assert phrase in text
    assert view["as_of"] == "2026-10-05"


def test_tools_are_registered_with_descriptions():
    listed = {tool.name: tool for tool in anyio.run(MCPServer.list_tools, tools.mcp)}
    assert "carry" in listed["get_pension_forecast"].description.lower()
    assert "db_pensions" in listed["get_pension_forecast"].input_schema["properties"]
    assert "readiness" in listed["get_retirement_readiness"].description.lower()


# --- planning horizon -------------------------------------------------------------


def test_default_death_age_follows_a_late_retirement_age(backend_owner, rows):
    result = get_pension_forecast("steve", retirement_age=97)
    text = " ".join(result["forecast"]["assumptions"])
    assert "death_age: 98 (a year after retirement" in text
