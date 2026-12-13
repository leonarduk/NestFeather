"""MCP ``get_investment_plan`` tool: the owner's plan record, drift against it and staleness (#557).

The plan is the owner's own record (leonarduk/NestFeather#9547) at
``<data_root>/plans/<owner>.json``: target mix, vehicles, assumptions, decisions,
open questions, dated evidence and review triggers. It is loaded and validated by
``backend.common.investment_plan``; this module never parses the file itself.

Drift is the Rebalance page's own computation: the plan target becomes an
``AllocationPolicy`` (``parse_policy``) and ``backend.common.rebalance_plan``
buckets the holdings and computes ``class_drift``, so percentages match that page
for the same targets. On a backend with sub-asset classes
(leonarduk/NestFeather#9543, ``rebalance_plan.split_classes``) a plan that targets
``long_gilts``/``short_gilts``/``gold`` gets drift per sub-class, as the page
would. The plan is put in the policy's vocabulary by the backend's own
``rebalance_weights`` (leonarduk/NestFeather#9680), as the Rebalance page does, so
``equity`` beside ``small_cap_value`` is targeted as ``broad_equity``. On a backend
without sub-asset classes, or one without ``rebalance_weights`` where a plan class
is one the page cannot target, plan classes are rolled up to their parent asset
class (:meth:`InvestmentPlan.parent_weights`) and ``data_notes`` says why.

The tool is registered even on an nestfeather backend without the plan module
(leonarduk/NestFeather#9547), so the tool list does not depend on the backend
version; it then fails with a ``ToolError`` saying the backend needs updating.

The plan's optional investor ``profile`` (leonarduk/NestFeather#9760: risk
tolerance, capacity for loss, goals with purpose and target date) is surfaced
with a derived ``horizon``: the owner's age from ``person.json`` ``dob`` and
years to each dated goal, computed by the backend's ``profile_horizon`` so the
figures match ``GET /plans/{owner}``. These are the owner's stated facts; no
suitability score or recommendation is derived from them.

Read-only: nothing is written.
"""

from __future__ import annotations

import datetime as dt
import functools
from typing import Any, Callable, Dict, FrozenSet, List, Optional, Tuple, TypeVar

from backend.common.allocation_policy import AllocationPolicy, parse_policy
from backend.common.data_loader import load_person_meta
from backend.common.instrument_classification import ASSET_CLASS_LABELS, ASSET_CLASSES
from backend.common.pension import _age_from_dob
from backend.common.portfolio import build_owner_portfolio
from backend.common.rebalance_plan import UNCLASSIFIED, bucket_holdings, class_drift
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import ValidationError

try:
    from backend.common.investment_plan import PLAN_CLASS_PARENT, InvestmentPlan, PlanNotFoundError, load_plan
    from backend.common.investment_plan import vehicle_warnings as plan_vehicle_warnings
except ImportError:  # an nestfeather backend from before leonarduk/NestFeather#9547
    PLAN_CLASS_PARENT = {}
    InvestmentPlan = PlanNotFoundError = load_plan = plan_vehicle_warnings = None  # type: ignore[assignment,misc]

try:
    from backend.common.investment_plan import profile_horizon
except ImportError:  # a backend from before leonarduk/NestFeather#9760: no investor profile
    profile_horizon = None  # type: ignore[assignment]

try:
    from backend.common.investment_plan import rebalance_weights
except ImportError:  # a backend from before leonarduk/NestFeather#9680: no plan-to-policy mapping
    rebalance_weights = None  # type: ignore[assignment]

try:
    from backend.common.rebalance_plan import split_classes
    from backend.common.sub_asset_class import SUB_ASSET_CLASS_PARENT
except ImportError:  # a backend from before leonarduk/NestFeather#9543: no sub-asset classes
    split_classes = None  # type: ignore[assignment]
    SUB_ASSET_CLASS_PARENT = {}

try:
    from backend.common.sub_asset_class import REMAINDER_SUB_CLASS
except ImportError:  # a backend from before leonarduk/NestFeather#9653: no remainder sub-class
    REMAINDER_SUB_CLASS = {}

UNAVAILABLE = (
    "the nestfeather backend has no investment plan support (backend.common.investment_plan, "
    "leonarduk/NestFeather#9547); update nestfeather to use this tool"
)

#: Evidence whose newest ``as_of`` is older than this makes the plan stale.
EVIDENCE_STALE_AFTER_DAYS = 180
ASSET_CLASS_BASIS = "asset_class"
SUB_CLASS_BASIS = "sub_asset_class"

ROLLED_UP_NOTE = (
    "Drift is at top-level asset classes: plan classes are summed into their parent (e.g. long_gilts, "
    "intermediate_gilts and short_gilts into bond; gold into commodity) because {reason}."
)
NO_SUB_CLASSES = "this nestfeather backend has no sub-asset classes (leonarduk/NestFeather#9543)"
PAGE_PARITY_NOTE = "Current weights and drift are computed as on the Rebalance page for the same targets."
NO_PROFILE_SUPPORT = (
    "This nestfeather backend has no investor profile (leonarduk/NestFeather#9760), so horizon is not "
    "reported; update nestfeather."
)

_F = TypeVar("_F", bound=Callable[..., Any])


def _tool_errors(func: _F) -> _F:
    """Re-raise bad input and malformed plans as ``ToolError`` so the message reaches the client."""

    @functools.wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return func(*args, **kwargs)
        except ValueError as exc:  # includes pydantic.ValidationError and json.JSONDecodeError
            raise ToolError(f"{func.__name__} failed: {exc}") from exc

    return wrapper  # type: ignore[return-value]


def _validation_problems(exc: ValueError) -> str:
    """One line per pydantic error (``target.0.class: ...``) instead of its multi-line dump."""

    if not isinstance(exc, ValidationError):
        return str(exc)
    problems = []
    for error in exc.errors():
        where = ".".join(str(part) for part in error.get("loc") or ())
        message = str(error.get("msg") or "").removeprefix("Value error, ")
        problems.append(f"{where}: {message}" if where else message)
    return "; ".join(problems)


def _drift_policy(plan: InvestmentPlan) -> Tuple[AllocationPolicy, Optional[str]]:
    """The plan target as a Rebalance policy, and why it was rolled up to top-level classes (or None).

    On a backend with ``rebalance_weights`` (leonarduk/NestFeather#9680) the plan is
    put in the policy's vocabulary exactly as the Rebalance page does (e.g.
    ``equity`` beside ``small_cap_value`` becomes ``broad_equity``), so every key
    is one the policy accepts and any policy error is a real one, raised. On an
    older backend the plan is targeted as it stands when the page knows every
    class key (an asset class or a #9543 sub-class), else rolled up; the check is
    on the backend's vocabulary, not its error text.
    """

    if split_classes is None:
        return parse_policy({"targets": plan.parent_weights()}), NO_SUB_CLASSES
    if rebalance_weights is not None:
        return parse_policy({"targets": rebalance_weights(plan)}), None
    page_keys = set(ASSET_CLASSES) | set(SUB_ASSET_CLASS_PARENT)
    untargetable = [key for key in plan.target_weights() if key not in page_keys]
    if not untargetable:
        return parse_policy({"targets": plan.target_weights()}), None
    reason = f"the Rebalance page cannot target {', '.join(untargetable)} on its own"
    return parse_policy({"targets": plan.parent_weights()}), reason


def _policy_key(plan_class: str, targets: Dict[str, float]) -> Optional[str]:
    """The policy target a plan class is counted in: itself, its remainder sub-class
    (``equity`` -> ``broad_equity``) or its parent asset class when rolled up."""

    if plan_class in targets:
        return plan_class
    remainder = REMAINDER_SUB_CLASS.get(plan_class)
    if remainder in targets:
        return remainder
    return PLAN_CLASS_PARENT.get(plan_class)


def _plan_classes(plan: InvestmentPlan, key: str, policy: AllocationPolicy) -> List[str]:
    """Plan target classes counted in drift row ``key``: the key itself, or those folded into it."""

    return [row.asset_class for row in plan.target if _policy_key(row.asset_class, policy.targets) == key]


def _row(plan: InvestmentPlan, drift_row: Dict[str, Any], policy: AllocationPolicy) -> Dict[str, Any]:
    key = drift_row["asset_class"]
    return {
        "class": key,
        "parent": drift_row.get("parent"),
        "label": drift_row["label"],
        "plan_classes": _plan_classes(plan, key, policy),
        "target_pct": drift_row["target_pct"],
        "current_pct": drift_row["current_pct"],
        "drift_pp": drift_row["drift_pct"],
        "value_gbp": drift_row["current_value"],
    }


def drift_report(plan: InvestmentPlan, portfolio: Dict[str, Any]) -> Dict[str, Any]:
    """Current vs plan weight per Rebalance-page bucket: ``class_drift`` for the plan's target.

    ``drift_pp`` is current minus target in percentage points (positive =
    overweight). Classes held but not in the plan get a 0 target, as on the page.
    Rows without a target -- a split class's holdings with no sub-class, and
    unclassified holdings, which the page reports separately -- have null
    ``target_pct`` and ``drift_pp``; with them the weights sum to 100.
    """

    policy, rolled_up_because = _drift_policy(plan)
    split: FrozenSet[str] = split_classes(policy) if split_classes is not None else frozenset()
    holdings = bucket_holdings(portfolio, split) if split else bucket_holdings(portfolio)
    rows = [_row(plan, row, policy) for row in class_drift(holdings, policy)]
    unclassified = holdings.class_total(UNCLASSIFIED)
    if unclassified > 0:
        total = holdings.total
        rows.append(
            {
                "class": UNCLASSIFIED,
                "parent": None,
                "label": "Unclassified",
                "plan_classes": [],
                "target_pct": None,
                "current_pct": round(unclassified / total * 100.0, 2) if total > 0 else 0.0,
                "drift_pp": None,
                "value_gbp": round(unclassified, 2),
            }
        )
    notes = [PAGE_PARITY_NOTE]
    if rolled_up_because:
        notes.insert(0, ROLLED_UP_NOTE.format(reason=rolled_up_because))
    for asset_class in sorted(split):
        value = holdings.class_total(asset_class)
        if value > 0:
            notes.append(
                f"£{value:,.2f} of {ASSET_CLASS_LABELS.get(asset_class, asset_class)} holdings "
                f"({', '.join(holdings.class_tickers(asset_class))}) have no sub-class: they are the "
                f"'{asset_class}' row, with no target, and not in any sub-class's drift."
            )
    if holdings.unpriced:
        notes.append(
            "Unpriced holdings are left out of current weights, as on the Rebalance page: "
            f"{', '.join(holdings.unpriced)}."
        )
    if unclassified > 0:
        notes.append("Some holdings have no asset class; they are the 'unclassified' row, with no target.")
    return {
        "basis": SUB_CLASS_BASIS if split else ASSET_CLASS_BASIS,
        "portfolio_as_of": portfolio.get("as_of"),
        "total_value_gbp": round(holdings.total, 2),
        "max_abs_drift_pp": max((abs(r["drift_pp"]) for r in rows if r["drift_pp"] is not None), default=0.0),
        "rows": rows,
        "notes": notes,
    }


def staleness(plan: InvestmentPlan, today: dt.date) -> Dict[str, Any]:
    """Stale when ``review.next_review`` has passed or the newest evidence is over 180 days old."""

    reasons: List[str] = []
    notes: List[str] = []
    next_review = plan.review.next_review
    if next_review is None:
        notes.append("The plan sets no review.next_review date.")
    elif next_review < today:
        reasons.append(f"review.next_review {next_review.isoformat()} passed {(today - next_review).days} days ago")
    newest = max((e.as_of for e in plan.evidence), default=None)  # as_of is required by the model
    evidence_age = (today - newest).days if newest else None
    if newest is None:
        notes.append("The plan records no evidence.")
    elif evidence_age > EVIDENCE_STALE_AFTER_DAYS:
        reasons.append(
            f"newest evidence is from {newest.isoformat()}, {evidence_age} days ago "
            f"(over {EVIDENCE_STALE_AFTER_DAYS})"
        )
    return {
        "stale": bool(reasons),
        "stale_reasons": reasons,
        "next_review": next_review.isoformat() if next_review else None,
        "days_until_review": (next_review - today).days if next_review else None,
        "newest_evidence_as_of": newest.isoformat() if newest else None,
        "evidence_age_days": evidence_age,
        "notes": notes,
    }


def _owner_dob(owner: str) -> Optional[str]:
    """``person.json`` ``dob`` (``YYYY-MM-DD``), or None when unrecorded or unreadable."""

    return load_person_meta(owner).get("dob") or None  # load_person_meta returns {} on any failure


def _age_note(owner: str) -> str:
    return f"No dob is recorded in person.json for {owner}, so age is unknown."


def horizon_report(owner: str, plan: InvestmentPlan, today: dt.date) -> Tuple[Optional[Dict[str, Any]], List[str]]:
    """``({age, goals: [{index, name, years_to_goal}]}, notes)`` for ``plan``; None on a pre-#9760 backend.

    Derived, never stored: ``age`` from ``person.json`` ``dob`` and
    ``years_to_goal`` (one decimal, negative once passed) for goals with a
    ``target_date``, ``index`` being the goal's position in ``profile.goals``.
    """

    if profile_horizon is None:
        return None, [NO_PROFILE_SUPPORT]
    horizon = profile_horizon(plan, _owner_dob(owner), today)
    notes = []
    if horizon["age"] is None:
        notes.append(_age_note(owner))
    goals = plan.profile.goals if plan.profile else []
    undated = [goal.name for goal in goals if goal.target_date is None]
    if undated:
        notes.append(f"Goals without a target_date have no years_to_goal: {', '.join(undated)}.")
    return horizon, notes


def plan_report(
    owner: str,
    plan: InvestmentPlan,
    portfolio: Optional[Dict[str, Any]],
    today: dt.date,
    portfolio_error: str = "",
) -> Dict[str, Any]:
    """The ``get_investment_plan`` reply for a loaded ``plan``; ``portfolio`` None when it could not be built."""

    stale = staleness(plan, today)
    data_notes = list(stale.pop("notes"))
    drift = None
    if portfolio is None:
        reason = f" ({portfolio_error})" if portfolio_error else ""
        data_notes.append(f"No portfolio could be built for {owner}{reason}, so drift is not reported.")
    else:
        drift = drift_report(plan, portfolio)
        data_notes.extend(drift.pop("notes"))
    warnings = plan_vehicle_warnings(plan)
    if warnings:
        data_notes.append("Vehicle tickers without instrument metadata: " + "; ".join(warnings) + ".")
    record = plan.to_dict()
    horizon, horizon_notes = horizon_report(owner, plan, today)
    data_notes.extend(horizon_notes)
    return {
        "owner": owner,
        "as_of": today.isoformat(),
        "plan_recorded": True,
        "plan": record,
        # Also top level so the agent need not dig for it; None when the plan records no profile.
        "profile": record.get("profile"),
        "horizon": horizon,
        "drift": drift,
        **stale,
        "data_notes": data_notes,
    }


def _no_plan(owner: str, today: dt.date) -> Dict[str, Any]:
    # Age still matters without a plan: it is the one horizon fact recorded outside it.
    age = _age_from_dob(_owner_dob(owner), today)
    return {
        "owner": owner,
        "as_of": today.isoformat(),
        "plan_recorded": False,
        "plan": None,
        "profile": None,
        "horizon": {"age": int(age) if age is not None else None, "goals": []},
        "drift": None,
        "stale": None,
        "stale_reasons": [],
        "next_review": None,
        "days_until_review": None,
        "newest_evidence_as_of": None,
        "evidence_age_days": None,
        "message": (
            f"No investment plan recorded for {owner}. The owner can record one in the app (Rebalance page); "
            "until then use get_allocation for the current mix and do not assume a target, risk tolerance "
            "or goal."
        ),
        "data_notes": [] if age is not None else [_age_note(owner)],
    }


def _portfolio(owner: str) -> Tuple[Optional[Dict[str, Any]], str]:
    """``(portfolio, "")``, or ``(None, why)`` when it cannot be built: drift is optional, the plan is not."""

    try:
        # Rebalance drift keys accounts by file stem (leonarduk/NestFeather#9579).
        return build_owner_portfolio(owner, include_account_stem=True), ""
    except (OSError, ValueError, KeyError, TypeError) as exc:  # no, unreadable or malformed account files
        return None, str(exc)


@_tool_errors
def get_investment_plan(owner: str) -> Dict[str, Any]:
    """The owner's own investment plan, current drift against its target, and whether it is due for review.

    Call this first when reviewing an owner's portfolio ("review my portfolio",
    "am I on track?", "should I rebalance?") or comparing their allocation with
    any target or model mix ("how far am I from 60/40 / Golden Butterfly / All
    Weather?", "what's my drift?"), alongside get_allocation. A tool error means
    the plan could not be read, not that none is recorded; only
    ``plan_recorded: false`` means no plan. The plan
    is the owner's record of their target mix, chosen vehicles, assumptions,
    decisions (with the alternatives they rejected), open questions, dated
    evidence and review triggers. Treat the decisions as the owner's: report
    drift against them and raise open questions, rather than re-deriving or
    overriding the target. Evidence is dated, so re-check any figure older than
    the review date before relying on it. ``owner`` is a slug from list_owners.

    Also call it for the owner's risk tolerance, capacity for loss, age and
    time horizon, and what each pot of money is for (retirement, education,
    house deposit, ...): those live in the plan's ``profile``.

    Returns ``{owner, as_of, plan_recorded, plan, profile, horizon, drift,
    stale, stale_reasons, next_review, days_until_review,
    newest_evidence_as_of, evidence_age_days, data_notes}``. ``plan`` is the
    stored record (``target`` as ``[{class, weight_pct}]``, ``vehicles``,
    ``assumptions``, ``decisions``, ``open_questions``, ``evidence``,
    ``review``, ``profile``, ``disclaimer``).
    ``profile`` (also inside ``plan``; null when none is recorded) is the
    owner's own statement: ``risk_tolerance`` and ``capacity_for_loss`` as
    ``{level: low|medium|high, note}``, and ``goals`` as ``[{name, purpose,
    target_date, amount_gbp, priority, note}]`` with ``purpose`` one of
    retirement, education, house_deposit, income, general_wealth, other.
    Any of these may be absent. ``horizon`` is derived, not stored:
    ``{age, goals: [{index, name, years_to_goal}]}`` -- ``age`` is the
    owner's current age from their recorded date of birth (null if none),
    and ``years_to_goal`` (one decimal, negative once passed) is given for
    each goal with a ``target_date``, ``index`` being its position in
    ``profile.goals``. Use the profile and horizon to relate the allocation
    to each goal's time frame, quoting them as the owner's stated facts; do
    not score suitability or turn them into a recommendation. With no
    profile, say the owner has not recorded one rather than assuming a
    long horizon.
    ``drift`` is ``{basis, portfolio_as_of, total_value_gbp, max_abs_drift_pp,
    rows}``, one row per class held or targeted: ``{class, parent, label,
    plan_classes, target_pct, current_pct, drift_pp, value_gbp}``, with
    ``drift_pp`` = current minus target in percentage points (positive =
    overweight); ``max_abs_drift_pp`` is the largest over rows with a target.
    Drift is computed as on the Rebalance page. ``basis`` is
    ``sub_asset_class`` when the plan's gilt/gold sub-classes are compared one
    by one (``parent`` names their asset class), else ``asset_class``:
    sub-classes summed into their parent (bond, commodity), listed in
    ``plan_classes``, with the reason in ``data_notes``. Rows with null
    ``target_pct``/``drift_pp`` hold holdings with no sub-class or no asset
    class. ``stale`` is true when ``review.next_review`` has passed or the
    newest evidence is over 180 days old, with the reasons in
    ``stale_reasons``; say so before using the plan. ``data_notes`` explains
    gaps and limits; quote them.

    With no plan recorded, ``plan_recorded`` is false, ``plan``, ``profile``,
    ``drift`` and ``stale`` are null, ``horizon`` gives the age only, and
    ``message`` says so: do not invent a target. A plan
    file that fails validation is an error naming the problem. The plan is the
    owner's own decisions; analysis attached to it is information, not advice.
    """

    owner = (owner or "").strip()
    if not owner:
        raise ValueError("owner is required; owner slugs come from list_owners")
    if load_plan is None:
        raise ValueError(UNAVAILABLE)
    today = dt.date.today()
    try:
        plan = load_plan(owner)
    except PlanNotFoundError:
        return _no_plan(owner, today)
    except ValueError as exc:
        raise ValueError(f"could not load the investment plan for {owner}: {_validation_problems(exc)}") from exc
    except OSError as exc:  # e.g. the plan file is unreadable
        raise ValueError(f"could not read the investment plan for {owner}: {exc}") from exc
    portfolio, portfolio_error = _portfolio(owner)
    return plan_report(owner, plan, portfolio, today, portfolio_error)


def register_plan_tools(server: Any) -> None:
    """Register ``get_investment_plan`` on ``server``."""

    server.tool()(get_investment_plan)
