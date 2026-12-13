"""MCP pension tools: the app's Pension Forecast page, an annual-allowance view and retirement readiness.

``get_pension_forecast`` reproduces ``/pension/forecast`` for an owner's saved
page settings (leonarduk/NestFeather#866). The settings-to-forecast rules, the
partner, household budget, ISA savings and cashflow come from the backend's
``backend.pension_page`` (leonarduk/NestFeather#11563), which shares parity tests
with the page's own code, and the forecasts are ``forecast_for_owner``'s -- the
body of the HTTP route -- after the same owner-access check the route makes.

The annual-allowance view lists, for the current UK tax year and the three before
it, the standard annual allowance (labelled by tax year), the gross contributions
recorded in nestfeather (personal + relief at source + employer, including salary
sacrifice; transfers-in excluded, via
:func:`~nestfeather_advanced.mcp_server.transaction_summary.pension_contributions_by_tax_year`)
and the unused amount available to carry forward. It only sees pensions recorded
in nestfeather, and it says so in every response.

``get_retirement_readiness`` returns the page's readiness card: the stored
reports of ``backend.retirement`` (the monitor is not run here).

Read-only: nothing is written.
"""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional

from backend.auth import request_identity
from backend.common.authz import ensure_owner_access
from backend.common.errors import PermissionDeniedError
from backend.routes.transactions import load_all_transactions
from fastapi import HTTPException
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel, ConfigDict, Field

from nestfeather_advanced.allowances import PENSION_ANNUAL_ALLOWANCE_GBP, annual_allowance_info, current_tax_year
from nestfeather_advanced.mcp_server.transaction_summary import pension_contributions_by_tax_year

# These are nestfeather backend internals, imported in-process (see the README), and
# guarded so that the server still starts against an older nestfeather checkout: a
# missing one only fails the tool that needs it, with a ToolError naming it.
try:
    from backend.pension_page.plan import household_plan
except ModuleNotFoundError as exc:  # an nestfeather backend from before leonarduk/NestFeather#11563
    # Only "the module (or its package) is absent" is the old-backend case; a missing
    # dependency inside it, or an ImportError of another kind, is a real fault and must surface.
    if exc.name not in ("backend.pension_page.plan", "backend.pension_page"):
        raise
    household_plan = None  # type: ignore[assignment]
try:
    from backend.retirement import history
except ModuleNotFoundError as exc:  # an nestfeather backend from before leonarduk/NestFeather#10484
    if exc.name not in ("backend.retirement.history", "backend.retirement"):
        raise
    history = None  # type: ignore[assignment]
try:
    # Public, request-free since leonarduk/NestFeather#11797 (was the private backend.routes._accounts).
    from backend.common.accounts_root import resolve_accounts_root_from_state, resolve_owner_directory
except ModuleNotFoundError as exc:  # an nestfeather backend from before leonarduk/NestFeather#11797
    if exc.name not in ("backend.common.accounts_root", "backend.common"):
        raise
    resolve_accounts_root_from_state = None  # type: ignore[assignment]
    resolve_owner_directory = None  # type: ignore[assignment]

UNAVAILABLE = (
    "the nestfeather backend has no Pension Forecast page support (backend.pension_page, "
    "leonarduk/NestFeather#11563); update the nestfeather checkout"
)
READINESS_UNAVAILABLE = (
    "the nestfeather backend has no retirement readiness store (backend.retirement.history, "
    "leonarduk/NestFeather#10484); update the nestfeather checkout"
)
ACCOUNTS_UNAVAILABLE = (
    "the nestfeather backend has no backend.common.accounts_root (resolve_accounts_root_from_state, "
    "resolve_owner_directory; leonarduk/NestFeather#11797); update the nestfeather checkout"
)
# A growth rate below -100% gives a negative growth factor, which the backend's
# forecast turns into complex numbers and a TypeError.
MIN_INVESTMENT_GROWTH_PCT = -100
MAX_DB_PENSIONS = 20

CARRY_FORWARD_YEARS = 3

# Standard (untapered) UK pension annual allowance per tax year, from the single
# dated table in ``nestfeather_advanced.allowances`` (also used by ``remaining_allowances``).
# Years after the last entry reuse it and are flagged ``annual_allowance_assumed``.
_FIRST_KNOWN_YEAR = min(PENSION_ANNUAL_ALLOWANCE_GBP)

VISIBILITY_WARNING = (
    "Only pension contributions recorded in nestfeather (e.g. a SIPP's statement rows) are counted. "
    "Employer and salary sacrifice contributions count only when recorded as tagged deposits; "
    "workplace schemes and any other pension not recorded here are invisible, so real usage of "
    "each year's allowance may be higher and the unused amounts and carry-forward headroom lower "
    "than shown."
)

ALLOWANCE_ASSUMPTIONS = [
    "Allowance figures are the standard annual allowance for each labelled UK tax year (6 April to 5 April).",
    "Gross contributions = personal contributions + basic-rate tax relief added at source + employer "
    "contributions (including salary sacrifice); transfers-in from other schemes are excluded (they are "
    "not contributions).",
    "Tax relief is counted in the tax year the provider credited it; relief at source is usually credited "
    "weeks after the contribution, so relief for a contribution paid just before 5 April lands in the next "
    "tax year here, whereas the allowance counts it in the year the contribution was paid.",
    "Carry forward requires membership of a registered pension scheme in each earlier year whose unused "
    "allowance is used; that membership is not checked.",
    "The current tax year's allowance is used first, then unused allowance from the earliest of the three "
    "previous years; excess contributions in earlier years are assumed to have used carry forward the same way.",
    "Not modelled: the tapered annual allowance (adjusted income over 260,000), the money purchase annual "
    "allowance (10,000 once flexible benefits have been taken) and defined-benefit pension input amounts.",
    "Information, not advice.",
]


def _tax_year_start(label: str) -> int:
    return int(label.split("-", 1)[0])


def _tax_year_label(start: int) -> str:
    return f"{start}-{start + 1}"


def annual_allowance_for(tax_year: str) -> Dict[str, Any]:
    """Standard annual allowance for ``tax_year`` (``"2025-2026"``) with whether it is assumed."""
    info = annual_allowance_info("pension", tax_year)
    return {"annual_allowance_gbp": info["limit_gbp"], "annual_allowance_assumed": info["assumed"]}


def _consume(unused: Dict[int, float], excess: float, years: Iterable[int]) -> float:
    """Use ``excess`` against ``unused`` in ``years`` order (earliest first); return what is left over."""
    for year in years:
        take = min(unused.get(year, 0.0), excess)
        if take > 0:
            unused[year] -= take
            excess -= take
    return excess


def carry_forward_view(transactions: Iterable[Any], today: Optional[dt.date] = None) -> Dict[str, Any]:
    """Annual allowance use and carry-forward headroom from one owner's transactions.

    ``transactions`` are one owner's ``Transaction``-like rows; pension money in is
    split by :func:`pension_contributions_by_tax_year`. Years from three before the
    earliest recorded pension contribution (or before the first of the four shown)
    up to the current tax year are simulated, so excess contributions in earlier
    years use up earlier unused allowance before the current year's carry forward
    is computed. Years with nothing recorded count as fully unused.
    """
    current = _tax_year_start(current_tax_year(today))
    shown = list(range(current - CARRY_FORWARD_YEARS, current + 1))
    all_years = pension_contributions_by_tax_year(transactions)
    by_year = {label: totals for label, totals in all_years.items() if label[0].isdigit()}
    recorded_starts = [_tax_year_start(label) for label in by_year]
    # Start three years before the earliest recorded contribution, so its excess can draw
    # on those (unrecorded, hence assumed unused) years as carry forward would.
    first = max(min(recorded_starts + [shown[0]]) - CARRY_FORWARD_YEARS, _tax_year_start(_FIRST_KNOWN_YEAR))

    rows: Dict[int, Dict[str, Any]] = {}
    unused: Dict[int, float] = {}
    for year in range(first, current + 1):
        label = _tax_year_label(year)
        totals = by_year.get(label, {})
        allowance = annual_allowance_for(label)
        gross = float(totals.get("gross_contributions_gbp", 0.0))
        limit = allowance["annual_allowance_gbp"]
        unused[year] = max(limit - gross, 0.0)
        excess = max(gross - limit, 0.0)
        uncovered = _consume(unused, excess, range(year - CARRY_FORWARD_YEARS, year))
        rows[year] = {
            "tax_year": label,
            **allowance,
            "personal_contributions_gbp": float(totals.get("personal_contributions_gbp", 0.0)),
            "tax_relief_gbp": float(totals.get("tax_relief_gbp", 0.0)),
            "employer_contributions_gbp": float(totals.get("employer_contributions_gbp", 0.0)),
            "gross_contributions_gbp": round(gross, 2),
            "transfers_in_gbp_excluded": float(totals.get("transfers_in_gbp", 0.0)),
            "other_deposits_gbp_excluded": float(totals.get("other_deposits_gbp", 0.0)),
            "excess_over_allowance_gbp": round(excess, 2),
            "excess_not_covered_by_carry_forward_gbp": round(uncovered, 2),
        }

    previous = shown[:-1]
    for year in shown:
        rows[year]["unused_allowance_gbp"] = round(unused[year], 2)
        rows[year]["is_current_tax_year"] = year == current
    carry_forward = round(sum(unused[year] for year in previous), 2)
    current_remaining = round(unused[current], 2)
    undated = all_years.get("undated")
    return {
        "current_tax_year": _tax_year_label(current),
        "as_of": (today or dt.date.today()).isoformat(),
        "tax_years": [rows[year] for year in shown],
        "current_year_allowance_remaining_gbp": current_remaining,
        "carry_forward_available_gbp": carry_forward,
        "carry_forward_from_tax_years": [_tax_year_label(year) for year in previous],
        "total_headroom_this_tax_year_gbp": round(current_remaining + carry_forward, 2),
        "undated_pension_rows_ignored": (
            sum(undated.get(f"{k}_count", 0) for k in ("personal_contributions", "tax_relief")) if undated else 0
        ),
        "visibility_warning": VISIBILITY_WARNING,
        "assumptions": list(ALLOWANCE_ASSUMPTIONS),
    }


class DbPensionInput(BaseModel):
    """A defined benefit pension, as its latest statement gives it."""

    model_config = ConfigDict(extra="forbid")

    annual_income_gbp: float = Field(ge=0, allow_inf_nan=False)
    normal_retirement_age: int = Field(ge=0, le=100)
    name: str = Field("", max_length=100)


def _check_non_negative(**values: Optional[float]) -> None:
    bad = [f"{name}={value!r}" for name, value in values.items() if value is not None and value < 0]
    if bad:
        raise ValueError(f"must not be negative: {', '.join(bad)}")


def _db_override(
    db_pensions: Optional[List[DbPensionInput]], income: Optional[float], age: Optional[int]
) -> Optional[List[Dict[str, Any]]]:
    """The DB pensions replacing the saved list, or ``None`` when no DB argument was given."""
    if (income is None) != (age is None):
        raise ValueError("db_income_annual and db_normal_retirement_age must be given together")
    if db_pensions is None and income is None:
        return None
    given: List[Any] = list(db_pensions or [])
    if income is not None:
        given.append({"annual_income_gbp": income, "normal_retirement_age": age})
    if len(given) > MAX_DB_PENSIONS:
        raise ValueError(f"at most {MAX_DB_PENSIONS} defined benefit pensions")
    return [DbPensionInput.model_validate(item).model_dump() for item in given]


def _overrides(args: Mapping[str, Any]) -> Dict[str, Any]:
    """Validate the tool's arguments (the route's query bounds) as ``household_plan`` overrides."""
    numbers = (
        "death_age",
        "retirement_age",
        "state_pension_annual",
        "contribution_annual",
        "contribution_monthly",
        "desired_income_annual",
        "db_income_annual",
        "db_normal_retirement_age",
    )
    _check_non_negative(**{name: args[name] for name in numbers})
    # investment_growth_pct may be negative (a falling market): GET /pension/forecast
    # leaves it unbounded and household_plan does not check it, so only the floor below
    # which the backend's arithmetic breaks is enforced here.
    growth = args["investment_growth_pct"]
    if growth is not None and growth < MIN_INVESTMENT_GROWTH_PCT:
        raise ValueError(f"investment_growth_pct must be at least {MIN_INVESTMENT_GROWTH_PCT}, got {growth}")
    if args["retirement_age"] is not None and args["retirement_age"] > 100:
        raise ValueError(f"retirement_age must be at most 100, got {args['retirement_age']}")
    annual, monthly = args["contribution_annual"], args["contribution_monthly"]
    if annual is not None and monthly is not None:
        raise ValueError("give contribution_annual or contribution_monthly, not both")
    if annual is not None:
        monthly = annual / 12
    return {
        "death_age": args["death_age"],
        "retirement_age": args["retirement_age"],
        "state_pension_annual": args["state_pension_annual"],
        "investment_growth_pct": args["investment_growth_pct"],
        "desired_income_annual": args["desired_income_annual"],
        "contribution_monthly": monthly,
        "db_pensions": _db_override(args["db_pensions"], args["db_income_annual"], args["db_normal_retirement_age"]),
    }


def _accounts_root() -> Path:
    # No request here: the backend resolves the configured accounts root from config alone,
    # the same root the HTTP app falls back to (backend.common.accounts_root).
    return resolve_accounts_root_from_state()


def _owner_transactions(owner: str) -> List[Any]:
    return [tx for tx in load_all_transactions() if (tx.owner or "").lower() == owner.lower()]


def _required_owner(tool: str, owner: str) -> str:
    owner = (owner or "").strip()
    if not owner:
        raise ToolError(f"{tool} failed: owner is required; owners come from list_owners")
    return owner


def _input_assumptions(person: Mapping[str, Any]) -> List[str]:
    """One line per forecast input saying its value and where it came from."""
    values, sources = person["inputs"], person["input_sources"]
    lines = []
    for name, source in sources.items():
        value = values[name]
        if name == "db_pensions":
            value = ", ".join(f"{p['annual_income_gbp']} GBP a year from {p['normal_retirement_age']}" for p in value)
        lines.append(f"{name}: {value if value != '' else 'none'} ({source}).")
    return lines


def _forecast_assumptions(person: Mapping[str, Any]) -> List[str]:
    split = person["monthly_contributions"]
    capped = " Percentages were capped at the monthly annual allowance." if split["capped"] else ""
    return [
        *_input_assumptions(person),
        f"Monthly contributions: {split['own']} GBP own + {split['employer']} GBP employer.{capped}",
        "Investment growth is nominal, before charges and inflation.",
        "Starting pot is the current value of the owner's defined contribution accounts recorded in nestfeather.",
        "Information, not advice.",
    ]


def _person_section(person: Mapping[str, Any]) -> Dict[str, Any]:
    forecast = {**person["forecast"], "assumptions": _forecast_assumptions(person)}
    details = {key: value for key, value in person.items() if key not in ("owner", "forecast")}
    return {"forecast": forecast, "inputs": details}


HOUSEHOLD_ASSUMPTIONS = [
    "Cashflow income is take-home salary (2026/27 England, Wales and Northern Ireland tax and National "
    "Insurance, unchanged in later years) while working, then State and defined benefit pensions plus the "
    "pot's annuity-style income; nothing is uprated for inflation.",
    "The household's current spending applies while anyone is working, retirement spending after.",
    "The savings balance starts from today's adult ISA value and earns no return; a year whose spending or "
    "salary is unknown only adds its lump sums.",
    "Information, not advice.",
]


def _plan_response(plan: Mapping[str, Any], include_cashflow: bool) -> Dict[str, Any]:
    own = plan["owner"]
    partner = plan["partner"]
    household = dict(plan["household"])
    if not include_cashflow:
        del household["cashflow"]
    household["assumptions"] = list(HOUSEHOLD_ASSUMPTIONS)
    return {
        "owner": own["owner"],
        **_person_section(own),
        "partner": None if partner is None else {"owner": partner["owner"], **_person_section(partner)},
        "household": household,
        "notes": list(plan["notes"]),
    }


def get_pension_forecast(
    owner: str,
    death_age: Optional[int] = None,
    retirement_age: Optional[int] = None,
    contribution_annual: Optional[float] = None,
    contribution_monthly: Optional[float] = None,
    investment_growth_pct: Optional[float] = None,
    desired_income_annual: Optional[float] = None,
    state_pension_annual: Optional[float] = None,
    db_income_annual: Optional[float] = None,
    db_normal_retirement_age: Optional[int] = None,
    db_pensions: Optional[List[DbPensionInput]] = None,
    partner: Optional[str] = None,
    include_cashflow: bool = True,
) -> Dict[str, Any]:
    """The app's Pension Forecast page for an owner, plus annual allowance and carry-forward headroom.

    With only ``owner`` (from list_owners; needs a dob) it uses the inputs saved
    on the page, and the page's defaults for the rest; any argument overrides
    the owner's saved input, and ``forecast.assumptions`` says where each came
    from. Contributions are the gross GBP total paid into the pot
    (``contribution_annual`` or ``contribution_monthly``, not both).
    The defined benefit pensions are ``db_pensions`` (list of
    {annual_income_gbp, normal_retirement_age, name?}) plus, when given, the
    single ``db_income_annual`` with ``db_normal_retirement_age`` (always
    together): both are combined, and replace the saved defined benefit
    pensions; ``db_pensions=[]`` alone means none, and with neither the saved
    ones are used. ``investment_growth_pct`` may be negative, down to -100.
    ``desired_income_annual`` is the household's retirement spending.
    ``partner`` (another owner) plans them together using the partner's own saved
    inputs; omitted means the saved partner, ``""`` means plan alone.

    Returns ``forecast`` (the ``/pension/forecast`` result: projected pot,
    per-age income, retirement income breakdown, ...), ``inputs`` (values used
    and their sources, saved settings including salary, expense items and lump
    sums, take-home pay, retirement date), ``partner`` (the same for them, or
    null), ``household`` (retirement spending, combined pot, shared budget, ISA
    savings, income milestones and, unless ``include_cashflow`` is false, the
    year-by-year cashflow), ``notes`` and ``annual_allowance``: the owner's
    current UK tax year and the three before it, with recorded gross
    contributions, unused allowance and carry-forward headroom. The allowance
    view only sees pensions recorded in nestfeather and does not model the taper
    or MPAA; read ``visibility_warning`` and ``assumptions``. Read-only.
    Information, not advice.
    """
    args = dict(locals())
    owner = _required_owner("get_pension_forecast", owner)
    if household_plan is None:
        raise ToolError(f"get_pension_forecast failed: {UNAVAILABLE}")
    if resolve_accounts_root_from_state is None:
        raise ToolError(f"get_pension_forecast failed: {ACCOUNTS_UNAVAILABLE}")
    try:
        plan = household_plan(
            owner, _accounts_root(), identity=request_identity(), partner=partner, overrides=_overrides(args)
        )
        response = _plan_response(plan, include_cashflow)
        allowance = carry_forward_view(_owner_transactions(response["owner"]))
    except HTTPException as exc:
        raise ToolError(f"get_pension_forecast failed: {exc.detail}") from exc
    except (PermissionDeniedError, ValueError, FileNotFoundError, RuntimeError) as exc:
        raise ToolError(f"get_pension_forecast failed: {exc}") from exc
    return {**response, "annual_allowance": allowance}


READINESS_NOTES = [
    "These are stored reports from the app's retirement readiness monitor, as of each run_date; this tool "
    "does not run it. Its inputs are its own (settings of the previous run, then its defaults), which can "
    "differ from the saved Pension Forecast page settings.",
    "Information, not advice.",
]


def get_retirement_readiness(owner: str) -> Dict[str, Any]:
    """The retirement readiness card on the Pension Forecast page: the latest stored drawdown test.

    Returns ``report`` (the latest stored run: inputs, headline sustainable
    income, historical-window survival results, changes since the previous run,
    market facts, narrative and caveats; null when none has been stored),
    ``trend`` (one point per stored run) and ``notes``. Read-only: the monitor is
    not run, so check ``report.run_date``. Information, not advice.
    """
    owner = _required_owner("get_retirement_readiness", owner)
    if history is None:
        raise ToolError(f"get_retirement_readiness failed: {READINESS_UNAVAILABLE}")
    if resolve_accounts_root_from_state is None or resolve_owner_directory is None:
        raise ToolError(f"get_retirement_readiness failed: {ACCOUNTS_UNAVAILABLE}")
    try:
        accounts_root = _accounts_root()
        directory = resolve_owner_directory(accounts_root, owner)
        # Access is checked before existence, with the name as given when there is no
        # such owner, so a caller who may not see an owner cannot tell from the error
        # whether it exists ("Not authorized" either way).
        name = owner if directory is None else directory.name
        ensure_owner_access(request_identity(), name, accounts_root)
        if directory is None:
            raise ToolError(f"get_retirement_readiness failed: owner {owner!r} not found")
        # The store is not under the accounts root: history keeps every owner's runs
        # in <RETIREMENT_READINESS_URI or config.data_root/retirement_readiness>/<name>.json,
        # keyed by the owner directory's name. The HTTP route (nestfeather's
        # backend/routes/retirement_readiness.py) and the monitor that writes the runs
        # use the same key and store, so this reads what the page reads.
        runs = history.load_runs(name)
    except (PermissionDeniedError, ValueError, OSError, RuntimeError) as exc:
        raise ToolError(f"get_retirement_readiness failed: {exc}") from exc
    return {
        "owner": name,
        "report": runs[-1] if runs else None,
        "trend": history.trend(runs),
        "notes": list(READINESS_NOTES),
    }


def register_pension_tools(server: Any) -> None:
    """Register the pension tools on ``server``."""

    server.tool()(get_pension_forecast)
    server.tool()(get_retirement_readiness)
