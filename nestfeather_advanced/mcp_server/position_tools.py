"""``validate_position``: sanity-check one stored position against the market price (#222).

Bad cost data shows up as an implied price per unit that is wildly off: pence entered
as pounds, wrong units, a missing split. This read-only tool compares the position's
stored cost per unit and value per unit with the current market price and says, in
plain English, what looks wrong. It changes nothing.

It reuses the backend rather than re-deriving anything: the stored account record
(``load_account_record``), the price snapshot (``get_price_snapshot``, GBP and
already pence-corrected by the backend's scaling overrides), the instrument metadata
(``get_instrument_meta``), the currency normaliser (``_normalize_currency_code``, which
folds ``GBp``/``GBX`` into one pence code), the booked-cost plausibility band the
portfolio enrichment applies (``BOOK_COST_PLAUSIBILITY_BAND``) and the pence/pounds
step tolerance of the data-quality engine (``SCALE_STEP_LOG10_TOLERANCE``).

``holding.currency`` is the *instrument's* (listing) currency, as in the backend's enrichment, where
it overrides the instrument metadata's currency (``h.get("currency") or file_meta.get("currency")``).
It is not the currency the cost was originally paid in: ``cost_basis_gbp`` is already GBP. That is why
``currency_mismatch`` compares it with ``get_instrument_meta(...)["currency"]``.
"""

from __future__ import annotations

import math
from typing import Any, Dict, List, Optional

from backend.common.data_loader import load_account_record
from backend.common.holding_utils import BOOK_COST_PLAUSIBILITY_BAND
from backend.common.instruments import get_instrument_meta
from backend.common.portfolio_utils import _normalize_currency_code
from backend.common.prices import get_price_snapshot
from backend.common.ticker_utils import canonical_ticker
from backend.data_quality.price_scale import SCALE_STEP_LOG10_TOLERANCE
from mcp.server.mcpserver.exceptions import ToolError

from nestfeather_advanced.mcp_server.account_lookup import resolve_account_name

DEFAULT_BAND = BOOK_COST_PLAUSIBILITY_BAND

# Flag codes.
NON_POSITIVE_UNITS = "non_positive_units"
NON_POSITIVE_COST = "non_positive_cost"
COST_OUT_OF_BAND = "cost_per_unit_out_of_band"
VALUE_OUT_OF_BAND = "value_per_unit_out_of_band"
CURRENCY_MISMATCH = "currency_mismatch"


def _number(value: Any) -> Optional[float]:
    """``value`` as a finite float, or None when it is missing or not a number."""
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _currency(value: Any) -> Optional[str]:
    """Canonical currency code, with pence counted as sterling (as in get_allocation); None when blank."""
    if not isinstance(value, str) or not value.strip():
        return None
    code = _normalize_currency_code(value)
    return "GBP" if code == "GBX" else code


def _pence_factor(ratio: float) -> Optional[str]:
    """``"x100"``/``"x0.01"`` when ``ratio`` is a pence/pounds-sized step, else None.

    Deliberately narrower than the backend's ``is_scale_step``, which accepts any power of ten
    (10x, 1000x, ...): only +/-2 decades is the GBX/GBP error, so only those get the hint and are
    flagged inside a wide band. It uses the backend's own tolerance (``SCALE_STEP_LOG10_TOLERANCE``)
    directly rather than calling ``is_scale_step`` and re-deriving the exponent, so the two cannot
    disagree about what a "step" is.
    """
    if ratio <= 0 or not math.isfinite(ratio):
        return None
    exponent = math.log10(ratio)
    if abs(exponent - 2) <= SCALE_STEP_LOG10_TOLERANCE:
        return "x100"
    if abs(exponent + 2) <= SCALE_STEP_LOG10_TOLERANCE:
        return "x0.01"
    return None


def _check_per_unit(
    label: str, per_unit: float, price: float, band: float, code: str, flags: List[Dict[str, Any]]
) -> float:
    """Flag ``per_unit`` (a cost or value per unit, GBP) when it is far from the market ``price``; return the ratio."""
    ratio = per_unit / price
    factor = _pence_factor(ratio)
    in_band = 1 / band <= ratio <= band
    if in_band and factor is None:
        return ratio
    detail = (
        f"{label} is {per_unit:,.4f} GBP per unit against a market price of {price:,.4f} GBP, {ratio:,.4g}x the price"
    )
    if factor is not None:
        hint = (
            "it looks like pence recorded as pounds (GBX/GBP)"
            if factor == "x100"
            else "it looks like pounds recorded as pence (GBP/GBX)"
        )
        reason = f"{detail}; {hint}."
    else:
        reason = (
            f"{detail}, outside the allowed band of {1 / band:,.4g}x to {band:,.4g}x; check the units and the cost."
        )
    flags.append({"code": code, "reason": reason})
    return ratio


def _validate_lot(
    holding: Dict[str, Any],
    price: Optional[float],
    instrument_currency: Optional[str],
    band: float,
    no_price_reason: str = "no market price is available",
) -> Dict[str, Any]:
    units = _number(holding.get("units"))
    cost = _number(holding.get("cost_basis_gbp"))
    value = _number(holding.get("value_gbp"))
    flags: List[Dict[str, Any]] = []
    skipped: List[str] = []

    if units is None or units <= 0:
        shown = "missing" if units is None else f"{units:g}"
        flags.append(
            {"code": NON_POSITIVE_UNITS, "reason": f"Units are {shown}; a held position needs more than zero units."}
        )
    if cost is None or cost <= 0:
        shown = "missing" if cost is None else f"{cost:,.2f}"
        flags.append(
            {
                "code": NON_POSITIVE_COST,
                "reason": f"Cost basis is {shown} GBP; a held position needs a cost above zero.",
            }
        )

    cost_per_unit = cost / units if units and units > 0 and cost is not None else None
    value_per_unit = value / units if units and units > 0 and value is not None else None
    cost_ratio = value_ratio = None
    if units is None or units <= 0:
        skipped.append("units are missing or not above zero, so the per-unit checks were not run")
    if price is None or price <= 0:
        skipped.append(f"{no_price_reason}, so the per-unit price checks were not run")
    else:
        if cost_per_unit is not None and cost_per_unit > 0:
            cost_ratio = _check_per_unit(
                "Implied cost per unit (cost basis / units)", cost_per_unit, price, band, COST_OUT_OF_BAND, flags
            )
        if value_per_unit is not None and value_per_unit > 0:
            value_ratio = _check_per_unit(
                "Implied value per unit (stored value / units)", value_per_unit, price, band, VALUE_OUT_OF_BAND, flags
            )
        elif value is None:
            skipped.append("the holding has no stored value, so the value-per-unit check was not run")
        elif value <= 0:
            skipped.append(
                f"the stored value is {value:,.2f} GBP (not above zero), so the value-per-unit check was not run"
            )

    holding_currency = _currency(holding.get("currency"))
    if holding_currency and instrument_currency and holding_currency != instrument_currency:
        flags.append(
            {
                "code": CURRENCY_MISMATCH,
                "reason": (
                    f"The holding is recorded in {holding_currency} but the instrument metadata says "
                    f"{instrument_currency}; one of them is wrong."
                ),
            }
        )

    return {
        "units": units,
        "cost_basis_gbp": cost,
        "value_gbp": value,
        "implied_cost_per_unit_gbp": cost_per_unit,
        "implied_value_per_unit_gbp": value_per_unit,
        "cost_to_price_ratio": cost_ratio,
        "value_to_price_ratio": value_ratio,
        "holding_currency": holding.get("currency"),
        "flags": flags,
        "checks_skipped": skipped,
    }


def _clean_band(band: Any) -> float:
    number = _number(band)
    if number is None or number <= 1:
        raise ToolError(
            f"band must be a number above 1 (the default {DEFAULT_BAND:g} allows 1/{DEFAULT_BAND:g}x to "
            f"{DEFAULT_BAND:g}x the price), got: {band!r}"
        )
    return number


def _account_record(owner: str, account: str) -> Any:
    try:
        return load_account_record(owner, account)
    except FileNotFoundError as exc:
        try:
            name = resolve_account_name(owner, account)
        except FileNotFoundError as unresolved:
            raise unresolved from exc
        return load_account_record(owner, name)


def _read_market_data(read: Any, *args: Any) -> Any:
    """Call a snapshot/metadata reader, turning a malformed-data ``KeyError``/``TypeError`` into a ``ToolError``.

    Deliberately scoped to the two backend reads: a ``KeyError``/``TypeError`` from this module's own logic is a
    bug and must surface as one, not as a "validate_position failed" message that looks like bad input.
    """
    try:
        return read(*args)
    except (KeyError, TypeError) as exc:
        raise ToolError(f"validate_position failed: {exc}") from exc


def validate_position(owner: str, account: str, ticker: str, band: float = DEFAULT_BAND) -> Dict[str, Any]:
    """Sanity-check one stored position against the market price; flags bad units, cost and currency.

    Use it when a cost or gain looks wrong, instead of eyeballing get_account
    against get_live_prices. ``owner`` is from list_owners; ``account`` is the
    account file name, usually the lower-cased account type (e.g. ``isa``), case
    does not matter; ``ticker`` as held, e.g. ``VWRL.L``. Read-only.

    It compares the implied cost per unit (``cost_basis_gbp / units``) and the
    stored value per unit (``value_gbp / units``) with the current market price in
    GBP, and flags: a ratio outside ``band`` (default 20, i.e. between 1/20 and 20
    times the price) or a pence/pounds-sized ratio (about 100x or 0.01x, flagged
    whatever the band, as it is the usual GBX/GBP error); zero, negative or missing
    units or cost; and a holding currency that differs from the instrument
    metadata's (pence count as sterling). A holding's ``currency`` is its
    instrument (listing) currency, not the currency the cost was paid in.

    Returns ``{owner, account, ticker, ok, band, market_price_gbp,
    price_currency, instrument_currency, flags, checks_skipped, holdings}``. ``ok`` is true when
    nothing is flagged, false when something is, and null when nothing is flagged
    but there was no GBP market price so the price checks did not run. It means
    "nothing flagged", not "fully validated": ``checks_skipped`` lists every check
    that could not run (de-duplicated across lots, ``[]`` when none). Each flag is
    ``{code, reason}`` with a plain-English ``reason``;
    ``price_currency`` is the snapshot's currency for the price; the backend
    emits GBP, and a price in anything else is not compared (it would be
    apples to oranges): ``market_price_gbp`` is null and ``checks_skipped`` says
    the price is not in GBP.
    ``flags`` holds every holding's flags and ``holdings`` one entry per stored
    row for the ticker (a position bought in lots has several), each with its
    units, cost, value, implied per-unit figures, ratios to the price, its own
    ``flags`` and ``checks_skipped`` (a check that could not run, e.g. no price).
    """

    band = _clean_band(band)
    owner, account, ticker = (str(owner or "").strip(), str(account or "").strip(), str(ticker or "").strip())
    if not owner or not account or not ticker:
        raise ToolError("validate_position needs owner, account and ticker; owner slugs come from list_owners.")
    try:
        record = _account_record(owner, account)
        wanted = canonical_ticker(ticker)
        if not wanted:
            # e.g. "." canonicalises to "", which would otherwise match every holding with a blank ticker.
            raise ToolError(f"validate_position: {ticker!r} is not a usable ticker.")
        rows = [
            h for h in record.holdings if isinstance(h, dict) and canonical_ticker(str(h.get("ticker") or "")) == wanted
        ]
        if not rows:
            held = sorted({str(h.get("ticker")) for h in record.holdings if isinstance(h, dict) and h.get("ticker")})
            raise ToolError(
                f"validate_position: {ticker!r} is not held in {owner}/{account}; "
                f"held tickers: {', '.join(held) or 'none'}."
            )
        snapshot = _read_market_data(get_price_snapshot, [wanted])
        quote = snapshot.get(wanted)
        no_price_reason = "no market price is available"
        if quote is None:
            # Not the same as a quote with no price: the snapshot may be keyed differently from `wanted`.
            no_price_reason = f"{wanted} is missing from the price snapshot"
            quote = {}
        price_currency = quote.get("price_currency")
        last_price = _number(quote.get("last_price"))
        # The comparison is only meaningful in GBP; a quote in anything else is treated as no price.
        price = last_price if price_currency == "GBP" else None
        if last_price is not None and price_currency and price_currency != "GBP":
            no_price_reason = f"the market price is quoted in {price_currency}, not GBP"
        instrument_currency = _currency((_read_market_data(get_instrument_meta, wanted) or {}).get("currency"))
    except (FileNotFoundError, ValueError, RuntimeError) as exc:
        # Under mcp 2.x only a ToolError's message reaches the client.
        raise ToolError(f"validate_position failed: {exc}") from exc

    holdings = [_validate_lot(row, price, instrument_currency, band, no_price_reason) for row in rows]
    flags = [flag for lot in holdings for flag in lot["flags"]]
    # First-seen order, de-duplicated: lots of one ticker usually skip the same checks for the same reason.
    checks_skipped = list(dict.fromkeys(note for lot in holdings for note in lot["checks_skipped"]))
    return {
        "owner": owner,
        "account": account,
        "ticker": wanted,
        # None, not True, when nothing was flagged only because the price checks could not run.
        "ok": False if flags else (True if price is not None else None),
        "band": band,
        "market_price_gbp": price,
        "price_currency": price_currency,
        "instrument_currency": instrument_currency,
        "flags": flags,
        "checks_skipped": checks_skipped,
        "holdings": holdings,
    }


def register_position_tools(server: Any) -> None:
    """Register ``validate_position`` on ``server``."""

    server.tool()(validate_position)
