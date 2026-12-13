"""MCP ``backtest_portfolio`` tool: model mixes or current holdings through stored history (#411).

Read-only arithmetic on stored data (``backtest_series`` loads it, ``backtest_engine``
does the path maths); a call never fetches. Inputs are one of an owner's current
holdings, a preset model mix or asset-class weights; outputs are the worst fall,
values at horizons, months to recover, a downsampled value path and, in rolling mode,
how phasing in over N months compared with a lump sum across monthly starts.

Block table (:data:`BLOCKS`): each asset-class block lists one or more *routes*; a
route is a chain of series, oldest first, each taking over from its first stored day.
A block uses the first route that has history on the start date.

Which series are total return:

- Stored instruments are raw traded prices with stored dividends reinvested on their
  ex-dates, so they are total return wherever dividends are stored. The stored
  dividend history of most LSE lines starts in 2013-2014, so before the first stored
  dividend a dividend payer is **price only**; every block and holding reports this
  per segment (``basis`` and ``price_only_until``).
- ``PHAU.L`` (physical gold) pays no income, so its price return is its total return.
- The synthetic gilts (BoE par yields, duration price move plus carry) and cash
  (Bank Rate or a fixed rate, accrued daily) are total return by construction.

Stand-ins (``proxy``): ``IOO.N`` (iShares Global 100, USD, converted with the stored
USD->GBP rate) covers global equity before ``IWRD.L`` starts on 2009-01-02. It is
developed-market mega-caps only (about 100 multinationals, no mid/small caps or
emerging markets) and fell a few points less than MSCI World in 2008 (-13% vs about
-19% in GBP for calendar 2008), so it slightly understates that fall. Before ``IOO.N``
equity is the US market (``US_MARKET``, below). The synthetic 20y/10y par gilts cover
long and intermediate gilts before ``GLTL.L`` (2012-05) and ``IGLT.L`` (2008-01);
cash covers short gilts before ``IGLS.L`` (2009-04). ``SGLN``/``GC=F`` are not stored,
so gold is ``PHAU.L`` (USD line) converted with the stored USD->GBP rate; ``PHGP.L``
is GBP-hedged and so not used for unhedged gold. ``IBGS.L`` is deliberately absent
(its history switches currency).

Long-history proxies (leonarduk/NestFeather#9879), static nestfeather-data files at the old
end of each chain, all ``proxy``: gilts are synthesised from BoE zero-coupon yields before the par series (10y from 1982
for intermediate gilts; long gilts use the 10y zero-coupon yield at a 13-year duration
until the 20y zero-coupon yield starts in 1992); the S&P GSCI (price only, USD) covers
commodities from 1984 and COMEX gold futures (USD) cover gold from 2000. USD is
converted with BoE XUDLUSS before 2007 and FRED DEXUSUK before 1975.

Pre-1982 proxies, so the 1973 and 1987 stress events can be replayed (also static
nestfeather-data files, all ``proxy``):

- equity: the Ken French daily US market total return (``US_MARKET``, USD, from 1926)
  before ``IOO.N``. US only, not global. ``BUT.L`` is not used: before 1988 its stored
  closes are month-end prices carried across every day, so a 1-day or 1-week return
  on it is a fake 0%.
- small-cap value: the Ken French daily small/high book-to-market portfolio
  (``US_SMALL_VALUE``, USD, from 1926) before ``IJS.N``.
- equity styles, all US Ken French portfolios in USD: growth is the daily big/low
  book-to-market portfolio (``US_LARGE_GROWTH``, 1926) before ``IWF.N``; value is the
  daily big/high book-to-market portfolio (``US_LARGE_VALUE``, 1926) before ``IWD.N``; income is the
  highest dividend-yield quintile (``US_HIGH_DIVIDEND_MONTHLY``, 1927) before ``VHYL.L``;
  low volatility is the lowest-variance quintile (``US_LOW_VARIANCE_MONTHLY``, 1963-07)
  before ``USMV.N``. The last two are monthly returns interpolated daily, so the stress
  test does not answer horizons shorter than a month on them.
- gold: the Frankfurt fixing in GBP (``GOLD_FRANKFURT``, Bundesbank, 1968 to 1998-12).
  Nothing daily is stored for 1999 to 2000-08; a backtest holds gold flat across that
  gap, and the strategy stress test reports no gold return in it.
- gilts before 1982: the OECD monthly 10y gilt yield interpolated to business days
  (``GILT10Y_MONTHLY``), at an 8-year (intermediate) or 13-year (long) duration. It has
  no daily moves, so the stress test does not answer horizons shorter than a month on it.
- cash: Bank Rate (Minimum Lending Rate from Oct 1972) from 1970, from the BoE's Bank
  Rate history; short gilts are cash before ``IGLS.L``.

Asset-class proxies (leonarduk/NestFeather#9944), all ``proxy``:

- index-linked: the BoE 10y real zero-coupon yield (1985) at a 15-year duration plus RPI
  growth lagged 8 months, before ``INXG.L``. UK index-linked gilts start in 1981 and the
  real curve in 1985: nothing covers index-linked before 1985.
- corporate bonds: the BoE 10y gilt yield plus the US Baa-Treasury spread (1986) at an
  8-year duration, before ``SLXX.L``. A UK rate with a US credit spread.
- property: Ken French's US real-estate industry portfolio (1926), then from 1988-07 an
  equal-weight price index of three UK property companies (price only). There is no
  stored property fund, so the UK index runs to the build date of its static file.
- commodities before 1984: the World Bank monthly commodity price index, interpolated
  daily; like the monthly gilts it answers no stress horizon under a month.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import functools
import math
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, TypeVar, Union

import numpy as np
import pandas as pd
from backend.common.portfolio import build_owner_portfolio
from backend.common.sector_labels import is_cash_instrument
from backend.common.strategies import backtest_presets
from backend.timeseries.cache import cache_only
from backend.timeseries.total_return import CONFIRMED_GRACE
from mcp.server.mcpserver.exceptions import ToolError

from nestfeather_advanced.mcp_server import backtest_engine as engine
from nestfeather_advanced.mcp_server.backtest_series import (
    CASH,
    DIVIDEND_LAG,
    INDEX,
    PRICE,
    SYNTHETIC_GILT,
    SeriesSpec,
    SeriesStore,
    chain_window,
    effective_firsts,
)

DISCLAIMER = (
    "Historical arithmetic on stored price, dividend, FX and Bank of England series; "
    "not advice and not a forecast. Proxies and price-only spans are disclosed per block."
)
DEFAULT_AMOUNT_GBP = 100_000.0
MAX_ROLLING_STARTS = 300
MAX_OVER_MONTHS = 60
WINDOW_YEARS = 5
CASH_BUCKET_YEARS = 3
DEFAULT_WITHDRAWAL_RATE = 0.04
WEIGHT_TOLERANCE = 1e-3

_F = TypeVar("_F", bound=Callable[..., Any])

# -- the block table --

VWRL = SeriesSpec("VWRL.L", "Vanguard FTSE All-World (dist)", currency="GBP")
IWRD = SeriesSpec("IWRD.L", "iShares MSCI World (dist)", currency="GBX")
IOO = SeriesSpec("IOO.N", "iShares Global 100 (developed mega-caps, USD)", currency="USD", proxy=True)
IJS = SeriesSpec("IJS.N", "iShares S&P SmallCap 600 Value", currency="USD")
GLTL = SeriesSpec("GLTL.L", "SPDR UK Gilts 15+ years", currency="GBP")
SYN_20Y = SeriesSpec(
    "SYN_GILT_20Y", "synthetic 20y par gilt (BoE IUDLNPY)", SYNTHETIC_GILT, proxy=True, boe_code="IUDLNPY", duration=13
)
IGLT = SeriesSpec("IGLT.L", "iShares Core UK Gilts", currency="GBP")
SYN_10Y = SeriesSpec(
    "SYN_GILT_10Y", "synthetic 10y par gilt (BoE IUDMNPY)", SYNTHETIC_GILT, proxy=True, boe_code="IUDMNPY", duration=8
)
IGLS = SeriesSpec("IGLS.L", "iShares UK Gilts 0-5yr", currency="GBP")
CASH_FOR_SHORT = SeriesSpec("CASH_AS_SHORT_GILTS", "cash at the cash rate", CASH, income=False, proxy=True)
INXG = SeriesSpec("INXG.L", "iShares UK Index-Linked Gilts", currency="GBP")
SLXX = SeriesSpec("SLXX.L", "iShares Core GBP Corporate Bond", currency="GBP")
PHAU = SeriesSpec("PHAU.L", "WisdomTree Physical Gold (USD line)", currency="USD", income=False)
DBC = SeriesSpec("DBC.N", "Invesco DB Commodity Index Tracking", currency="USD")
CASH_SPEC = SeriesSpec("CASH", "cash at the cash rate", CASH, income=False)
# Long-history proxies (leonarduk/NestFeather#9879): static nestfeather-data files, oldest end of each chain.
SYN_10Y_ZC = SeriesSpec(
    "SYN_GILT_10Y_ZC",
    "synthetic 10y gilt from the BoE 10y zero-coupon yield (IUDMNZC)",
    SYNTHETIC_GILT,
    proxy=True,
    boe_code="IUDMNZC",
    duration=8,
)
SYN_20Y_ZC = SeriesSpec(
    "SYN_GILT_20Y_ZC",
    "synthetic 20y gilt from the BoE 20y zero-coupon yield (IUDLNZC)",
    SYNTHETIC_GILT,
    proxy=True,
    boe_code="IUDLNZC",
    duration=13,
)
SYN_LONG_10Y_ZC = SeriesSpec(
    "SYN_GILT_LONG_FROM_10Y_ZC",
    "synthetic long gilt: the BoE 10y zero-coupon yield (IUDMNZC) at a 13-year duration",
    SYNTHETIC_GILT,
    proxy=True,
    boe_code="IUDMNZC",
    duration=13,
)
SPGSCI = SeriesSpec("SPGSCI", "S&P GSCI commodity index (no collateral return, USD)", INDEX, currency="USD", proxy=True)
GOLD_FUTURE = SeriesSpec("GOLD", "COMEX gold front-month future (USD)", INDEX, currency="USD", income=False, proxy=True)
# Pre-1982 proxies: total-return indexes (so ``income=False``: nothing is missing from them).
US_MARKET = SeriesSpec(
    "US_MARKET", "US market total return (Ken French, daily, USD)", INDEX, currency="USD", income=False, proxy=True
)
US_SMALL_VALUE = SeriesSpec(
    "US_SMALL_VALUE",
    "US small-cap value total return (Ken French small/high B/M, daily, USD)",
    INDEX,
    currency="USD",
    income=False,
    proxy=True,
)
GOLD_FRANKFURT = SeriesSpec(
    "GOLD_FRANKFURT", "Frankfurt gold fixing in GBP (Bundesbank, to 1998-12)", INDEX, income=False, proxy=True
)
#: Interpolated monthly yields: no daily moves, so no stress horizon under a month on them.
MONTHLY_ONLY_DAYS = 28
# Asset-class proxies for index-linked, corporate bonds, property and pre-1984 commodities.
SYN_LINKER = SeriesSpec(
    "SYN_LINKER_FROM_10Y_REAL",
    "synthetic index-linked gilt: the BoE 10y real zero-coupon yield (IUDMRZC) at a 15-year duration plus RPI",
    SYNTHETIC_GILT,
    proxy=True,
    boe_code="IUDMRZC",
    duration=15,
    inflation_code="RPI",
)
SYN_CORP = SeriesSpec(
    "SYN_CORP_FROM_GILT_PLUS_US_SPREAD",
    "synthetic corporate bond: the BoE 10y gilt yield plus the US Baa-Treasury spread, at an 8-year duration",
    SYNTHETIC_GILT,
    proxy=True,
    boe_code="CORP_YIELD_PROXY",
    duration=8,
)
US_REAL_ESTATE = SeriesSpec(
    "US_REAL_ESTATE",
    "US real-estate companies total return (Ken French industry portfolio, daily, USD)",
    INDEX,
    currency="USD",
    income=False,
    proxy=True,
)
UK_PROPERTY = SeriesSpec(
    "UK_PROPERTY", "UK property companies (Land Securities, British Land, Hammerson), price only", INDEX, proxy=True
)
COMMODITIES_MONTHLY = SeriesSpec(
    "COMMODITIES_MONTHLY",
    "World Bank monthly commodity price index, interpolated daily (USD, price only)",
    INDEX,
    currency="USD",
    proxy=True,
    min_horizon_days=MONTHLY_ONLY_DAYS,
)
SYN_10Y_MONTHLY = SeriesSpec(
    "SYN_GILT_10Y_MONTHLY",
    "synthetic 10y gilt from the OECD monthly 10y gilt yield, interpolated daily",
    SYNTHETIC_GILT,
    proxy=True,
    boe_code="GILT10Y_MONTHLY",
    duration=8,
    min_horizon_days=MONTHLY_ONLY_DAYS,
)
SYN_LONG_MONTHLY = SeriesSpec(
    "SYN_GILT_LONG_MONTHLY",
    "synthetic long gilt: the OECD monthly 10y gilt yield, interpolated daily, at a 13-year duration",
    SYNTHETIC_GILT,
    proxy=True,
    boe_code="GILT10Y_MONTHLY",
    duration=13,
    min_horizon_days=MONTHLY_ONLY_DAYS,
)

# Equity style blocks: a Ken French US portfolio before a fund (total return, so ``income=False``).
US_LARGE_GROWTH = SeriesSpec(
    "US_LARGE_GROWTH",
    "US large-cap growth total return (Ken French big/low B/M, daily, USD)",
    INDEX,
    currency="USD",
    income=False,
    proxy=True,
)
US_LARGE_VALUE = SeriesSpec(
    "US_LARGE_VALUE",
    "US large-cap value total return (Ken French big/high B/M, daily, USD)",
    INDEX,
    currency="USD",
    income=False,
    proxy=True,
)
US_HIGH_DIVIDEND = SeriesSpec(
    "US_HIGH_DIVIDEND_MONTHLY",
    "US highest dividend-yield quintile total return (Ken French, monthly interpolated daily, USD)",
    INDEX,
    currency="USD",
    income=False,
    proxy=True,
    min_horizon_days=MONTHLY_ONLY_DAYS,
)
US_LOW_VARIANCE = SeriesSpec(
    "US_LOW_VARIANCE_MONTHLY",
    "US lowest return-variance quintile total return (Ken French, monthly interpolated daily, USD)",
    INDEX,
    currency="USD",
    income=False,
    proxy=True,
    min_horizon_days=MONTHLY_ONLY_DAYS,
)
IWF = SeriesSpec("IWF.N", "iShares Russell 1000 Growth", currency="USD")
IWD = SeriesSpec("IWD.N", "iShares Russell 1000 Value", currency="USD")
VHYL = SeriesSpec("VHYL.L", "Vanguard FTSE All-World High Dividend Yield", currency="GBP")
USMV = SeriesSpec("USMV.N", "iShares MSCI USA Min Vol Factor", currency="USD")

Route = Tuple[SeriesSpec, ...]

#: Asset-class block -> routes (each a chain, oldest series first). See the module docstring.
BLOCKS: Dict[str, Tuple[Route, ...]] = {
    "equity": ((VWRL,), (US_MARKET, IOO, IWRD)),
    "small_cap_value": ((US_SMALL_VALUE, IJS),),
    "equity_growth": ((US_LARGE_GROWTH, IWF),),
    "equity_value": ((US_LARGE_VALUE, IWD),),
    "equity_income": ((US_HIGH_DIVIDEND, VHYL),),
    "low_volatility": ((US_LOW_VARIANCE, USMV),),
    "long_gilts": ((SYN_LONG_MONTHLY, SYN_LONG_10Y_ZC, SYN_20Y_ZC, SYN_20Y, GLTL),),
    "intermediate_gilts": ((SYN_10Y_MONTHLY, SYN_10Y_ZC, SYN_10Y, IGLT),),
    "short_gilts": ((CASH_FOR_SHORT, IGLS),),
    "index_linked": ((SYN_LINKER, INXG),),
    "corporate_bonds": ((SYN_CORP, SLXX),),
    "gold": ((GOLD_FRANKFURT, GOLD_FUTURE, PHAU),),
    "commodities": ((COMMODITIES_MONTHLY, SPGSCI, DBC),),
    "property": ((US_REAL_ESTATE, UK_PROPERTY),),
    "cash": ((CASH_SPEC,),),
}


#: Presets listed first, in this order; the cash bucket is built from ``60_40``.
_LEADING_PRESETS: Tuple[str, ...] = ("60_40", "80_20", "cash_bucket_60_40")


def _build_presets() -> Dict[str, Dict[str, float]]:
    """Preset model mixes as block weights, in the order the tool lists them.

    All but ``cash_bucket_60_40`` are nestfeather built-in strategies, read from
    ``backend.common.strategies.backtest_presets`` so the two cannot drift
    (nestfeather#9710). ``cash_bucket_60_40`` starts from the 60/40 weights; its
    cash share depends on the withdrawal and is set in :func:`_preset_weights`.
    """
    builtins = backtest_presets()
    # The leading presets come first, in a fixed order that does not depend on how
    # nestfeather orders its strategies; a missing one is a KeyError. Any other
    # built-in follows in nestfeather's order, so a strategy nestfeather adds shows up
    # here rather than breaking this import. Every dict is copied so nothing here
    # can mutate nestfeather's definitions.
    sources = {key: "60_40" if key == "cash_bucket_60_40" else key for key in _LEADING_PRESETS}
    presets: Dict[str, Dict[str, float]] = {key: dict(builtins[source]) for key, source in sources.items()}
    presets.update({key: dict(weights) for key, weights in builtins.items() if key not in presets})
    return presets


PRESETS: Dict[str, Dict[str, float]] = _build_presets()

#: Preset windows: start date and what they cover. They run for five years (or to the latest data).
WINDOWS: Dict[str, Tuple[str, str]] = {
    "2008": ("2007-10-31", "global financial crisis, from the October 2007 equity peak"),
    "2020": ("2020-02-19", "Covid crash, from the February 2020 peak"),
    "2022": ("2021-12-31", "2022 rates and gilt shock, from the end of 2021"),
}


def _tool_errors(func: _F) -> _F:
    """Re-raise bad input and missing data as ``ToolError`` so the message reaches the client."""

    @functools.wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return func(*args, **kwargs)
        except (ValueError, FileNotFoundError) as exc:
            raise ToolError(f"{func.__name__} failed: {exc}") from exc

    return wrapper  # type: ignore[return-value]


# -- components: what the portfolio holds --


@dataclasses.dataclass
class Component:
    """One column of the backtest: an asset-class block, or one holding with its block as stand-in."""

    name: str
    block: str
    weight: float
    own: Optional[SeriesSpec] = None
    is_holding: bool = False
    value_gbp: Optional[float] = None

    def routes(self) -> List[Route]:
        own = (self.own,) if self.own is not None else ()
        return [route + own for route in BLOCKS[self.block]]

    def is_stand_in(self, spec: SeriesSpec) -> bool:
        if self.is_holding:
            return self.block != "cash" and spec is not self.own
        return spec.proxy


def _holding_block(holding: Dict[str, Any]) -> str:
    """The asset-class block that stands in for a holding before its own history starts."""
    if is_cash_instrument(holding.get("ticker"), holding.get("instrument_type")):
        return "cash"
    asset_class = str(holding.get("asset_class") or "").lower()
    name = str(holding.get("name") or "").lower()
    if asset_class == "bond":
        if "inflat" in name or "linked" in name:
            return "index_linked"
        if "ultrashort" in name or "ultra short" in name or "money market" in name:
            return "cash"
        if any(word in name for word in ("corporate", "credit", "income")):
            return "corporate_bonds"
        return "intermediate_gilts"
    if asset_class == "property":
        return "property"
    if asset_class == "commodity":
        # The recorded sub-asset class wins: SGLN.L is physical gold but is stored as
        # "ISHARES PHYSICAL METALS PLC ISH" (#847). The name is only a fallback.
        sub_asset_class = str(holding.get("sub_asset_class") or "").strip().lower()
        is_gold = sub_asset_class == "gold" if sub_asset_class else "gold" in name
        return "gold" if is_gold else "commodities"
    return "equity"


def _own_spec(holding: Dict[str, Any]) -> Optional[SeriesSpec]:
    ticker = str(holding.get("ticker") or "").strip().upper()
    if "." not in ticker or is_cash_instrument(ticker, holding.get("instrument_type")):
        return None
    currency = str(holding.get("currency") or "GBP").strip()
    income = str(holding.get("asset_class") or "").lower() != "commodity"
    return SeriesSpec(ticker, str(holding.get("name") or ticker), PRICE, currency=currency, income=income)


def _metadata_conflict(ticker: str, first: Dict[str, Any], other: Dict[str, Any]) -> Optional[str]:
    """A note when two accounts' holdings of ``ticker`` disagree on asset class or currency."""
    fields = [f for f in ("asset_class", "currency") if (first.get(f) or None) != (other.get(f) or None)]
    if not fields:
        return None
    detail = ", ".join(f"{f} {first.get(f)!r} vs {other.get(f)!r}" for f in fields)
    return f"{ticker}: accounts disagree on {detail}; used the first account's values"


def _owner_holdings(owner: str) -> Tuple[Dict[str, Tuple[Dict[str, Any], float]], List[str]]:
    """Priced holdings summed by ticker across accounts, plus notes on conflicting metadata."""
    with cache_only():
        portfolio = build_owner_portfolio(owner)
    values: Dict[str, Tuple[Dict[str, Any], float]] = {}
    notes: List[str] = []
    for account in portfolio.get("accounts") or []:
        for holding in account.get("holdings") or []:
            value = float(holding.get("market_value_gbp") or 0.0)
            ticker = str(holding.get("ticker") or "").strip().upper()
            if value <= 0 or not ticker:
                continue
            first, previous = values.get(ticker, (holding, 0.0))
            conflict = _metadata_conflict(ticker, first, holding)
            if conflict and conflict not in notes:
                notes.append(conflict)
            values[ticker] = (first, previous + value)
    return values, notes


def _owner_components(owner: str) -> Tuple[List[Component], float, List[str]]:
    values, notes = _owner_holdings(owner)
    total = sum(value for _, value in values.values())
    if total <= 0:
        raise ValueError(f"owner {owner!r} has no priced holdings")
    components = [
        Component(t, _holding_block(h), v / total, _own_spec(h), is_holding=True, value_gbp=round(v, 2))
        for t, (h, v) in sorted(values.items(), key=lambda item: -item[1][1])
    ]
    return components, total, notes


# -- input validation --


def _parse_date(value: Optional[str], field: str) -> Optional[pd.Timestamp]:
    if value is None or not str(value).strip():
        return None
    try:
        return pd.Timestamp(dt.date.fromisoformat(str(value).strip()))
    except ValueError:
        raise ValueError(f"{field} must be an ISO date (YYYY-MM-DD), got {value!r}") from None


def _cash_rate(cash_rate: Union[str, float, None]) -> Optional[float]:
    """``None`` for Bank Rate, else the fixed percent."""
    if cash_rate is None or (isinstance(cash_rate, str) and cash_rate.strip().lower() == "bank_rate"):
        return None
    try:
        rate = float(cash_rate)
    except (TypeError, ValueError):
        raise ValueError(f"cash_rate must be 'bank_rate' or a percent such as 4.5, got {cash_rate!r}") from None
    if isinstance(cash_rate, bool) or not 0 <= rate <= 20:
        raise ValueError(f"cash_rate must be between 0 and 20 percent, got {cash_rate!r}")
    return rate


def _check_weights(weights: Any) -> Dict[str, float]:
    if not isinstance(weights, dict) or not weights:
        raise ValueError(f"weights must map asset classes to weights; allowed: {', '.join(BLOCKS)}")
    unknown = sorted(k for k in weights if k not in BLOCKS)
    if unknown:
        raise ValueError(f"unknown asset class {unknown}; allowed: {', '.join(BLOCKS)}")
    clean = {}
    for key, raw in weights.items():
        if isinstance(raw, bool) or not isinstance(raw, (int, float)) or math.isnan(raw) or raw < 0:
            raise ValueError(f"weight for {key!r} must be a number >= 0, got {raw!r}")
        if raw > 0:
            clean[key] = float(raw)
    if abs(sum(clean.values()) - 1.0) > WEIGHT_TOLERANCE:
        raise ValueError(f"weights must sum to 1, got {sum(clean.values()):.4f}")
    return clean


def _preset_key(preset: str) -> str:
    key = preset.strip().lower().replace("/", "_").replace("-", "_").replace(" ", "_")
    if key not in PRESETS:
        raise ValueError(f"unknown preset {preset!r}; allowed: {', '.join(PRESETS)}")
    return key


def _preset_weights(preset: str, amount: float, withdrawal: Optional[float]) -> Dict[str, float]:
    key = _preset_key(preset)
    weights = dict(PRESETS[key])
    if key == "cash_bucket_60_40":
        yearly = DEFAULT_WITHDRAWAL_RATE * amount if withdrawal is None else float(withdrawal)
        if yearly < 0:
            raise ValueError("annual_withdrawal_gbp must be >= 0")
        bucket = min(1.0, CASH_BUCKET_YEARS * yearly / amount)
        weights = {"cash": bucket, **{k: v * (1 - bucket) for k, v in weights.items()}}
    return {k: v for k, v in weights.items() if v > 0}


@dataclasses.dataclass
class Request:
    plan: engine.Plan
    fixed_cash_rate: Optional[float]
    start: Optional[pd.Timestamp]
    end: Optional[pd.Timestamp]
    window: Optional[str]
    rolling: bool
    compare_months: int


def _check_plan(over_months: Any, contribution: Any, rebalance: str) -> Tuple[int, float, bool]:
    """``(over_months, contribution, annual rebalance)`` after validation."""
    if isinstance(over_months, bool) or not isinstance(over_months, int) or not 0 <= over_months <= MAX_OVER_MONTHS:
        raise ValueError(f"over_months must be a whole number from 0 to {MAX_OVER_MONTHS}, got {over_months!r}")
    if isinstance(contribution, bool) or not isinstance(contribution, (int, float)) or contribution < 0:
        raise ValueError(f"contribution_gbp must be a number >= 0, got {contribution!r}")
    mode = (rebalance or "none").strip().lower()
    if mode not in ("none", "annual"):
        raise ValueError(f"rebalance must be 'none' or 'annual', got {rebalance!r}")
    return over_months, float(contribution), mode == "annual"


def _flag(value: Any, field: str) -> bool:
    """A strict boolean: ``True``/``False``, or the strings ``"true"``/``"false"`` (any case)."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip().lower() in ("true", "false"):
        return value.strip().lower() == "true"
    raise ValueError(f"{field} must be true or false, got {value!r}")


def _check_dates(window: Optional[str], start: Optional[pd.Timestamp], end: Optional[pd.Timestamp], rolling: bool):
    if window is not None and window not in WINDOWS:
        raise ValueError(f"unknown window {window!r}; allowed: {', '.join(WINDOWS)}")
    if (window is None) == (start is None):
        raise ValueError("pass exactly one of window or start_date")
    if rolling and (window is not None or end is None):
        raise ValueError("rolling needs start_date and end_date (the range of monthly starts), not window")
    if start is not None and end is not None and start > end:
        raise ValueError(f"start_date {start.date()} is after end_date {end.date()}")


# -- series on the grid --


class Universe:
    """Every component's routes as series on the store's grid, chained per start date."""

    def __init__(self, store: SeriesStore, components: List[Component]) -> None:
        self.store = store
        self.components = components
        self.notes: List[str] = []

    def specs(self, ci: int, ri: int) -> List[SeriesSpec]:
        """Route ``ri`` of component ``ci`` without the series that are not stored."""
        return [spec for spec in self.components[ci].routes()[ri] if self.store.values(spec) is not None]

    def _arrays(self, ci: int, ri: int) -> List[np.ndarray]:
        return [self.store.values(spec) for spec in self.specs(ci, ri)]  # type: ignore[misc]

    def _firsts(self, ci: int, ri: int) -> List[Optional[int]]:
        return [self.store.first(spec) for spec in self.specs(ci, ri)]

    def route_at(self, ci: int, pos: int) -> Optional[int]:
        """The first route of component ``ci`` with history on grid position ``pos``."""
        for ri in range(len(self.components[ci].routes())):
            firsts = [f for f in effective_firsts(self._firsts(ci, ri), pos) if f is not None]
            if firsts and min(firsts) <= pos:
                return ri
        return None

    def earliest(self) -> int:
        """The first grid position at which every component has history."""
        firsts = []
        for ci, component in enumerate(self.components):
            starts = [f for ri in range(len(component.routes())) for f in self._firsts(ci, ri)]
            starts = [s for s in starts if s is not None]
            if not starts:
                raise ValueError(f"no stored history for {component.name} or its {component.block} stand-ins")
            firsts.append(min(starts))
        return max(firsts)

    def covered(self, pos: int) -> bool:
        """True when every component has a route with history on grid position ``pos``."""
        return all(self.route_at(ci, pos) is not None for ci in range(len(self.components)))

    def matrix(self, start: int, end: int) -> Tuple[np.ndarray, List[int]]:
        routes = [self.route_at(ci, start) for ci in range(len(self.components))]
        missing = [self.components[ci].name for ci, ri in enumerate(routes) if ri is None]
        if missing:
            raise ValueError(f"no stored history on {self.store.grid[start].date()} for {', '.join(missing)}")
        columns = [
            chain_window(self._arrays(ci, ri), self._firsts(ci, ri), start, end)  # type: ignore[arg-type]
            for ci, ri in enumerate(routes)
        ]
        # A NaN here would reach the NAV and fail far from its cause (leonarduk/NestFeather#685).
        unpriced = [self.components[ci].name for ci, column in enumerate(columns) if np.isnan(column).any()]
        if unpriced:
            raise ValueError(
                f"no stored value on some days between {self.store.grid[start].date()} and "
                f"{self.store.grid[end].date()} for {', '.join(unpriced)}"
            )
        return np.column_stack(columns), routes  # type: ignore[return-value]

    def cash(self, start: int, end: int) -> np.ndarray:
        return self.store.values(CASH_SPEC)[start : end + 1]  # type: ignore[index]


# -- disclosure --


def series_basis(
    spec: SeriesSpec,
    first_dividend: Optional[pd.Timestamp],
    begin: pd.Timestamp,
    stop: pd.Timestamp,
    confirmed_from: Optional[pd.Timestamp] = None,
):
    """``(basis, price_only_until)`` of ``spec`` over ``begin``..``stop``.

    ``confirmed_from`` is the date the stored dividends are complete from
    (leonarduk/NestFeather#9567). On or before the span's start (within
    ``CONFIRMED_GRACE`` after it, for a window that began on a weekend or
    holiday) the span is total return whatever was paid in it, none included: a
    confirmed non-payer is not missing data. Otherwise the dividends are known
    only from the earlier of ``confirmed_from`` and the first stored dividend:
    a span with neither by its end is price only, one with either inside it is
    partial up to that date (before it, unrecorded dividends may be missing;
    from it, the record is complete even if nothing was paid). That includes a
    record that starts on the span's last day: it is ``partial`` with
    ``price_only_until`` equal to that day, i.e. price only but for the last day.
    A first dividend within ``DIVIDEND_LAG`` of the start counts as total return.
    """
    if spec.kind not in (PRICE, INDEX) or not spec.income:
        return "total_return", None
    if confirmed_from is not None and confirmed_from <= begin + CONFIRMED_GRACE:
        return "total_return", None
    if first_dividend is not None and first_dividend <= begin + DIVIDEND_LAG:
        return "total_return", None
    known_from = [day for day in (first_dividend, confirmed_from) if day is not None and day <= stop]
    if not known_from:
        return "price_only", None
    return "partial", min(known_from).date().isoformat()


def _active_spans(firsts: List[Optional[int]], start: int, end: int) -> List[Tuple[int, int, int]]:
    """``(element, from, to)`` spans: at each position the last chain element already started is active."""
    points = sorted({start, *[f for f in firsts if f is not None and start < f <= end]})
    spans: List[Tuple[int, int, int]] = []
    for i, point in enumerate(points):
        active = max((k for k, f in enumerate(firsts) if f is not None and f <= point), default=None)
        stop = points[i + 1] - 1 if i + 1 < len(points) else end
        if active is None:
            continue
        if spans and spans[-1][0] == active:
            spans[-1] = (active, spans[-1][1], stop)
        else:
            spans.append((active, point, stop))
    return spans


Span = Tuple[SeriesSpec, int, int]


def _spans(universe: Universe, component: Component, route: Route, start: int, end: int) -> List[Span]:
    """``(series, from, to)`` grid positions each stored series of ``route`` was used for over ``start``..``end``."""
    specs = [spec for spec in route if universe.store.values(spec) is not None]
    firsts = effective_firsts([universe.store.first(spec) for spec in specs], start)
    return [(specs[element], begin, stop) for element, begin, stop in _active_spans(firsts, start, end)]


def _segment(universe: Universe, component: Component, span: Span) -> Dict[str, Any]:
    grid = universe.store.grid
    assert grid is not None
    spec, begin, stop = span
    loaded = universe.store.loaded(spec)
    basis, until = series_basis(
        spec,
        loaded.first_dividend if loaded else None,
        grid[begin],
        grid[stop],
        loaded.confirmed_from if loaded else None,
    )
    segment = {
        "series": spec.key,
        "description": spec.label,
        "from": grid[begin].date().isoformat(),
        "to": grid[stop].date().isoformat(),
        "basis": basis,
        "proxy": component.is_stand_in(spec),
    }
    if until:
        segment["price_only_until"] = until
    return segment


def _overall_basis(segments: Sequence[Dict[str, Any]]) -> str:
    kinds = {s["basis"] for s in segments}
    return kinds.pop() if len(kinds) == 1 else "partial"


def _row(universe: Universe, component: Component, spans: List[Span]) -> Dict[str, Any]:
    segments = [_segment(universe, component, span) for span in spans]
    row: Dict[str, Any] = {
        "holding" if component.is_holding else "block": component.name,
        "weight_pct": round(component.weight * 100, 2),
        "basis": _overall_basis(segments),
        "proxied": any(s["proxy"] for s in segments),
        "series": segments,
    }
    if component.is_holding:
        row = {**row, "block": component.block, "value_gbp": component.value_gbp}
    return row


def _window_spans(universe: Universe, start: int, end: int) -> List[List[Span]]:
    """Per component, the spans of the route it uses for a run from ``start`` to ``end``."""
    out = []
    for ci, component in enumerate(universe.components):
        route = component.routes()[universe.route_at(ci, start)]  # type: ignore[index]
        out.append(_spans(universe, component, route, start, end))
    return out


def _disclose(universe: Universe, spans: List[List[Span]]) -> List[Dict[str, Any]]:
    return [_row(universe, component, s) for component, s in zip(universe.components, spans)]


def _merge_spans(per_start: List[List[List[Span]]]) -> List[List[Span]]:
    """Per component, the union over starts: each series from its earliest to its latest day of use."""
    merged: List[List[Span]] = []
    for ci in range(len(per_start[0])):
        by_key: Dict[str, Span] = {}
        for spans in per_start:
            for spec, begin, stop in spans[ci]:
                seen = by_key.get(spec.key)
                by_key[spec.key] = (spec, min(begin, seen[1]), max(stop, seen[2])) if seen else (spec, begin, stop)
        merged.append(sorted(by_key.values(), key=lambda span: (span[1], span[2])))
    return merged


def _shares(rows: List[Dict[str, Any]]) -> Tuple[float, float, float]:
    """``(proxied, price-only, proxied share of invested)`` percentages of starting value."""
    proxied = sum(r["weight_pct"] for r in rows if r["proxied"])
    price_only = sum(r["weight_pct"] for r in rows if r["basis"] != "total_return")
    invested = sum(r["weight_pct"] for r in rows if r.get("block") != "cash")
    return proxied, price_only, (proxied / invested * 100 if invested else 0.0)


def _proxy_share(rows: List[Dict[str, Any]], start: pd.Timestamp, owner_mode: bool) -> Dict[str, Any]:
    proxied, price_only, of_invested = _shares(rows)
    out: Dict[str, Any] = {
        "proxy_share_pct": round(proxied, 1),
        "proxy_note": f"{proxied:.0f}% of starting value proxied for a {start.date().isoformat()} start",
        "price_only_share_pct": round(price_only, 1),
    }
    if owner_mode:
        out["proxy_share_of_invested_pct"] = round(of_invested, 1)
    return out


def _min_max(values: Sequence[float]) -> Dict[str, float]:
    return {"min": round(min(values), 1), "max": round(max(values), 1)}


def _rolling_proxy_share(
    per_start_rows: List[List[Dict[str, Any]]], first: pd.Timestamp, last: pd.Timestamp, owner_mode: bool
) -> Dict[str, Any]:
    """Proxy and price-only shares as min/max ranges across every rolling start."""
    shares = [_shares(rows) for rows in per_start_rows]
    proxied = _min_max([s[0] for s in shares])
    low, high = proxied["min"], proxied["max"]
    amount = f"{low:.0f}%" if round(low) == round(high) else f"{low:.0f}-{high:.0f}%"
    out: Dict[str, Any] = {
        "proxy_share_pct": proxied,
        "proxy_note": (
            f"{amount} of starting value proxied across {len(shares)} starts "
            f"from {first.date().isoformat()} to {last.date().isoformat()}"
        ),
        "price_only_share_pct": _min_max([s[1] for s in shares]),
    }
    if owner_mode:
        out["proxy_share_of_invested_pct"] = _min_max([s[2] for s in shares])
    return out


def _block_totals(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    totals: Dict[str, Dict[str, float]] = {}
    for row in rows:
        entry = totals.setdefault(row["block"], {"weight_pct": 0.0, "proxied_weight_pct": 0.0})
        entry["weight_pct"] += row["weight_pct"]
        entry["proxied_weight_pct"] += row["weight_pct"] if row["proxied"] else 0.0
    ordered = sorted(totals.items(), key=lambda item: -item[1]["weight_pct"])
    return [{"block": block, **{k: round(v, 2) for k, v in values.items()}} for block, values in ordered]


# -- runs --


def _position(grid: pd.DatetimeIndex, day: pd.Timestamp) -> int:
    return int(grid.searchsorted(day, side="left"))


def _last_position(grid: pd.DatetimeIndex, day: pd.Timestamp) -> int:
    return int(grid.searchsorted(day, side="right")) - 1


def _run(universe: Universe, start: int, end: int, plan: engine.Plan) -> Tuple[engine.Run, List[int]]:
    grid = universe.store.grid
    assert grid is not None
    matrix, routes = universe.matrix(start, end)
    weights = np.array([c.weight for c in universe.components])
    run = engine.simulate(grid[start : end + 1], matrix, universe.cash(start, end), weights, plan)
    return run, routes


def _window_bounds(universe: Universe, req: Request) -> Tuple[int, int, Dict[str, Any]]:
    grid = universe.store.grid
    assert grid is not None
    requested = pd.Timestamp(WINDOWS[req.window][0]) if req.window else req.start
    assert requested is not None
    end_day = req.end or (requested + pd.DateOffset(years=WINDOW_YEARS) if req.window else grid[-1])
    explicit_end = req.end is not None or req.window is not None
    wanted = _position(grid, requested)
    if wanted >= len(grid):
        raise ValueError(f"start {requested.date()} is after the latest stored day, {grid[-1].date()}")
    start = wanted if wanted < len(grid) and universe.covered(wanted) else max(wanted, universe.earliest())
    end = min(_last_position(grid, end_day), len(grid) - 1)
    if start >= end:
        raise ValueError(f"no stored history between {requested.date()} and {grid[end].date()} for every block")
    info: Dict[str, Any] = {"start_date": grid[start].date().isoformat(), "end_date": grid[end].date().isoformat()}
    if req.window:
        info["window"] = {"name": req.window, "description": WINDOWS[req.window][1]}
    if start != wanted:
        info["start_adjusted"] = (
            f"requested {requested.date()} but not every block has stored history then; "
            f"started on {grid[start].date()}, the first day all of them do"
        )
    if explicit_end and end_day > grid[-1]:
        info["end_adjusted"] = {
            "requested": end_day.date().isoformat(),
            "used": grid[end].date().isoformat(),
            "reason": "stored data ends before the requested end date",
        }
    return start, end, info


def _single(universe: Universe, req: Request) -> Dict[str, Any]:
    start, end, info = _window_bounds(universe, req)
    run, _ = _run(universe, start, end, req.plan)
    result = {**engine.summary(run), "path": engine.downsample(run)}
    out: Dict[str, Any] = {**info, "result": result}
    if req.plan.over_months > 1:
        lump, _ = _run(universe, start, end, dataclasses.replace(req.plan, over_months=0))
        out["lump_sum"] = {k: v for k, v in engine.summary(lump).items() if k != "invested_gbp"}
    return {**out, "_start": start, "_end": end}


# -- rolling --


def _rolling_starts(grid: pd.DatetimeIndex, first: pd.Timestamp, last: pd.Timestamp) -> List[int]:
    months = pd.date_range(first.to_period("M").to_timestamp(), last, freq="MS")
    days = [max(m, first) for m in months]
    return sorted({_position(grid, d) for d in days if _position(grid, d) < len(grid)})


def _compare(universe: Universe, start: int, req: Request) -> Optional[Dict[str, Any]]:
    grid = universe.store.grid
    assert grid is not None
    horizon_day = grid[start] + pd.DateOffset(months=req.compare_months)
    if horizon_day > grid[-1]:
        return None
    end = _last_position(grid, horizon_day)
    phased, _ = _run(universe, start, end, req.plan)
    lump, _ = _run(universe, start, end, dataclasses.replace(req.plan, over_months=0))
    return {
        "start": grid[start],
        "diff_pct": (phased.values[-1] - lump.values[-1]) / req.plan.amount * 100,
        "lump_pct": (lump.nav[-1] - 1) * 100,
        "phased_pct": (phased.nav[-1] - 1) * 100,
        "lump_low_pct": (lump.nav.min() - 1) * 100,
        "phased_low_pct": (phased.nav.min() - 1) * 100,
    }


def _rolling_stats(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    diffs = np.array([r["diff_pct"] for r in rows])
    best, worst = int(np.argmax(diffs)), int(np.argmin(diffs))
    by_year: Dict[str, List[float]] = {}
    for r in rows:
        by_year.setdefault(str(r["start"].year), []).append(r["diff_pct"])
    return {
        "phased_win_rate_pct": round(float((diffs > 0).mean()) * 100, 1),
        "diff_pct_of_amount": {
            "median": round(float(np.median(diffs)), 2),
            "best": {"pct": round(float(diffs[best]), 2), "start": rows[best]["start"].date().isoformat()},
            "worst": {"pct": round(float(diffs[worst]), 2), "start": rows[worst]["start"].date().isoformat()},
        },
        "median_return_pct": {
            "lump_sum": round(float(np.median([r["lump_pct"] for r in rows])), 2),
            "phased": round(float(np.median([r["phased_pct"] for r in rows])), 2),
        },
        "phased_low_shallower_pct": round(
            float(np.mean([r["phased_low_pct"] > r["lump_low_pct"] for r in rows])) * 100, 1
        ),
        "phased_win_rate_by_start_year_pct": {
            year: round(float(np.mean(np.array(values) > 0)) * 100, 1) for year, values in by_year.items()
        },
    }


def _rolling(universe: Universe, req: Request) -> Dict[str, Any]:
    grid = universe.store.grid
    assert grid is not None and req.start is not None and req.end is not None
    if req.plan.over_months < 2:
        raise ValueError("rolling compares phasing with a lump sum, so over_months must be at least 2")
    all_starts = _rolling_starts(grid, req.start, req.end)
    usable = [s for s in all_starts if universe.covered(s)]
    capped = usable[:MAX_ROLLING_STARTS]
    rows = [r for r in (_compare(universe, s, req) for s in capped) if r is not None]
    if not rows:
        raise ValueError("no monthly start in range has stored history for the whole comparison horizon")
    positions = [_position(grid, r["start"]) for r in rows]
    return {
        "rolling": {
            "over_months": req.plan.over_months,
            "compare_months": req.compare_months,
            "starts_evaluated": len(rows),
            "first_start": rows[0]["start"].date().isoformat(),
            "last_start": rows[-1]["start"].date().isoformat(),
            "skipped_before_data": len(all_starts) - len(usable),
            "skipped_horizon_past_data": len(capped) - len(rows),
            "truncated": len(usable) > MAX_ROLLING_STARTS,
            "max_starts": MAX_ROLLING_STARTS,
            **_rolling_stats(rows),
        },
        "_starts": positions,
    }


def _route_changes(universe: Universe, starts: List[int]) -> List[str]:
    """Notes for components whose later rolling starts run on a different route than the first."""
    grid = universe.store.grid
    assert grid is not None
    notes = []
    for ci, component in enumerate(universe.components):
        first_route = universe.route_at(ci, starts[0])
        changed = next((s for s in starts if universe.route_at(ci, s) != first_route), None)
        if changed is not None:
            route = universe.specs(ci, universe.route_at(ci, changed))  # type: ignore[arg-type]
            series = " -> ".join(spec.key for spec in route)
            notes.append(f"{component.name}: starts from {grid[changed].date()} use {series}")
    return notes


# -- the tool --


def _components_for(
    owner: Optional[str], preset: Optional[str], weights: Any, amount: Optional[float], withdrawal: Optional[float]
) -> Tuple[List[Component], float, Dict[str, Any], List[str]]:
    chosen = [name for name, value in (("owner", owner), ("preset", preset), ("weights", weights)) if value]
    if len(chosen) != 1:
        raise ValueError(f"pass exactly one of owner, preset or weights (got {', '.join(chosen) or 'none'})")
    if amount is not None and (isinstance(amount, bool) or not isinstance(amount, (int, float)) or amount <= 0):
        raise ValueError(f"amount_gbp must be a positive number, got {amount!r}")
    if owner:
        components, total, notes = _owner_components(owner.strip())
        return components, float(amount or total), {"mode": "owner", "owner": owner.strip()}, notes
    total = float(amount or DEFAULT_AMOUNT_GBP)
    mix = _preset_weights(preset, total, withdrawal) if preset else _check_weights(weights)
    components = [Component(block, block, weight) for block, weight in mix.items()]
    head = {"mode": "preset", "preset": _preset_key(preset)} if preset else {"mode": "weights"}
    return components, total, {**head, "weights_pct": {k: round(v * 100, 2) for k, v in mix.items()}}, []


def _load(components: List[Component], fixed_cash_rate: Optional[float], notes: List[str]) -> Universe:
    """Load every series the components can use, then fix the grid at the latest stored day."""
    store = SeriesStore(fixed_cash_rate)
    universe_notes: List[str] = list(notes)
    for component in components:
        for spec in dict.fromkeys(spec for route in component.routes() for spec in route):
            try:
                store.load(spec)
            except ValueError as exc:
                if spec is not component.own:
                    raise
                component.own = None
                universe_notes.append(f"{spec.key}: own history not used ({exc}); its {component.block} stand-in is")
    store.fix_grid(store.last_date())
    universe = Universe(store, components)
    universe.notes = universe_notes
    return universe


def _series_notes(universe: Universe, rows: List[Dict[str, Any]]) -> List[str]:
    """Load notes (FX conversion, repairs, synthetic construction) for the series the run used."""
    used = dict.fromkeys(segment["series"] for row in rows for segment in row["series"])
    notes = list(universe.notes)
    for key in used:
        loaded = universe.store.loaded_key(key)
        notes.extend(note for note in (loaded.notes if loaded else []) if note not in notes)
    return notes


def _rolling_disclosure(universe: Universe, req: Request, body: Dict[str, Any], owner_mode: bool):
    """Rows over the union of every start's series, and proxy shares as ranges across starts."""
    grid = universe.store.grid
    assert grid is not None
    starts = body.pop("_starts")
    body["rolling"]["route_changes"] = _route_changes(universe, starts)
    per_start = []
    for start in starts:
        end = _last_position(grid, grid[start] + pd.DateOffset(months=req.compare_months))
        per_start.append(_window_spans(universe, start, end))
    per_start_rows = [_disclose(universe, spans) for spans in per_start]
    rows = _disclose(universe, _merge_spans(per_start))
    return rows, _rolling_proxy_share(per_start_rows, grid[starts[0]], grid[starts[-1]], owner_mode)


def _single_disclosure(universe: Universe, body: Dict[str, Any], owner_mode: bool):
    grid = universe.store.grid
    assert grid is not None
    start, end = body.pop("_start"), body.pop("_end")
    rows = _disclose(universe, _window_spans(universe, start, end))
    return rows, _proxy_share(rows, grid[start], owner_mode)


def _assemble(universe: Universe, head: Dict[str, Any], req: Request, body: Dict[str, Any]) -> Dict[str, Any]:
    owner_mode = head["mode"] == "owner"
    if req.rolling:
        rows, shares = _rolling_disclosure(universe, req, body, owner_mode)
    else:
        rows, shares = _single_disclosure(universe, body, owner_mode)
    key = "holdings" if owner_mode else "blocks"
    extra = {"blocks": _block_totals(rows)} if owner_mode else {}
    return {
        "disclaimer": DISCLAIMER,
        **head,
        "amount_gbp": round(req.plan.amount, 2),
        "over_months": req.plan.over_months,
        "contribution_gbp": req.plan.contribution,
        "cash_rate": "bank_rate" if req.fixed_cash_rate is None else req.fixed_cash_rate,
        "rebalance": "annual" if req.plan.rebalance else "none",
        **body,
        **shares,
        key: rows,
        **extra,
        "data_notes": _series_notes(universe, rows),
    }


@_tool_errors
def backtest_portfolio(
    owner: Optional[str] = None,
    preset: Optional[str] = None,
    weights: Optional[Dict[str, float]] = None,
    window: Optional[str] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    amount_gbp: Optional[float] = None,
    over_months: int = 0,
    contribution_gbp: float = 0.0,
    cash_rate: Union[str, float] = "bank_rate",
    rebalance: str = "none",
    rolling: bool = False,
    compare_months: int = 12,
    annual_withdrawal_gbp: Optional[float] = None,
) -> Dict[str, Any]:
    """Backtest current holdings or a model mix through stored history: worst fall, recovery, values, phasing.

    Historical arithmetic on stored series only (never a live fetch); not advice.
    Pass exactly one of ``owner`` (today's holdings replayed, each on its own
    price history where it covers the window, else its asset-class block),
    ``preset`` (``60_40``, ``80_20``, ``cash_bucket_60_40``, ``permanent``,
    ``all_weather``, ``golden_butterfly``) or ``weights`` (asset class -> weight
    summing to 1; classes: ``equity``, ``small_cap_value``, ``equity_growth``,
    ``equity_value``, ``equity_income``, ``low_volatility``, ``long_gilts``,
    ``intermediate_gilts``, ``short_gilts``, ``index_linked``,
    ``corporate_bonds``, ``gold``, ``commodities``, ``property``, ``cash``).
    ``cash_bucket_60_40`` holds 3 years of ``annual_withdrawal_gbp`` (default
    4% of the amount) in cash and the rest 60/40; ``annual_withdrawal_gbp`` is
    ignored by every other input.

    Window: ``window`` (``2008`` from 2007-10-31, ``2020`` from 2020-02-19,
    ``2022`` from 2021-12-31; five years or to the latest data) or
    ``start_date``/``end_date`` (ISO; end defaults to the latest data). If a
    block has no stored history on the start date the start moves to the first
    day all do, reported in ``start_adjusted`` (with the long-history proxies,
    equity, small-cap value, gilts, gold, commodities and cash reach 1970 (USD-priced
    proxies 1971), property 1971, index-linked 1985 and corporate bonds 1986); an end
    after the latest stored day is cut there, reported in ``end_adjusted`` {requested, used}.

    ``amount_gbp`` defaults to the owner's total value, else 100000.
    ``over_months`` > 1 phases the amount in from cash in equal monthly
    tranches (``lump_sum`` then shows the lump-sum run for comparison).
    ``contribution_gbp`` adds that much every month. ``cash_rate`` is
    ``bank_rate`` (BoE IUDBEDR, accrued daily) or a fixed percent; it applies
    to cash holdings, the cash block and cash awaiting phasing. ``rebalance``
    is ``none`` or ``annual`` (every 12 months from the start).

    ``rolling=true`` (needs ``start_date``, ``end_date`` and ``over_months``
    >= 2) runs every monthly start in that range, comparing phasing with a lump
    sum ``compare_months`` (default 12) later: win rate, median and extreme
    differences (% of the amount), and win rate by start year. Starts are the
    first business day of each month, except that a mid-month ``start_date``
    is itself the first start. At most 300 starts (``truncated``).

    Returns ``result`` (``invested_gbp``, ``final_value_gbp``, ``worst_fall``
    {pct, peak_date, trough_date, recovery_date, months_to_recover (peak to
    recovery, null if not recovered)}, ``horizons`` {1y, 3y, 5y, end: date,
    value_gbp, return_pct}, ``path`` of at most 120 {date, value_gbp}) or
    ``rolling``. Falls and returns are per unit, so contributions do not count
    as gains. Disclosure: ``blocks`` (or ``holdings`` plus per-block
    ``blocks`` totals) list each series used with dates, ``basis``
    (``total_return``, ``price_only``, or ``partial`` with
    ``price_only_until``) and ``proxy``; ``proxy_share_pct``/``proxy_note``
    give the share of starting value that was proxied, and
    ``price_only_share_pct`` the share with any price-only span. Stored
    dividends are reinvested on ex-dates; most LSE dividend histories start in
    2013-14, so earlier spans of income funds are price only, unless the
    stored dividends are confirmed complete from before the span (then it is
    total return even when nothing was paid). In rolling mode
    the series lists cover every start (each series from its first to its last
    day of use; ``route_changes`` says from which start a route changes), and
    ``proxy_share_pct``/``price_only_share_pct`` are {min, max} across starts.
    ``data_notes`` list FX conversions, data repairs and conflicting holding
    metadata.
    """

    start, end = _parse_date(start_date, "start_date"), _parse_date(end_date, "end_date")
    rolling = _flag(rolling, "rolling")
    _check_dates(window, start, end, rolling)
    phasing, contribution, annual = _check_plan(over_months, contribution_gbp, rebalance)
    if isinstance(compare_months, bool) or not isinstance(compare_months, int) or not 1 <= compare_months <= 120:
        raise ValueError(f"compare_months must be a whole number from 1 to 120, got {compare_months!r}")
    fixed_rate = _cash_rate(cash_rate)
    components, amount, head, notes = _components_for(owner, preset, weights, amount_gbp, annual_withdrawal_gbp)
    req = Request(
        plan=engine.Plan(amount, phasing, contribution, annual),
        fixed_cash_rate=fixed_rate,
        start=start,
        end=end,
        window=window,
        rolling=rolling,
        compare_months=compare_months,
    )
    universe = _load(components, fixed_rate, notes)
    body = _rolling(universe, req) if req.rolling else _single(universe, req)
    return _assemble(universe, head, req, body)


def register_backtest_tools(server: Any) -> None:
    """Register ``backtest_portfolio`` on ``server``."""

    server.tool()(backtest_portfolio)
