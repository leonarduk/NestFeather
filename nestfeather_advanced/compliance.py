from __future__ import annotations

import json
import logging
import threading
from collections import Counter, defaultdict
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from backend.common.approvals import is_approval_valid, load_approvals
from backend.common.cash_tickers import is_cash_ticker
from backend.common.data_loader import resolve_paths
from backend.common.instruments import get_instrument_meta
from backend.common.path_utils import safe_join
from backend.common.user_config import UserConfig, load_user_config
from backend.config import config
from backend.logging_setup import sanitise_log_value

logger = logging.getLogger(__name__)


def _default_settings_payload() -> Dict[str, Any]:
    """Build default settings for newly created owners."""

    payload: Dict[str, Any] = {}
    if config.hold_days_min is not None:
        payload["hold_days_min"] = config.hold_days_min
    else:
        payload["hold_days_min"] = 0

    if config.max_trades_per_month is not None:
        payload["max_trades_per_month"] = config.max_trades_per_month
    else:
        payload["max_trades_per_month"] = 0

    if config.approval_exempt_types:
        payload["approval_exempt_types"] = config.approval_exempt_types
    else:
        payload["approval_exempt_types"] = []

    if config.approval_exempt_tickers:
        payload["approval_exempt_tickers"] = config.approval_exempt_tickers
    else:
        payload["approval_exempt_tickers"] = []

    return payload


def _ensure_owner_scaffold(owner: str, owner_dir: Path) -> None:
    """Create the default directory and files for ``owner`` if absent."""

    owner_dir.mkdir(parents=True, exist_ok=True)

    defaults: Dict[str, Dict[str, Any]] = {
        "settings.json": _default_settings_payload(),
        "approvals.json": {"approvals": []},
        "person.json": {
            "dob": "",
            "email": "",
            "full_name": "",
            "owner": owner,
            "holdings": [],
            "viewers": [],
        },
        f"{owner}_transactions.json": {
            "account_type": "brokerage",
            "transactions": [],
        },
    }

    for filename, payload in defaults.items():
        try:
            path = safe_join(owner_dir, filename)
        except ValueError:
            logger.warning("skipping invalid scaffold filename: path traversal detected")
            continue
        if path.exists():
            continue
        try:
            path.write_text(json.dumps(payload, indent=2, sort_keys=True))
        except OSError:
            logger.warning("failed to create default scaffold file")


# Transaction types that count as a trade for the monthly trade limit. PURCHASE
# is the legacy alias for BUY used across the nestfeather backend. Income, cash
# movements and transfers (DIVIDEND(S), INTEREST, FEES, DEPOSIT, WITHDRAWAL,
# TRANSFER_IN/OUT, ...) are not trades. The ledger has no switch/reinvest
# types today; add them here if they appear.
TRADE_TYPES = frozenset({"BUY", "PURCHASE", "SELL"})


def is_trade(tx: Dict[str, Any]) -> bool:
    """Return ``True`` when ``tx`` is a buy or sell.

    Reads ``type`` (falling back to ``kind`` when ``type`` is missing or
    blank), case-insensitively. A non-blank ``type`` always wins over ``kind``.
    """

    return _action(tx).upper() in TRADE_TYPES


def _action(tx: Dict[str, Any]) -> str:
    """``type``, else ``kind`` when ``type`` is missing or blank, stripped (case kept)."""
    return str(tx.get("type") or "").strip() or str(tx.get("kind") or "").strip()


def _parse_date(val: str | None) -> date | None:
    if not val:
        return None
    try:
        return datetime.fromisoformat(val).date()
    except Exception:
        return None


def ensure_owner_scaffold(owner: str, accounts_root: Optional[Path] = None) -> Path:
    """Explicit account-provisioning path used by the admin signup-approval flow.

    Called from :mod:`backend.common.signup_provision` when an admin approves a
    pending signup request.  Unlike
    :meth:`~backend.common.accounts_store.AccountsStore.ensure_owner`, this
    path runs *before* any user write and also records the owner's email in
    ``person.json`` so :func:`backend.auth._allowed_emails` admits them at
    login.  Idempotent: re-provisioning the same owner is a no-op.

    Returns the resolved owner directory after ensuring the default files are
    present.
    """
    paths = resolve_paths(config.repo_root, config.accounts_root)
    root = Path(accounts_root) if accounts_root else paths.accounts_root
    try:
        owner_dir = safe_join(root, owner)
    except ValueError as exc:
        raise FileNotFoundError("invalid owner") from exc
    _ensure_owner_scaffold(owner, owner_dir)
    return owner_dir


def load_transactions(
    owner: str,
    accounts_root: Optional[Path] = None,
    *,
    scaffold_missing: bool = False,
) -> List[Dict[str, Any]]:
    """Load all transactions for ``owner`` sorted by date.

    By default the function now raises :class:`FileNotFoundError` when the owner
    directory is absent.  Administrative callers that want to bootstrap a new
    owner can opt-in to scaffolding by passing ``scaffold_missing=True``.

    """
    paths = resolve_paths(config.repo_root, config.accounts_root)
    root = Path(accounts_root) if accounts_root else paths.accounts_root
    try:
        owner_dir = safe_join(root, owner)
    except ValueError as exc:
        raise FileNotFoundError("invalid owner") from exc
    if not owner_dir.exists():
        if not scaffold_missing:
            raise FileNotFoundError(owner_dir)
        # Callers opting to scaffold missing owners expect the function to
        # return an empty transaction list without mutating the filesystem.
        # ``ensure_owner_scaffold`` remains available to explicitly create the
        # default structure when desired.
        return []

    _ensure_owner_scaffold(owner, owner_dir)

    results: List[Dict[str, Any]] = []
    for path in owner_dir.glob("*_transactions.json"):
        try:
            data = json.loads(path.read_text())
        except Exception:
            continue
        acct = data.get("account_type", path.stem.replace("_transactions", ""))
        for t in data.get("transactions", []):
            results.append({"account": acct, **t})

    def sort_key(tx: Dict[str, Any]):
        d = _parse_date(tx.get("date"))
        return d or date.min

    results.sort(key=sort_key)
    return results


# Last count of ticker-less buy/sell rows warned about, per owner. Compliance
# runs many times per page view (once per owner, then per signal per owner)
# over the same history, so the summary warning is repeated only when the
# count changes; repeats go to DEBUG (leonarduk/NestFeather#10361).
_skipped_warned: Dict[str, int] = {}
_skipped_warned_lock = threading.Lock()


def _log_skipped_without_ticker(owner: str, skipped: int) -> None:
    """Summarise ``owner``'s ticker-less buy/sell rows: WARNING once per count, then DEBUG."""

    if not skipped:
        return
    with _skipped_warned_lock:
        is_new = _skipped_warned.get(owner) != skipped
        _skipped_warned[owner] = skipped
    logger.log(
        logging.WARNING if is_new else logging.DEBUG,
        "skipped %d buy/sell transaction(s) without ticker for %s; "
        "they are excluded from compliance checks (enable DEBUG for dates)",
        skipped,
        sanitise_log_value(owner),
    )


def _check_transactions(owner: str, txs: List[Dict[str, Any]], accounts_root: Optional[Path] = None) -> Dict[str, Any]:
    """Run compliance checks on a list of transactions."""

    result, skipped = _run_checks(owner, txs, accounts_root)
    _log_skipped_without_ticker(owner, skipped)
    return result


def _run_checks(
    owner: str, txs: List[Dict[str, Any]], accounts_root: Optional[Path] = None
) -> tuple[Dict[str, Any], int]:
    """Return the compliance result for ``txs`` and how many ticker-less buy/sell rows were skipped.

    Per-rule hits are logged at DEBUG only: they duplicate the returned
    ``warnings`` and are re-evaluated over the owner's whole history on every
    call, so at INFO they flooded the log with the same historical lines on
    every page view (leonarduk/NestFeather#10361).
    """

    warnings: List[str] = []
    skipped_without_ticker = 0
    try:
        approvals = load_approvals(owner, accounts_root)
    except FileNotFoundError:
        approvals = {}

    try:
        ucfg = load_user_config(owner, accounts_root)
    except FileNotFoundError:
        ucfg = UserConfig(
            hold_days_min=config.hold_days_min,
            max_trades_per_month=config.max_trades_per_month,
            approval_exempt_types=config.approval_exempt_types,
            approval_exempt_tickers=config.approval_exempt_tickers,
        )
    exempt_tickers = {t.upper() for t in (ucfg.approval_exempt_tickers or [])}
    exempt_types = {t.upper() for t in (ucfg.approval_exempt_types or [])}

    today = date.today()

    # trade count rule
    counts: Dict[str, int] = defaultdict(int)
    for t in txs:
        if not is_trade(t):
            continue
        # Cash is not a security, so a cash-ticker BUY/SELL (a cash conversion)
        # does not use up the monthly trade allowance either (leonarduk/NestFeather#1110).
        if is_cash_ticker((t.get("ticker") or "").upper()):
            continue
        d = _parse_date(t.get("date"))
        if not d:
            continue
        key = f"{d.year:04d}-{d.month:02d}"
        counts[key] += 1
    for month, cnt in counts.items():
        if cnt > (ucfg.max_trades_per_month or 0):
            warnings.append(f"{cnt} trades in {month} (max {ucfg.max_trades_per_month})")
            logger.debug(
                "%s MAX_TRADES_PER_MONTH %s %s",
                datetime.now(UTC).isoformat(),
                sanitise_log_value(owner),
                sanitise_log_value(month),
            )

    # holding period rule
    last_buy: Dict[str, date] = {}
    positions: Dict[str, float] = defaultdict(float)
    for t in txs:
        d = _parse_date(t.get("date"))
        if not d:
            continue
        ticker = (t.get("ticker") or "").upper()
        # The same reading as is_trade, so a row counted as a trade is also held as one.
        action = _action(t).lower()
        if not ticker:
            # Imported broker rows (e.g. HL statements) can carry only an
            # instrument_name; there is nothing to look up or approve against,
            # and get_instrument_meta("") raises, failing the whole check.
            if action in {"buy", "purchase", "sell"}:
                skipped_without_ticker += 1
                logger.debug(
                    "skipping %s transaction without ticker (date=%s)",
                    sanitise_log_value(action),
                    sanitise_log_value(t.get("date")),
                )
            continue
        if is_cash_ticker(ticker):
            # A cash balance (CASH.GBP) is not a security: there is no holding
            # period or approval to break (leonarduk/NestFeather#11632).
            continue
        # ``shares`` wins only when set: nestfeather rows built from its
        # Transaction model carry ``shares: None`` beside ``units``.
        raw_shares = t.get("shares")
        if raw_shares is None:
            raw_shares = t.get("units")
        try:
            shares = float(raw_shares or 0.0)
        except (TypeError, ValueError):
            logger.warning(
                "invalid share count %s in transaction (ticker=%s, date=%s)",
                sanitise_log_value(raw_shares),
                sanitise_log_value(t.get("ticker")),
                sanitise_log_value(t.get("date")),
            )
            shares = 0.0
        if action in {"buy", "purchase"}:
            last_buy[ticker] = d
            positions[ticker] += shares
        elif action == "sell":
            positions[ticker] -= shares
            acq = last_buy.get(ticker)
            if acq and (d - acq).days < (ucfg.hold_days_min or 0):
                days = (d - acq).days
                warnings.append(f"Sold {ticker} after {days} days (min {ucfg.hold_days_min})")
                logger.debug(
                    "%s HOLD_DAYS_MIN %s %s",
                    datetime.now(UTC).isoformat(),
                    sanitise_log_value(owner),
                    sanitise_log_value(ticker),
                )

            meta = get_instrument_meta(ticker)
            instr_type = (meta.get("instrumentType") or meta.get("instrument_type") or "").upper()
            asset_class = (meta.get("assetClass") or meta.get("asset_class") or "").upper()
            sector = (meta.get("sector") or "").upper()
            is_commodity = asset_class == "COMMODITY" or sector == "COMMODITY"
            is_etf = instr_type == "ETF"
            exempt_type = instr_type in exempt_types
            if is_etf and is_commodity:
                exempt_type = False
            needs_approval = not (ticker in exempt_tickers or ticker.split(".")[0] in exempt_tickers or exempt_type)
            if needs_approval:
                appr = approvals.get(ticker) or approvals.get(ticker.split(".")[0])
                if not (appr and is_approval_valid(appr, d)):
                    warnings.append(f"Sold {ticker} without approval")
                    logger.debug(
                        "%s APPROVAL_REQUIRED %s %s",
                        datetime.now(UTC).isoformat(),
                        sanitise_log_value(owner),
                        sanitise_log_value(ticker),
                    )
            if positions.get(ticker, 0) <= 0:
                positions.pop(ticker, None)
                last_buy.pop(ticker, None)

    # compute hold countdowns for open positions
    hold_countdowns: Dict[str, int] = {}
    hold_min = ucfg.hold_days_min or 0
    for ticker, acq in last_buy.items():
        days_held = (today - acq).days
        if days_held < hold_min and positions.get(ticker, 0) > 0:
            hold_countdowns[ticker] = hold_min - days_held

    # remaining trades this month
    current_month = f"{today.year:04d}-{today.month:02d}"
    trades_this_month = counts.get(current_month, 0)
    trades_remaining = max(0, (ucfg.max_trades_per_month or 0) - trades_this_month)

    result = {
        "owner": owner,
        "warnings": warnings,
        "trade_counts": dict(counts),
        "hold_countdowns": hold_countdowns,
        "trades_this_month": trades_this_month,
        "trades_remaining": trades_remaining,
    }
    return result, skipped_without_ticker


def check_owner(
    owner: str,
    accounts_root: Optional[Path] = None,
    *,
    scaffold_missing: bool = False,
) -> Dict[str, Any]:
    """Return compliance warnings for an owner."""
    txs = load_transactions(owner, accounts_root, scaffold_missing=scaffold_missing)
    return _check_transactions(owner, txs, accounts_root)


def check_trade(
    trade: Dict[str, Any],
    accounts_root: Optional[Path] = None,
    *,
    scaffold_missing: bool = False,
) -> Dict[str, Any]:
    """Validate a proposed trade for compliance issues.

    The trade is evaluated in the context of the owner's existing transactions.
    """

    owner = trade.get("owner")
    if not owner:
        raise ValueError("owner is required")
    txs = load_transactions(owner, accounts_root, scaffold_missing=scaffold_missing)
    txs.append(trade)
    return _check_transactions(owner, txs, accounts_root)


def evaluate_trades(
    owner: str,
    txs: List[Dict[str, Any]],
    accounts_root: Optional[Path] = None,
) -> List[Dict[str, Any]]:
    """Attach compliance warnings to each trade in ``txs``.

    Transactions should be ordered chronologically.  The function evaluates
    the growing history of trades and records only the warnings triggered by
    the current transaction: those the check over the history up to it gives
    more often than the check before it. A warning whose text repeats, such as
    a second unapproved sale of the same ticker, is attached to each row that
    raises it (leonarduk/NestFeather#11632).
    """

    evaluated: List[Dict[str, Any]] = []
    history: List[Dict[str, Any]] = []
    previous: List[str] = []
    skipped = 0
    for tx in txs:
        # The growing-history replay would otherwise summarise skipped rows
        # once per transaction; the last pass has seen them all.
        history.append(tx)
        check, skipped = _run_checks(owner, history, accounts_root)
        evaluated.append({**tx, "warnings": _new_warnings(previous, check["warnings"])})
        previous = check["warnings"]
    _log_skipped_without_ticker(owner, skipped)
    return evaluated


def _new_warnings(previous: List[str], current: List[str]) -> List[str]:
    """``current`` less one occurrence of each entry in ``previous``.

    A multiset difference: which warnings are new does not depend on the order
    either list is in; the result keeps ``current``'s order.
    """

    remaining = Counter(previous)
    new: List[str] = []
    for warning in current:
        if remaining[warning]:
            remaining[warning] -= 1
        else:
            new.append(warning)
    return new
