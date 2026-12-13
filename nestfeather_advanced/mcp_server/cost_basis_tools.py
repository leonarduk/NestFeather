"""MCP ``get_cost_basis`` (#217) and ``recompute_cost_basis`` (#218).

``get_cost_basis`` explains one holding's cost basis, its source and how it was reached.
``recompute_cost_basis`` is the one write here: it reruns nestfeather's
derive-from-transactions pass for an account, see :func:`recompute_cost_basis`.

The value and its ``cost_basis_source`` are read from the holding exactly as
``build_owner_portfolio`` enriches it, the builder ``get_portfolio`` and the
nestfeather UI use. They are the displayed numbers, not a recalculation.

The derivation trace walks the same steps with the same backend helpers:

1. ``fill_missing_costs`` (backend.common.portfolio): a holding with no booked
   cost takes a fully known Section 104 pool cost from the account's
   transactions, or else the date its unknown-cost units arrived.
2. ``get_effective_cost_basis_gbp`` (backend.common.holding_utils): a booked
   cost is used as is, or scaled when the instrument has a scaling override
   (pence) and the scaled figure sits closer to the current value. With no
   booked cost, it is derived as ``units *`` the close near the acquisition
   date (``_derived_cost_basis_close_px``), or ``units *`` the current price
   as a last resort, which is tagged ``unknown``.
3. ``enrich_holding`` tags the source; ``_flag_implausible_book_cost`` turns
   ``book`` into ``book_suspect`` when the implied unit cost is out of band.

Step 2 comes from the backend itself: nestfeather's ``get_effective_cost_basis_gbp``
takes a ``trace`` list and appends one entry per decision (leonarduk/NestFeather#11800),
returned here as ``trace.backend_steps`` with ``trace.basis = "backend"`` (see
:func:`_backend_trace`). Step 2 is also replayed here from the same inputs for the
plain-English ``steps``; on an older nestfeather without the keyword that replay is
all there is (``trace.basis = "replayed"``). Either way the result is checked
against the displayed value, and a mismatch is reported as
``trace.consistent = false`` rather than hidden, so the trace can never quietly
disagree with the number the user sees.
"""

from __future__ import annotations

import copy
import functools
import inspect
import logging
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple, TypeVar

from backend.common import holding_utils, instrument_api
from backend.common.accounts_store import resolve_store_without_request
from backend.common.cash_tickers import cash_price_key
from backend.common.data_loader import load_account_record
from backend.common.holdings_rebuild import drop_future_dated, replay_transactions, transaction_quantity
from backend.common.portfolio import build_owner_portfolio, fill_missing_costs
from backend.common.portfolio_loader import ACCOUNT_STEM_KEY, compute_holdings_from_transactions
from backend.common.ticker_utils import canonical_ticker
from backend.data_quality.audit import append_audit
from backend.logging_setup import sanitise_log_value
from backend.timeseries.cache import cache_only
from mcp.server.mcpserver.exceptions import ToolError

# Every value enrich_holding can give cost_basis_source. "estimate" (#10095) and
# "book_suspect" (#8472) come on top of the five named in #217.
COST_BASIS_SOURCES = ("book", "book_suspect", "estimate", "derived", "unknown", "cash", "none")
_TRADE_TYPES = {"BUY", "PURCHASE", "TRANSFER_IN", "SELL", "TRANSFER_OUT", "REMOVAL"}
_PENNY = 0.005

_F = TypeVar("_F", bound=Callable[..., Any])

logger = logging.getLogger(__name__)


def _tool_errors(func: _F) -> _F:
    """Re-raise bad input and missing data as ``ToolError`` so the message reaches the client."""

    @functools.wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return func(*args, **kwargs)
        except (FileNotFoundError, ValueError, RuntimeError) as exc:
            raise ToolError(f"{func.__name__} failed: {exc}") from exc

    return wrapper  # type: ignore[return-value]


# ─────── locating the owner, account and holding ───────


def accounts_root() -> Optional[Path]:
    """The local accounts root the writable store uses, or ``None`` (S3, or the backend default).

    Reads and writes then go to the same place: ``build_owner_portfolio`` and
    ``fill_missing_costs`` take it as ``accounts_root``.
    """
    root = getattr(resolve_store_without_request(), "local_root", None)
    return Path(root) if root else None


def _required(name: str, value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        raise ToolError(f"{name} is required")
    return text


def owner_portfolio(owner: str, root: Optional[Path]) -> Dict[str, Any]:
    """``build_owner_portfolio`` with each account tagged with its file stem; unknown owner is a ToolError."""
    try:
        return build_owner_portfolio(owner, root, include_account_stem=True)
    except FileNotFoundError as exc:
        raise ToolError(f"unknown owner {owner!r}; list_owners gives the valid owners") from exc


def find_account(portfolio: Mapping[str, Any], account: str) -> Dict[str, Any]:
    """The account whose file stem (``isa``) or else ``account_type`` (``ISA``) matches ``account``, any case."""
    accounts = [a for a in portfolio.get("accounts") or [] if isinstance(a, dict)]
    wanted = account.casefold()
    for key in (ACCOUNT_STEM_KEY, "account_type"):
        matches = [a for a in accounts if str(a.get(key) or "").casefold() == wanted]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            break
    names = ", ".join(sorted(str(a.get(ACCOUNT_STEM_KEY) or a.get("account_type")) for a in accounts))
    raise ToolError(
        f"unknown account {account!r} for owner {portfolio.get('owner')!r}; valid accounts: {names or 'none'}"
    )


def _ticker_key(value: Any) -> str:
    return canonical_ticker(str(value or "").strip().upper())


def find_holding(holdings: List[Any], ticker: str, owner: str, account: str) -> Dict[str, Any]:
    """The holding whose canonical ticker matches ``ticker`` (``BP.`` finds ``BP.L``)."""
    key = _ticker_key(ticker)
    for h in holdings:
        if isinstance(h, dict) and _ticker_key(h.get("ticker")) == key:
            return h
    held = sorted({str(h.get("ticker")) for h in holdings if isinstance(h, dict) and h.get("ticker")})
    raise ToolError(f"{owner}/{account} holds no {ticker!r}; held tickers: {', '.join(held) or 'none'}")


# ─────── trace helpers ───────


def _float(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return None if number != number else number  # NaN


def _resolve(full: str) -> Tuple[str, str]:
    """``(symbol, exchange)`` exactly as ``get_effective_cost_basis_gbp`` resolves ``full``."""
    resolved = instrument_api._resolve_full_ticker(full, {})
    symbol, exchange = resolved if resolved else (full.split(".", 1)[0], "L")
    return cash_price_key(full, symbol, exchange)


def _backend_trace(holding: Dict[str, Any], price_hint: Optional[float]) -> Optional[List[Any]]:
    """The backend's own derivation steps, when nestfeather can report them; else ``None``.

    Uses ``get_effective_cost_basis_gbp(h, price_cache, price_hint=None, trace=None)``,
    which appends one ``{"step": ...}`` dict per decision to ``trace``
    (leonarduk/NestFeather#11800). Probed by signature, as ``enrich_holding`` probes
    ``price_hint``, so an nestfeather from before that change still works (``None``).
    """
    helper = holding_utils.get_effective_cost_basis_gbp
    try:
        params = inspect.signature(helper).parameters
    except (TypeError, ValueError):
        return None
    if "trace" not in params:
        return None
    steps: List[Any] = []
    with cache_only():
        helper(copy.deepcopy(holding), {}, price_hint=price_hint, trace=steps)
    return steps


def transactions_document(store: Any, owner: str, stem: str) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
    """``(name, document)`` of the account's ``<name>_transactions.json``, matched to ``stem`` in any case.

    Found by file name, as ``fill_missing_costs`` and the rebuild find it, not by the
    document's ``account_type`` (which may say ``Stocks ISA`` for ``isa``).
    ``(None, None)`` when there is no such file. An exact match wins, else the first in plain
    ``sorted`` (code point) order, so uppercase before lowercase (``ISA`` over ``Isa``); several files
    that differ only in case are logged, as the rest are then ignored.
    """
    suffix = "_transactions.json"
    names = [f[: -len(suffix)] for f in store.list_owner_files(owner) if f.endswith(suffix)]
    matches = sorted(n for n in names if n.casefold() == stem.casefold())
    if not matches:
        return None, None
    chosen = stem if stem in matches else matches[0]
    if len(matches) > 1:
        logger.warning(
            "Several transactions files match %s/%s: %s; using %s_transactions.json",
            sanitise_log_value(owner),
            sanitise_log_value(stem),
            ", ".join(sanitise_log_value(f"{n}{suffix}") for n in matches),
            sanitise_log_value(chosen),
        )
    return chosen, store.read_document(owner, f"{chosen}{suffix}")


def _instrument_transactions(owner: str, stem: str, ticker: str) -> List[Dict[str, Any]]:
    """The account's trades and transfers of ``ticker``, oldest first, as stored."""
    _, doc = transactions_document(resolve_store_without_request(), owner, stem)
    key = _ticker_key(ticker)
    base = key.split(".", 1)[0]
    rows = []
    for tx in (doc or {}).get("transactions") or []:
        if not isinstance(tx, dict) or str(tx.get("type") or "").upper() not in _TRADE_TYPES:
            continue
        tx_key = _ticker_key(tx.get("ticker"))
        # A pool keyed without the exchange suffix (VWRL vs VWRL.L) still explains the holding.
        if tx_key != key and tx_key != base and tx_key.split(".", 1)[0] != base:
            continue
        rows.append(tx)
    rows.sort(key=lambda t: str(t.get("date") or "9999"))
    return rows


def _pool_summary(transactions: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Section 104 pool for these transactions, replayed by the backend's own ``replay_transactions``."""
    # Future-dated rows are left out of current holdings (drop_future_dated), so out of the pool too.
    replay = replay_transactions(drop_future_dated(transactions, warn=False), warn=False)
    position = next(iter(replay.positions.values()), None)
    if position is None:
        return {"units": 0.0, "cost_gbp": None, "unknown_cost_units": 0.0, "unknown_cost_since": None}
    return {
        "units": round(position.units, 8),
        "cost_gbp": round(position.cost, 2) if position.cost_known else None,
        "unknown_cost_units": round(position.unknown_cost_units, 8),
        "unknown_cost_since": position.unknown_cost_since,
    }


def _transaction_rows(transactions: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    keep = ("date", "type", "ticker", "units", "price_gbp", "amount_minor", "fees", "cost_estimate", "comments")
    rows = []
    for tx in transactions:
        row = {k: tx[k] for k in keep if tx.get(k) not in (None, "", False)}
        qty = transaction_quantity(tx)
        if qty is not None:
            row["units"] = qty
        rows.append(row)
    return rows


# ─────── the trace ───────


class _Trace:
    """Collects the structured trace and a plain-English ``steps`` list side by side."""

    def __init__(self) -> None:
        self.data: Dict[str, Any] = {"basis": "replayed", "consistent": True}
        self.steps: List[str] = []

    def step(self, text: str) -> None:
        self.steps.append(text)

    def mismatch(
        self, expected: Optional[float], replayed: Optional[float], by: str = "replaying the derivation"
    ) -> None:
        if expected is None or replayed is None or abs(expected - replayed) > _PENNY:
            self.data["consistent"] = False
            self.step(
                f"WARNING: {by} gives {replayed} but the portfolio shows {expected}; "
                "the backend's cost basis logic has changed since this trace was written, so trust the value, "
                "not the explanation."
            )


def _stored_and_filled(
    owner: str, stem: str, ticker: str, root: Optional[Path]
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """The holding as stored, and as ``fill_missing_costs`` leaves it before enrichment."""
    raw = [h for h in load_account_record(owner, stem, root).holdings if isinstance(h, dict)]
    stored = copy.deepcopy(find_holding(raw, ticker, owner, stem))
    filled_all = copy.deepcopy(raw)
    fill_missing_costs(owner, stem, filled_all, root)
    filled = find_holding(filled_all, ticker, owner, stem)
    return stored, filled


def _trace_transactions(
    trace: _Trace, owner: str, stem: str, ticker: str, stored: Dict[str, Any], filled: Dict[str, Any]
) -> None:
    stored_cost = _float(stored.get("cost_basis_gbp")) or 0.0
    filled_cost = _float(filled.get("cost_basis_gbp")) or 0.0
    transactions = _instrument_transactions(owner, stem, ticker)
    pool = _pool_summary(transactions) if transactions else None
    applied = None
    if stored_cost > 0 and stored.get("cost_basis_source") == "estimate":
        trace.step(f"The account file has an estimated cost of £{stored_cost:,.2f}; a stored cost always wins.")
    elif stored_cost > 0:
        trace.step(f"The account file has a booked cost of £{stored_cost:,.2f}; a booked cost always wins.")
    elif filled_cost > 0:
        applied = "cost"
        trace.step(
            f"The account file has no booked cost, so the fully known transaction pool cost "
            f"£{filled_cost:,.2f} is used ({len(transactions)} transactions)."
        )
    elif filled.get("acquired_date") and not stored.get("acquired_date"):
        applied = "acquired_date"
        trace.step(
            f"The account file has no booked cost and the transactions do not price every unit, so the holding "
            f"is dated {filled['acquired_date']}, when its unknown-cost units arrived."
        )
    elif not transactions:
        trace.step("The account file has no booked cost and no transactions for this instrument.")
    else:
        trace.step("The account file has no booked cost and its transactions do not give one.")
    trace.data["stored"] = {
        "cost_basis_gbp": stored.get("cost_basis_gbp"),
        "acquired_date": stored.get("acquired_date"),
        "cost_basis_source": stored.get("cost_basis_source"),
    }
    trace.data["transactions"] = {
        "applied": applied,
        "pool": pool,
        "rows": _transaction_rows(transactions),
    }


def _trace_book(trace: _Trace, holding: Dict[str, Any], filled: Dict[str, Any], symbol: str, exchange: str) -> None:
    booked = _float(filled.get("cost_basis_gbp")) or 0.0
    shown = _float(holding.get("cost_basis_gbp"))
    scale = holding_utils.get_scaling_override(symbol, exchange, None)
    scaled = scale not in (None, 0, 1)
    choice = "unscaled"
    if scaled and shown is not None and abs(shown - round(booked * scale, 2)) <= _PENNY:
        choice = "scaled"
    trace.data["book"] = {
        "used": True,
        "booked_cost_gbp": round(booked, 2),
        "scaling_override": scale if scaled else None,
        "choice": choice,
    }
    if choice == "scaled":
        trace.step(
            f"{symbol}.{exchange} has a scaling override of {scale}; the scaled cost £{shown:,.2f} is closer to "
            "units x current price than the stored figure, so it is used (a pence figure read as pounds)."
        )
    elif scaled:
        trace.step(f"{symbol}.{exchange} has a scaling override of {scale}, but the stored figure is closer to value.")
    expected = round(booked * scale, 2) if choice == "scaled" else round(booked, 2)
    trace.mismatch(shown, expected)


def _trace_derived(
    trace: _Trace, holding: Dict[str, Any], filled: Dict[str, Any], symbol: str, exchange: str, units: float
) -> None:
    acquired = holding_utils._parse_date(filled.get("acquired_date"))
    price = _float(holding.get("price"))
    shown = _float(holding.get("effective_cost_basis_gbp"))
    close_px = None
    error = None
    if acquired:
        try:
            with cache_only():
                close_px = holding_utils._derived_cost_basis_close_px(symbol, exchange, acquired, {})
        except Exception as exc:  # noqa: BLE001 -- explaining, not valuing: report the failure instead
            error = str(exc)
    derivation: Dict[str, Any] = {"acquired_date": acquired.isoformat() if acquired else None, "units": units}
    if close_px is not None:
        derivation.update(method="acquisition_close", close_px_gbp=close_px)
        trace.step(
            f"Derived: {units:g} units x £{close_px:,.4f}, the close within 2 weekdays of {acquired.isoformat()}."
        )
        trace.mismatch(shown, round(units * close_px, 2))
    elif holding.get("cost_basis_source") == "unknown":
        derivation.update(method="current_price", close_px_gbp=price)
        why = f"no stored close near {acquired.isoformat()}" if acquired else "no acquisition date or transaction pool"
        trace.step(
            f"Guessed: {why}, so cost is units x the current price (£{price:,.4f}). That makes the gain a false "
            "£0.00, so the portfolio reports the gain as unknown."
            if price is not None
            else f"Guessed: {why}."
        )
        trace.mismatch(shown, round(units * price, 2) if price is not None else 0.0)
    else:
        derivation.update(method="none", close_px_gbp=None)
        why = f"no stored close near {acquired.isoformat()}" if acquired else "no acquisition date"
        trace.step(f"No cost could be derived ({why}, and no current price), so the cost basis is 0 and unknown.")
        trace.mismatch(shown, 0.0)
    if error:
        derivation["close_lookup_error"] = error
    trace.data["derivation"] = derivation


def build_trace(
    owner: str, stem: str, ticker: str, holding: Dict[str, Any], root: Optional[Path]
) -> Tuple[Dict[str, Any], List[str]]:
    """The derivation trace for an enriched ``holding`` of ``owner``/``stem``."""
    trace = _Trace()
    source = holding.get("cost_basis_source")
    units = _float(holding.get("units")) or 0.0

    if source == "cash":
        trace.step(
            "Cash: valued at its GBP rate (1.0 for sterling), and its cost basis always equals that value; any "
            "stored cost is ignored."
        )
        trace.data["book"] = {"used": False, "reason": "cash"}
        return trace.data, trace.steps
    if source == "none":
        trace.step("No units held, so there is no cost basis.")
        trace.data["book"] = {"used": False, "reason": "no units"}
        return trace.data, trace.steps

    stored, filled = _stored_and_filled(owner, stem, ticker, root)
    _trace_transactions(trace, owner, stem, ticker, stored, filled)
    symbol, exchange = _resolve(_ticker_key(holding.get("ticker")))
    trace.data["instrument"] = f"{symbol}.{exchange}"

    if source in ("book", "book_suspect", "estimate"):
        _trace_book(trace, holding, filled, symbol, exchange)
        if source == "estimate":
            trace.step(
                f"The cost is an estimate made with 'use current price as cost' on "
                f"{holding.get('cost_basis_estimate_date') or 'an unrecorded date'}, not a recorded purchase price; "
                "the gain since then is real."
            )
        if source == "book_suspect":
            trace.step(
                f"The booked cost implies £{(_float(holding.get('cost_basis_gbp')) or 0) / units:,.4f} per unit, "
                f"over {holding_utils.BOOK_COST_PLAUSIBILITY_BAND:g}x away from the reference price, so it is "
                "flagged suspect and the gain is withheld. Usually the price, not the cost, is wrong (a pence close "
                "read as pounds)."
            )
            trace.data["warning"] = holding.get("cost_basis_warning")
    else:
        trace.data["book"] = {"used": False, "reason": "no booked cost"}
        _trace_derived(trace, holding, filled, symbol, exchange, units)

    backend_steps = _backend_trace({**filled, "ticker": holding.get("ticker")}, _float(holding.get("price")))
    if backend_steps is not None:
        trace.data["basis"] = "backend"
        trace.data["backend_steps"] = backend_steps
        _check_backend_result(trace, holding, backend_steps)
    return trace.data, trace.steps


_TERMINAL_STEPS = ("booked", "derived")


def _check_backend_result(trace: _Trace, holding: Mapping[str, Any], steps: List[Any]) -> None:
    """Flag the trace inconsistent if the backend's own final figure differs from the displayed one.

    The terminal step (``booked``, or ``derived`` at the end of a derivation) holds
    the value ``get_effective_cost_basis_gbp`` returned; it must equal the holding's
    ``effective_cost_basis_gbp``. ``no_units`` has no figure, so nothing is checked.
    Steps with neither (e.g. a renamed final step) fail closed: the trace is marked
    inconsistent rather than passing unchecked.
    """
    shown = _float(holding.get("effective_cost_basis_gbp"))
    named = [s for s in steps if isinstance(s, dict)]
    if shown is None or any(s.get("step") == "no_units" for s in named):
        return
    terminal = [s for s in named if s.get("step") in _TERMINAL_STEPS]
    result = _float(terminal[-1].get("cost_basis_gbp")) if terminal else None
    trace.mismatch(shown, result, by="the backend's own result")


# ─────── the tool ───────


def cost_fields(holding: Mapping[str, Any]) -> Dict[str, Any]:
    """The cost the portfolio's gain is measured from, and its source, for one enriched holding."""
    booked = _float(holding.get("cost_basis_gbp")) or 0.0
    effective = _float(holding.get("effective_cost_basis_gbp"))
    cost = booked if booked > 0 else effective
    return {
        "cost_basis_gbp": None if cost is None else round(cost, 2),
        "cost_basis_source": holding.get("cost_basis_source"),
    }


@_tool_errors
def get_cost_basis(owner: str, account: str, ticker: str) -> Dict[str, Any]:
    """One holding's cost basis, where it came from, and a step-by-step trace of how it was reached.

    Use it when a gain looks wrong (a zero or huge gain) or to ask "what did I
    pay?". ``owner`` from list_owners; ``account`` as in get_account (e.g.
    ``isa``, any case); ``ticker`` as held, e.g. ``VWRL.L``. Values are the ones
    get_portfolio shows.

    Returns ``{owner, account, ticker, as_of, units, cost_basis_gbp,
    cost_per_unit_gbp, cost_basis_source, cost_reliable, market_value_gbp,
    gain_gbp, trace, steps}``. ``cost_basis_source`` is ``book`` (booked, or
    a fully known transaction pool), ``book_suspect`` (booked but implausible,
    gain withheld), ``estimate`` (set from a market price on purpose),
    ``derived`` (units x the close near the acquisition date), ``unknown``
    (units x today's price, a guess: gain withheld), ``cash`` or ``none`` (no
    units). ``steps`` explains the derivation in plain English; ``trace``
    holds the inputs: the stored cost, the transactions and pool, any scaling
    override, the close used. ``trace.consistent`` is false if replaying the
    derivation no longer matches the shown value.
    """
    owner = _required("owner", owner)
    account = _required("account", account)
    ticker = _required("ticker", ticker)
    root = accounts_root()
    portfolio = owner_portfolio(owner, root)
    found = find_account(portfolio, account)
    stem = str(found.get(ACCOUNT_STEM_KEY) or account)
    holding = find_holding(found.get("holdings") or [], ticker, owner, stem)
    units = _float(holding.get("units")) or 0.0
    fields = cost_fields(holding)
    cost = fields["cost_basis_gbp"]
    source = fields["cost_basis_source"]
    trace, steps = build_trace(owner, stem, ticker, holding, root)
    return {
        "owner": portfolio.get("owner", owner),
        "account": stem,
        "ticker": holding.get("ticker"),
        "as_of": portfolio.get("as_of"),
        "units": units,
        **fields,
        "cost_per_unit_gbp": round(cost / units, 6) if cost and units > 0 else None,
        "cost_reliable": cost is not None and cost > 0 and not holding_utils.is_cost_basis_unreliable(source),
        "market_value_gbp": holding.get("market_value_gbp"),
        "gain_gbp": holding.get("gain_gbp"),
        "trace": trace,
        "steps": steps,
    }


# ─────── recompute_cost_basis (#218) ───────

AUDIT_ACTION = "recompute_cost_basis"


def _cost_rows(account: Mapping[str, Any], stored: Any) -> Dict[str, Dict[str, Any]]:
    """Per ticker: units, cost and source as get_portfolio shows them, plus the cost stored in the file.

    The shown cost can already include a transaction-pool fill made in memory (fill_missing_costs),
    so a rebuild that writes that cost to the file changes ``stored_cost_basis_gbp`` alone.
    """
    stored_cost = {
        _ticker_key(h.get("ticker")): _float(h.get("cost_basis_gbp"))
        for h in stored or []
        if isinstance(h, dict) and h.get("ticker")
    }
    rows: Dict[str, Dict[str, Any]] = {}
    for h in account.get("holdings") or []:
        if isinstance(h, dict) and h.get("ticker"):
            rows[str(h["ticker"])] = {
                "units": _float(h.get("units")),
                **cost_fields(h),
                "stored_cost_basis_gbp": stored_cost.get(_ticker_key(h.get("ticker"))),
            }
    return rows


def _diff(before: Dict[str, Dict[str, Any]], after: Dict[str, Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Per ticker, the holdings whose units, cost or source changed; a missing side is ``None``."""
    return [
        {"ticker": t, "before": before.get(t), "after": after.get(t)}
        for t in sorted(set(before) | set(after))
        if before.get(t) != after.get(t)
    ]


def _audit(owner: str, account: str, before: Any, after: Any, extra: Dict[str, Any]) -> Dict[str, Any]:
    """Record the run in nestfeather's admin audit trail (as bot settings and timeseries edits are).

    A run that wrote is already saved, so an audit write that fails (``OSError``) is reported, not
    raised. Nothing else is caught: the entry is built from JSON-loaded documents and plain floats and
    strings, so a ``TypeError`` from ``append_audit`` would be a bug to see, not a failure to absorb.
    """
    logger.info(
        "recompute_cost_basis %s/%s: wrote=%s, %s holdings changed",
        sanitise_log_value(owner),
        sanitise_log_value(account),
        sanitise_log_value(extra.get("written")),
        sanitise_log_value(len(extra.get("changes") or [])),
    )
    try:
        entry = append_audit(
            action=AUDIT_ACTION,
            issue_id=f"cost_basis:{owner}/{account}",
            entity={"owner": owner, "account": account},
            before=before,
            after=after,
            actor="mcp",
            extra=extra,
        )
    except OSError as exc:
        logger.error(
            "Failed to audit recompute_cost_basis for %s/%s: %s",
            sanitise_log_value(owner),
            sanitise_log_value(account),
            sanitise_log_value(exc),
        )
        return {"recorded": False, "error": str(exc)}
    return {"recorded": True, "id": entry["id"], "timestamp": entry["timestamp"]}


@_tool_errors
def recompute_cost_basis(owner: str, account: str, confirm: bool = False) -> Dict[str, Any]:
    """Rebuild one account's holdings and cost basis from its transactions; requires ``confirm=true``.

    Writes the account's holdings file, the same rebuild nestfeather runs after a
    transaction is saved: Section 104 pool cost per instrument, carrying forward
    what transactions cannot give (e.g. the cost of transferred-in units). Use
    get_cost_basis first to see why a cost is wrong; this helps when holdings
    are stale against the transactions, not when transactions lack prices.
    Off by default (admin config). Running it again with nothing new changes
    nothing.

    Returns ``{owner, account, written, changes, unchanged, audit}``.
    ``changes`` lists each ticker whose ``units``, ``cost_basis_gbp`` or
    ``cost_basis_source`` (as get_portfolio shows them) or
    ``stored_cost_basis_gbp`` (the cost in the file) changed, as ``{ticker,
    before, after}``; ``written`` is false when the file already matched.
    """
    owner = _required("owner", owner)
    account = _required("account", account)
    if confirm is not True:
        raise ToolError(
            "recompute_cost_basis rewrites the account's holdings file; call get_cost_basis to check first, then "
            "call again with confirm=true. Nothing was changed."
        )
    store = resolve_store_without_request()
    if getattr(store, "is_global", False):
        raise ToolError("the accounts root is the read-only shared demo dataset; nothing was changed")
    root = accounts_root()
    found = find_account(owner_portfolio(owner, root), account)
    stem = str(found.get(ACCOUNT_STEM_KEY) or account)
    portfolio_before = found

    name, tx_data = transactions_document(store, owner, stem)
    if name is None:
        raise ToolError(f"{owner}/{stem} has no transactions file, so there is nothing to derive cost basis from")
    if tx_data is None:
        raise ToolError(f"{owner}/{stem}'s transactions file could not be read; nothing was changed")
    # The file the backend's rebuild reads and writes: both stores' rebuild_portfolio write
    # <account.lower()>.json, whatever the transactions file's case (ISA_transactions.json -> isa.json).
    holdings_file = f"{name.lower()}.json"
    existing = store.read_document(owner, holdings_file)
    rebuilt = compute_holdings_from_transactions(tx_data, owner, name, existing)
    old_holdings = (existing or {}).get("holdings")
    before = _cost_rows(portfolio_before, old_holdings)
    written = old_holdings != rebuilt["holdings"]
    if written:
        # The backend's own write path: rebuilds the same way, then refreshes its caches.
        store.rebuild_portfolio(owner, name)
        # Read-after-write: S3 has given strong read-after-write consistency since Dec 2020, and the
        # local store writes the file synchronously, so this read sees the rebuild or nothing was saved.
        saved = store.read_document(owner, holdings_file) or {}
        if saved.get("holdings") != rebuilt["holdings"]:
            raise RuntimeError(f"the rebuild of {owner}/{stem} did not save; the holdings file is unchanged or partial")

    after = _cost_rows(find_account(owner_portfolio(owner, root), stem), rebuilt["holdings"])
    changes = _diff(before, after)
    audit = _audit(
        owner,
        stem,
        {"holdings": old_holdings},
        {"holdings": rebuilt["holdings"]},
        {"kind": "cost_basis_recompute", "written": written, "changes": changes},
    )
    return {
        "owner": owner,
        "account": stem,
        "written": written,
        "changes": changes,
        "unchanged": sum(1 for t in set(before) & set(after) if before[t] == after[t]),
        "audit": audit,
    }


def register_cost_basis_tools(server: Any) -> None:
    """Register ``get_cost_basis`` and ``recompute_cost_basis`` on ``server``.

    ``recompute_cost_basis`` is registered like any tool; ``SwitchableMCPServer``
    keeps it hidden until the admin config switches it on (``DEFAULT_OFF_TOOLS``).
    """
    server.tool()(get_cost_basis)
    server.tool()(recompute_cost_basis)
