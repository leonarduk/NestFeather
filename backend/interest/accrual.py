"""Interest on an account's cash balance: settings, accrual and generated rows (#11617).

An account keeps its own ``interest_rate`` (annual, in percent) and
``interest_day`` (day of the month interest is booked on) beside ``isa_kind``
in ``<owner>/<id>.json`` (see :data:`backend.common.account_identity.METADATA_FIELDS`).

Interest is booked as an ordinary ``INTEREST`` ledger row -- ``kind="interest"``
with a positive ``amount_minor`` -- so every reader that already treats interest
as income (:data:`backend.common.ledger_performance._INCOME`) counts it exactly
like interest imported from a statement.

What makes a row *generated* is its own provenance: :data:`GENERATED_FLAG`
with the rate and period it came from. Those fields are written only by
:mod:`backend.interest.generate` and are rejected by the manual create/update
routes (:data:`backend.routes.transactions.GENERATED_LEDGER_FIELDS`), so a
generated row can never pass for one the owner's bank actually paid -- and the
reverse stays true too.

This module holds the pure rules and imports nothing that reaches a store, so
it is cheap to test and safe to import from a Lambda.
"""

from __future__ import annotations

import calendar
import json
import math
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, Iterable, Mapping, Optional

from backend.common.account_identity import (
    INTEREST_DAY_FIELD,
    INTEREST_RATE_FIELD,
    INTEREST_TIER_BASIS_FIELD,
    INTEREST_TIERS_FIELD,
    account_metadata,
)

#: Ledger type and cash kind a generated interest row carries.
INTEREST_TYPE = "INTEREST"
INTEREST_KIND = "interest"

#: Row fields that mark a ledger entry as generated interest, and say how.
GENERATED_FLAG = "generated_interest"
GENERATED_RATE_FIELD = "generated_interest_rate"
GENERATED_PERIOD_FIELD = "generated_interest_period"
GENERATED_LEDGER_FIELDS = frozenset({GENERATED_FLAG, GENERATED_RATE_FIELD, GENERATED_PERIOD_FIELD})

#: Interest is quoted per year over a 365-day basis, whatever the period length.
BASIS_DAYS = 365

#: Bounds an account's settings must stay within. The day stops at 28 so every
#: month has it: a 31st would silently skip February and the short months.
INTEREST_RATE_MIN_PCT = 0.0
INTEREST_RATE_MAX_PCT = 25.0
INTEREST_DAY_MIN = 1
INTEREST_DAY_MAX = 28


#: How a tiered rate applies: ``banded`` pays each slice of the balance at its own
#: tier's rate; ``whole`` pays the whole balance at the rate of the tier it falls in.
TIER_BASIS_BANDED = "banded"
TIER_BASIS_WHOLE = "whole"
TIER_BASES = (TIER_BASIS_BANDED, TIER_BASIS_WHOLE)
TIERS_MIN = 2
TIERS_MAX = 10
TIER_UP_TO_MAX = 1_000_000_000.0


class InterestSettingsError(ValueError):
    """An interest rate or day that cannot be used, or an account that has none."""


@dataclass(frozen=True)
class InterestTier:
    """One balance band: balances up to ``up_to`` pounds (inclusive) earn ``rate_pct``.

    The last tier has ``up_to`` None: it takes every balance above the one before.
    """

    rate_pct: float
    up_to: Optional[float] = None


@dataclass(frozen=True)
class InterestSettings:
    """An account's configured interest, either part of which may be unset.

    A simple account has ``rate_pct``; a tiered one has ``tiers`` (and no
    ``rate_pct``), whose rate depends on the balance.
    """

    rate_pct: Optional[float] = None
    day: Optional[int] = None
    tiers: tuple[InterestTier, ...] = ()
    tier_basis: str = TIER_BASIS_BANDED

    @property
    def is_tiered(self) -> bool:
        return bool(self.tiers)

    @property
    def can_generate(self) -> bool:
        return self.rate_pct is not None or self.is_tiered

    def effective_rate_pct(self, balance_minor: int) -> Optional[float]:
        """The annual rate ``balance_minor`` earns overall; None when no rate is set."""
        if not self.is_tiered:
            return self.rate_pct
        return effective_tiered_rate_pct(balance_minor, self.tiers, self.tier_basis)


@dataclass(frozen=True)
class InterestPeriod:
    """One interest period: ``start`` (exclusive) to ``end`` (inclusive).

    ``key`` identifies the period for idempotency: two generations that resolve
    to the same key describe the same period and must not both book.
    """

    start: date
    end: date
    key: str

    @property
    def days(self) -> int:
        return (self.end - self.start).days

    def covers(self, value: object) -> bool:
        """Whether a ledger row dated ``value`` falls in this period."""
        day = parse_iso_date(value)
        return day is not None and self.start < day <= self.end


def interest_settings(document: Mapping[str, Any]) -> InterestSettings:
    """``document``'s configured rate and day, each unset when unusable."""
    metadata = account_metadata(document)
    tiers = _optional_tiers(metadata.get(INTEREST_TIERS_FIELD))
    basis = metadata.get(INTEREST_TIER_BASIS_FIELD)
    return InterestSettings(
        # Tiers replace the single rate: an account is one or the other.
        rate_pct=None if tiers else _optional_rate(metadata.get(INTEREST_RATE_FIELD)),
        day=_optional_day(metadata.get(INTEREST_DAY_FIELD)),
        tiers=tiers,
        tier_basis=basis if basis in TIER_BASES else TIER_BASIS_BANDED,
    )


def parse_tiers(value: object) -> tuple[InterestTier, ...]:
    """``value`` (a JSON string or a list of ``{up_to, rate}``) as tiers, or :class:`InterestSettingsError`.

    The tiers must be at least :data:`TIERS_MIN`, rise strictly in ``up_to`` and
    end with an open-ended one, so every balance has exactly one rate.
    """
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError as exc:
            raise InterestSettingsError("Interest tiers are not valid JSON") from exc
    if not isinstance(value, list) or not TIERS_MIN <= len(value) <= TIERS_MAX:
        raise InterestSettingsError(f"Tiered interest needs {TIERS_MIN} to {TIERS_MAX} tiers")
    tiers: list[InterestTier] = []
    previous = 0.0
    for position, raw in enumerate(value):
        is_last = position == len(value) - 1
        if not isinstance(raw, Mapping):
            raise InterestSettingsError("Each interest tier needs a rate and an up_to balance")
        rate = validate_rate(raw.get("rate"))  # type: ignore[arg-type]
        up_to = _finite(raw.get("up_to"))
        if is_last:
            if raw.get("up_to") not in (None, ""):
                raise InterestSettingsError("The last tier must have no upper limit")
            up_to = None
        elif up_to is None or not previous < up_to <= TIER_UP_TO_MAX:
            raise InterestSettingsError("Tier limits must be positive and rise from one tier to the next")
        tiers.append(InterestTier(rate_pct=rate, up_to=up_to))
        previous = up_to if up_to is not None else previous
    return tuple(tiers)


def tiers_to_text(tiers: Iterable[InterestTier]) -> str:
    """The canonical text ``tiers`` are stored and published as."""
    return json.dumps([{"up_to": tier.up_to, "rate": tier.rate_pct} for tier in tiers], separators=(",", ":"))


def validate_tier_basis(value: object) -> str:
    """``value`` as a tier basis, or :class:`InterestSettingsError`."""
    if value not in TIER_BASES:
        raise InterestSettingsError(f"Tier basis must be one of: {', '.join(TIER_BASES)}")
    return str(value)


def validate_rate(value: float) -> float:
    """``value`` as an annual percentage, or :class:`InterestSettingsError`."""
    rate = _finite(value)
    if rate is None or not INTEREST_RATE_MIN_PCT < rate <= INTEREST_RATE_MAX_PCT:
        raise InterestSettingsError(
            f"Interest rate must be above {INTEREST_RATE_MIN_PCT:g}% and at most {INTEREST_RATE_MAX_PCT:g}%"
        )
    return rate


def validate_day(value: int) -> int:
    """``value`` as a day of the month interest may be booked on."""
    if isinstance(value, bool) or not isinstance(value, int) or not INTEREST_DAY_MIN <= value <= INTEREST_DAY_MAX:
        raise InterestSettingsError(f"Interest day must be a whole day from {INTEREST_DAY_MIN} to {INTEREST_DAY_MAX}")
    return value


def parse_iso_date(value: object) -> Optional[date]:
    """The date ``value`` names, or None when it is not an ISO date."""
    if isinstance(value, date):
        return value
    if not isinstance(value, str) or len(value) < 10:
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def interest_period(as_of: date, interest_day: Optional[int]) -> InterestPeriod:
    """The period a generation dated ``as_of`` covers, and its idempotency key.

    With a chosen ``interest_day`` the period is one month long, ending on the
    most recent occurrence of that day on or before ``as_of``. A run that fires
    late therefore books the day it missed rather than a partial period, and a
    second run in the same month resolves to the same key.

    Without one, the period is the calendar month to date, keyed by the month.
    Its exclusive ``start`` is the last day of the month before, so the 1st is
    inside it: interest a statement dates on the 1st must count as covering it.
    """
    if interest_day is None:
        end = as_of
        start = as_of.replace(day=1) - timedelta(days=1)
        return InterestPeriod(start=start, end=end, key=f"{end:%Y-%m}")
    end = _most_recent_day(interest_day, as_of)
    start = _shift_month(end.replace(day=1), -1).replace(day=interest_day)
    return InterestPeriod(start=start, end=end, key=f"{end:%Y-%m}")


def compute_interest_minor(balance_minor: int, rate_pct: float, days: int) -> int:
    """Simple interest on a whole-pence balance for ``days`` of a 365-day year."""
    if balance_minor <= 0 or days <= 0:
        return 0
    return int(round(balance_minor * rate_pct / 100.0 * days / BASIS_DAYS))


def compute_tiered_interest_minor(balance_minor: int, tiers: Iterable[InterestTier], basis: str, days: int) -> int:
    """Interest on a whole-pence balance under ``tiers`` for ``days`` of a 365-day year.

    ``banded`` pays each slice of the balance at its own tier's rate; ``whole``
    pays all of it at the rate of the tier the balance reaches. Rounded once, at
    the end, so the bands do not each lose a fraction of a penny.
    """
    if balance_minor <= 0 or days <= 0:
        return 0
    annual = _annual_interest_minor(balance_minor, tuple(tiers), basis)
    return int(round(annual * days / BASIS_DAYS))


def effective_tiered_rate_pct(balance_minor: int, tiers: tuple[InterestTier, ...], basis: str) -> float:
    """The overall annual rate ``balance_minor`` earns under ``tiers`` (the first tier's at nil)."""
    if balance_minor <= 0:
        return tiers[0].rate_pct
    return round(_annual_interest_minor(balance_minor, tiers, basis) / balance_minor * 100.0, 4)


def _annual_interest_minor(balance_minor: int, tiers: tuple[InterestTier, ...], basis: str) -> float:
    if basis == TIER_BASIS_WHOLE:
        for tier in tiers:
            if tier.up_to is None or balance_minor <= tier.up_to * 100:
                return balance_minor * tier.rate_pct / 100.0
    total = 0.0
    floor_minor = 0.0
    for tier in tiers:
        ceiling_minor = balance_minor if tier.up_to is None else min(balance_minor, tier.up_to * 100)
        if ceiling_minor > floor_minor:
            total += (ceiling_minor - floor_minor) * tier.rate_pct / 100.0
            floor_minor = ceiling_minor
        if ceiling_minor >= balance_minor:
            break
    return total


def generated_external_id(account: str, period: InterestPeriod) -> str:
    """The id that makes one generation per account and period the only possible one."""
    return f"interest:{account.casefold()}:{period.key}"


def is_generated_interest(entry: Mapping[str, Any]) -> bool:
    """Whether ``entry`` is a row this feature wrote rather than one observed."""
    return entry.get(GENERATED_FLAG) is True


def find_generated_interest(transactions: Iterable[Mapping[str, Any]], period: InterestPeriod) -> Optional[int]:
    """Index of the row already generated for ``period``, if there is one."""
    for index, entry in enumerate(transactions):
        if not is_generated_interest(entry):
            continue
        if entry.get(GENERATED_PERIOD_FIELD) == period.key:
            return index
    return None


def find_booked_interest(transactions: Iterable[Mapping[str, Any]], period: InterestPeriod) -> Optional[int]:
    """Index of real (imported or manual) interest already dated in ``period``.

    Observed interest always wins: a generated row must never be added on top
    of interest the owner's statement already booked for the same period.
    """
    for index, entry in enumerate(transactions):
        if is_generated_interest(entry):
            continue
        if str(entry.get("type") or "").upper() != INTEREST_TYPE:
            continue
        if period.covers(entry.get("date")):
            return index
    return None


def generated_interest_entry(
    *,
    account: str,
    period: InterestPeriod,
    rate_pct: float,
    amount_minor: int,
    currency: str,
    tiered: bool = False,
) -> dict[str, Any]:
    """The ledger row one generated period is booked as.

    Shaped like a manual ``INTEREST`` cash row (no ticker, price or units) plus
    the provenance fields that mark it generated.
    """
    return {
        "date": period.end.isoformat(),
        "type": INTEREST_TYPE,
        "kind": INTEREST_KIND,
        "ticker": None,
        "amount_minor": amount_minor,
        "currency": currency,
        "reason": (
            f"Tiered interest, {rate_pct:g}% overall, for {period.key} (generated)"
            if tiered
            else f"Interest at {rate_pct:g}% for {period.key} (generated)"
        ),
        "external_id": generated_external_id(account, period),
        GENERATED_FLAG: True,
        GENERATED_RATE_FIELD: rate_pct,
        GENERATED_PERIOD_FIELD: period.key,
    }


def _most_recent_day(day: int, as_of: date) -> date:
    """The latest ``day`` of a month on or before ``as_of``."""
    if as_of.day >= day:
        return as_of.replace(day=day)
    previous = _shift_month(as_of.replace(day=1), -1)
    return previous.replace(day=min(day, calendar.monthrange(previous.year, previous.month)[1]))


def _shift_month(first_of_month: date, months: int) -> date:
    index = first_of_month.year * 12 + (first_of_month.month - 1) + months
    return date(index // 12, index % 12 + 1, 1)


def _optional_rate(value: object) -> Optional[float]:
    rate = _finite(value)
    return rate if rate is not None and INTEREST_RATE_MIN_PCT < rate <= INTEREST_RATE_MAX_PCT else None


def _optional_tiers(value: object) -> tuple[InterestTier, ...]:
    """Tiers a hand-edited or older document may carry; unusable ones read as none."""
    if value in (None, ""):
        return ()
    try:
        return parse_tiers(value)
    except InterestSettingsError:
        return ()


def _optional_day(value: object) -> Optional[int]:
    if isinstance(value, bool):
        return None
    try:
        day = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return day if INTEREST_DAY_MIN <= day <= INTEREST_DAY_MAX else None


def _finite(value: object) -> Optional[float]:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None
