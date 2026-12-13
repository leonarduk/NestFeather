"""Admin MCP tool that adds an instrument to the data root (``add_instrument``, #413).

It automates what adding a ticker by hand took (leonarduk/nestfeather-data#25):

1. look up the provider's quote currency, name and ISIN (an ISIN the provider
   does not supply -- yfinance reports ``'-'`` for most LSE lines -- is left out,
   never guessed; one whose country prefix does not fit the exchange is left
   out too, since yfinance finds ISINs by a name search that is not
   exchange-qualified and a London line can get a US namesake's ISIN,
   leonarduk/NestFeather#9295);
2. write ``instruments/<EX>/<SYM>.json`` in the shape of the existing files,
   classified with nestfeather's ``classify_instrument`` plus the data root's
   ``instrument_classification_overrides.json`` (what
   ``scripts/classify_instruments.py --write`` would add);
3. for a pence quote, tag the currency ``GBX`` and add a ``0.01`` entry to
   ``scaling_overrides.json`` (the nestfeather-data #22 convention);
4. backfill the price history with nestfeather's ``run_all_tickers``;
5. report first/last dates, row count, the largest daily moves, the rows the
   read-time spike guard would drop, and any currency/scale switch inside the
   history (Yahoo's IBGS.L moves from euro cents to pounds on 2009-01-02);
6. optionally add a ``proxy`` block (#547), checked with nestfeather's
   ``validate_proxy`` against the data root's stored series and long-history
   columns; a block with problems is refused.

Dry run is the default: the provider lookups and a preview history fetch are
done in memory and nothing is written anywhere. A real run writes under the
configured data root, never overwrites an existing instrument file, and refuses
a history with a scale switch unless ``allow_scale_switch`` is set. The tool is
in the ``admin`` toolset (see ``tool_switches``).
"""

from __future__ import annotations

import datetime as dt
import functools
import json
import logging
import math
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Tuple, TypeVar

import pandas as pd
from backend import config_module
from backend.common.instrument_classification import (
    OVERRIDES_FILENAME,
    classify_instrument,
    load_classification_overrides,
)
from backend.timeseries.fetch_yahoo_timeseries import YAHOO_PRICE_BASIS, get_yahoo_suffix, normalize_history
from backend.timeseries.outlier_guard import drop_zero_volume_spikes
from mcp.server.mcpserver.exceptions import ToolError

from nestfeather_advanced.mcp_server.proxy_checks import known_series_tickers, long_history_columns, proxy_problems

logger = logging.getLogger(__name__)

DEFAULT_HISTORY_DAYS = 365 * 30
MAX_HISTORY_DAYS = 365 * 60
TOP_MOVES = 5
SCALING_OVERRIDES_FILENAME = "scaling_overrides.json"
PENCE_SCALING = 0.01

# A day-on-day close ratio beyond this factor (either way) that the series does not
# revert from is a unit/currency switch, not a market move (IBGS.L: ~104x).
SCALE_SWITCH_FACTOR = 10.0
# Rows either side whose median close must also differ by the factor ("does not revert").
SCALE_SWITCH_WINDOW = 10

PRICE_BASIS_NOTE = (
    "Closes are the provider's (Yahoo) traded closes: split-adjusted, not dividend-adjusted "
    "(auto_adjust=False), the basis nestfeather stores (leonarduk/NestFeather#9340). Dividends are "
    "stored separately, so total return is not in these closes."
)

_SYMBOL_RE = re.compile(r"^[A-Z0-9-]{1,12}$")
_EXCHANGE_RE = re.compile(r"^[A-Z]{1,6}$")
_ISIN_RE = re.compile(r"^[A-Z]{2}[A-Z0-9]{9}[0-9]$")
# ISIN country prefixes expected for a home listing, by exchange code; exchanges not
# listed are not checked. London's set matches data_quality_tools.LSE_ISIN_PREFIXES.
_EXCHANGE_ISIN_PREFIXES: Dict[str, frozenset] = {
    "L": frozenset({"GB", "IE", "JE", "GG", "IM", "LU", "XS"}),
    "N": frozenset({"US"}),
    "US": frozenset({"US"}),
    "DE": frozenset({"DE"}),
    "F": frozenset({"DE"}),
}
_INSTRUMENT_TYPES = {"ETF": "ETF", "EQUITY": "Equity", "ETC": "ETC", "MUTUALFUND": "Fund"}


class ProviderInfo(NamedTuple):
    """What the provider reports for a symbol, raw (normalised by :func:`build_metadata`)."""

    currency: Optional[str]
    name: Optional[str]
    isin: Optional[str]
    quote_type: Optional[str]


@dataclass(frozen=True)
class Targets:
    """Where a real run writes, all under (or configured next to) the data root."""

    data_root: Path
    instruments_dir: Path
    scaling_overrides: Path
    classification_overrides: Path
    timeseries_file: str

    def instrument_file(self, symbol: str, exchange: str) -> Path:
        return self.instruments_dir / exchange / f"{symbol}.json"


# ── Provider and backend adapters (monkeypatched in tests) ────────────────────


def lookup_provider(yahoo_symbol: str) -> ProviderInfo:
    """Quote currency, name, ISIN and quote type from yfinance."""
    import yfinance as yf

    stock = yf.Ticker(yahoo_symbol)
    info = stock.info or {}
    currency = info.get("currency")
    if not currency:
        fast = getattr(stock, "fast_info", None)
        currency = getattr(fast, "currency", None) if fast is not None else None
    try:
        isin = stock.isin
    except Exception as exc:  # yfinance scrapes this; a failure means "not supplied"
        logger.info("No ISIN from the provider for %s: %s", yahoo_symbol, exc)
        isin = None
    name = info.get("longName") or info.get("shortName")
    return ProviderInfo(currency=currency, name=name, isin=isin, quote_type=info.get("quoteType"))


def fetch_history_preview(symbol: str, exchange: str, days: int) -> pd.DataFrame:
    """Daily history from Yahoo, in memory only (no cache or data-root write).

    Normalised with nestfeather's ``normalize_history``, as its Yahoo fetch does.
    nestfeather's own fetch is not used here because it skips a ticker that has no
    instrument file yet, which is the case for every dry run.
    """
    import yfinance as yf

    yahoo_symbol = symbol + get_yahoo_suffix(exchange)
    end = dt.date.today()
    raw = yf.Ticker(yahoo_symbol).history(
        start=end - dt.timedelta(days=days), end=end, interval="1d", **YAHOO_PRICE_BASIS
    )
    if raw.empty:
        return raw
    return normalize_history(raw, yahoo_symbol, "Yahoo")


def _clear_backend_caches() -> None:
    """Forget cached "unknown ticker"/empty-history answers from before the instrument file existed."""
    from backend.common import instruments
    from backend.timeseries import cache, fetch_meta_timeseries, ticker_validator

    for cached in (
        instruments.get_instrument_meta,
        instruments._persisted_metadata_exchanges,
        ticker_validator.is_valid_ticker,
        fetch_meta_timeseries._resolve_exchange_from_metadata_cached,
        cache._load_meta_timeseries_cached,
        cache._memoized_range_cached,
        cache._load_meta_parquet_cached,
    ):
        cached.cache_clear()


def backfill_history(full_ticker: str, days: int) -> bool:
    """Run nestfeather's ``run_all_tickers`` for one ticker; True when it stored data."""
    from backend.timeseries.fetch_meta_timeseries import run_all_tickers

    _clear_backend_caches()
    return bool(run_all_tickers([full_ticker], days=days))


def load_stored_history(symbol: str, exchange: str) -> pd.DataFrame:
    """The parquet a backfill wrote, read back as stored."""
    from backend.timeseries.cache import load_cached_meta_timeseries_full

    return load_cached_meta_timeseries_full(symbol, exchange)


def configured_targets(symbol: str, exchange: str) -> Targets:
    """Paths under the configured data root (``DATA_ROOT`` overrides config.yaml)."""
    from backend.timeseries.cache import meta_timeseries_cache_path

    data_root = config_module.config.data_root
    if data_root is None:
        raise ValueError("no data root is configured (data_root in config.yaml or DATA_ROOT)")
    root = Path(data_root)
    return Targets(
        data_root=root,
        instruments_dir=root / "instruments",
        scaling_overrides=root / SCALING_OVERRIDES_FILENAME,
        classification_overrides=root / OVERRIDES_FILENAME,
        timeseries_file=str(meta_timeseries_cache_path(symbol, exchange)),
    )


# ── Pure helpers ──────────────────────────────────────────────────────────────


def parse_ticker(ticker: str) -> Tuple[str, str]:
    """``"gltl.l"`` -> ``("GLTL", "L")``; the exchange suffix is required."""
    text = (ticker or "").strip().upper()
    symbol, _, exchange = text.rpartition(".")
    if not symbol or not _SYMBOL_RE.match(symbol) or not _EXCHANGE_RE.match(exchange):
        raise ValueError(f"ticker must be SYMBOL.EXCHANGE, e.g. GLTL.L or GDX.N; got {ticker!r}")
    get_yahoo_suffix(exchange)  # ValueError for an exchange the provider fetch cannot map
    return symbol, exchange


def provider_currency(raw: Optional[str]) -> Optional[str]:
    """Quote currency as stored: Yahoo's ``GBp`` (pence) becomes ``GBX``."""
    text = (raw or "").strip()
    if not text:
        return None
    if text in ("GBp", "GBX", "GBx"):
        return "GBX"
    return text.upper()


def isin_check_digit_ok(isin: str) -> bool:
    """True when ``isin`` (already shaped like one) has the right ISO 6166 check digit.

    Letters become their numbers (A=10 ... Z=35), then the Luhn sum runs over the
    digits, doubling every second one from the right of the body.
    """
    digits = "".join(str(int(char, 36)) for char in isin[:-1])
    total = 0
    for position, char in enumerate(reversed(digits)):
        value = int(char) * (2 if position % 2 == 0 else 1)
        total += value - 9 if value > 9 else value
    return (10 - total % 10) % 10 == int(isin[-1])


def _isin_text(raw: Any) -> str:
    return raw.strip().upper() if isinstance(raw, str) else ""


def provider_isin(raw: Any) -> Optional[str]:
    """The ISIN when the provider supplied a well-formed one with a valid check digit, else ``None`` (never guessed)."""
    text = _isin_text(raw)
    return text if _ISIN_RE.match(text) and isin_check_digit_ok(text) else None


def isin_fits_exchange(isin: str, exchange: str) -> bool:
    """False when ``isin``'s country prefix is not one expected on ``exchange`` (unknown exchanges pass)."""
    expected = _EXCHANGE_ISIN_PREFIXES.get(exchange.upper())
    return expected is None or isin[:2] in expected


def build_metadata(
    symbol: str,
    exchange: str,
    info: ProviderInfo,
    overrides: Dict[str, Dict[str, Any]],
) -> Dict[str, Any]:
    """The instrument file's content, keyed and ordered like the existing files."""
    full = f"{symbol}.{exchange}"
    meta: Dict[str, Any] = {
        "ticker": full,
        "name": (info.name or "").strip(),
        "exchange": exchange,
        "currency": provider_currency(info.currency),
    }
    quote_type = (info.quote_type or "").strip().upper()
    if quote_type:
        meta["instrumentType"] = _INSTRUMENT_TYPES.get(quote_type, quote_type.title())
    isin = provider_isin(info.isin)
    if isin and isin_fits_exchange(isin, exchange):
        meta["isin"] = isin
    meta["morningStarRating"] = ""
    meta.update(classify_instrument(meta, overrides.get(full)))
    return meta


def _sorted_closes(df: pd.DataFrame) -> pd.DataFrame:
    frame = df.reset_index(drop=True).copy()
    frame["Date"] = pd.to_datetime(frame["Date"])
    frame["Close"] = pd.to_numeric(frame["Close"], errors="coerce")
    frame = frame[frame["Close"] > 0].sort_values("Date", kind="stable").reset_index(drop=True)
    return frame


def _day(value: Any) -> str:
    return pd.Timestamp(value).date().isoformat()


def _volume(value: Any) -> Optional[float]:
    number = pd.to_numeric(value, errors="coerce")
    return None if pd.isna(number) else float(number)


def largest_moves(frame: pd.DataFrame, top: int = TOP_MOVES) -> List[Dict[str, Any]]:
    """The ``top`` largest absolute close-to-close moves, with dates and volume."""
    change = frame["Close"] / frame["Close"].shift(1) - 1
    moves = []
    for idx in change.abs().dropna().sort_values(ascending=False).index[:top]:
        moves.append(
            {
                "date": _day(frame.at[idx, "Date"]),
                "previous_date": _day(frame.at[idx - 1, "Date"]),
                "previous_close": float(frame.at[idx - 1, "Close"]),
                "close": float(frame.at[idx, "Close"]),
                "change_pct": round(float(change[idx]) * 100, 2),
                "volume": _volume(frame.at[idx, "Volume"]) if "Volume" in frame.columns else None,
            }
        )
    return moves


def _describe_factor(level: float) -> str:
    """``0.0096`` -> ``"~104x down"``."""
    return f"~{max(level, 1 / level):.0f}x {'down' if level < 1 else 'up'}"


def scale_switches(frame: pd.DataFrame) -> List[Dict[str, Any]]:
    """Day-on-day jumps of ``SCALE_SWITCH_FACTOR``x or more that the series does not revert from."""
    close = frame["Close"]
    ratio = close / close.shift(1)
    switches = []
    for idx in ratio[(ratio >= SCALE_SWITCH_FACTOR) | (ratio <= 1 / SCALE_SWITCH_FACTOR)].index:
        before = close.iloc[max(0, idx - SCALE_SWITCH_WINDOW) : idx].median()
        after = close.iloc[idx : idx + SCALE_SWITCH_WINDOW].median()
        level = after / before
        if level < SCALE_SWITCH_FACTOR and level > 1 / SCALE_SWITCH_FACTOR:
            continue  # a one-off bad print that reverts, not a level shift
        switches.append(
            {
                "date": _day(frame.at[idx, "Date"]),
                "previous_close": float(close.iloc[idx - 1]),
                "close": float(close.iloc[idx]),
                "level_change": _describe_factor(float(level)),
                "factor": float(f"{float(level):.4g}"),
            }
        )
    return switches


def guard_drops(frame: pd.DataFrame, symbol: str, exchange: str) -> List[Dict[str, Any]]:
    """Rows nestfeather's read-time zero-volume spike guard would hide."""
    kept = drop_zero_volume_spikes(frame, ticker=symbol, exchange=exchange)
    dropped = frame.loc[frame.index.difference(kept.index)]
    return [
        {
            "date": _day(row["Date"]),
            "close": float(row["Close"]),
            "volume": _volume(row.get("Volume")),
            "source": row.get("Source"),
        }
        for _, row in dropped.iterrows()
    ]


def history_checks(df: pd.DataFrame, symbol: str, exchange: str) -> Dict[str, Any]:
    """First/last dates, rows, largest moves, guard drops and scale switches of ``df``."""
    frame = _sorted_closes(df) if not df.empty else df
    if frame.empty:
        return {"rows": 0, "first_date": None, "last_date": None}
    return {
        "rows": int(len(frame)),
        "first_date": _day(frame["Date"].iloc[0]),
        "last_date": _day(frame["Date"].iloc[-1]),
        "largest_moves": largest_moves(frame),
        "guard_drops": guard_drops(frame, symbol, exchange),
        "scale_switches": scale_switches(frame),
    }


# ── File writes (real run only) ──────────────────────────────────────────────


def _write_instrument_file(path: Path, meta: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # "x": fail rather than overwrite, even if the file appeared since the check.
    with path.open("x", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(meta, indent=2, ensure_ascii=False) + "\n")


def plan_scaling_override(path: Path, symbol: str, exchange: str) -> Tuple[str, Optional[float]]:
    """``("add" | "present" | "conflict", existing value)`` for a ``0.01`` pence entry."""
    table = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    existing = (table.get(exchange) or {}).get(symbol)
    if existing is None:
        return "add", None
    if math.isclose(float(existing), PENCE_SCALING):
        return "present", float(existing)
    return "conflict", float(existing)


def _add_scaling_override(path: Path, symbol: str, exchange: str) -> None:
    # Read bytes: read_text() would translate CRLF away before it can be detected.
    raw = path.read_bytes().decode("utf-8") if path.exists() else "{}"
    newline = "\r\n" if "\r\n" in raw else "\n"  # keep the file's line endings
    table = json.loads(raw)
    table.setdefault(exchange, {})[symbol] = PENCE_SCALING
    text = json.dumps(table, indent=2, ensure_ascii=False) + "\n"
    # The table is shared by the whole data root: write a sibling temp file and swap it in,
    # so a crash mid-write cannot leave it truncated.
    tmp = path.with_name(f".{path.name}.tmp")
    try:
        tmp.write_text(text.replace("\n", newline), encoding="utf-8", newline="")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


# ── The tool ─────────────────────────────────────────────────────────────────


def _clean_days(history_days: int) -> int:
    if isinstance(history_days, bool) or not isinstance(history_days, int):
        raise ValueError("history_days must be a whole number of days")
    if not 1 <= history_days <= MAX_HISTORY_DAYS:
        raise ValueError(f"history_days must be between 1 and {MAX_HISTORY_DAYS}")
    return history_days


def _scaling_plan(targets: Targets, meta: Dict[str, Any], symbol: str, exchange: str, warnings: List[str]):
    if meta["currency"] != "GBX":
        return None
    action, existing = plan_scaling_override(targets.scaling_overrides, symbol, exchange)
    if action == "conflict":
        warnings.append(
            f"{SCALING_OVERRIDES_FILENAME} already has {exchange}.{symbol} = {existing}; left unchanged, "
            "check it against the GBX quote."
        )
    return {
        "path": str(targets.scaling_overrides),
        "entry": {exchange: {symbol: PENCE_SCALING}},
        "action": action,
    }


def _proxy_report(targets: Targets, meta: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """``{block, problems}`` for the instrument's ``proxy``, or None when none was given."""
    if "proxy" not in meta:
        return None
    meta_dir = None if targets.timeseries_file.startswith("s3://") else Path(targets.timeseries_file).parent
    known = known_series_tickers(meta_dir)
    problems = proxy_problems(meta, known, long_history_columns(targets.data_root))
    return {"block": meta["proxy"], "problems": problems}


def _refusals(
    targets: Targets, meta: Dict[str, Any], history: Dict[str, Any], symbol: str, exchange: str, allow_switch: bool
) -> List[str]:
    reasons = []
    if targets.instrument_file(symbol, exchange).exists():
        reasons.append(f"{targets.instrument_file(symbol, exchange)} already exists; it is never overwritten.")
    if not meta["currency"]:
        reasons.append("the provider reports no quote currency; it is never guessed.")
    if not meta["name"]:
        reasons.append("the provider reports no name for this ticker.")
    if not history["rows"]:
        reasons.append("the provider returned no price history.")
    if history.get("scale_switches") and not allow_switch:
        dates = ", ".join(s["date"] for s in history["scale_switches"])
        reasons.append(
            f"the history switches currency/scale on {dates} ({history['scale_switches'][0]['level_change']} "
            "level shift that does not revert); pass allow_scale_switch=true to add it anyway."
        )
    return reasons


def _isin_warning(raw: Any, meta: Dict[str, Any], exchange: str) -> Optional[str]:
    """Why no ISIN is written: none supplied, malformed, a bad check digit, or a prefix misfitting the exchange."""
    if "isin" in meta:
        return None
    supplied = provider_isin(raw)
    if supplied:
        return (
            f"the provider's ISIN {supplied} has a {supplied[:2]} prefix that does not fit exchange {exchange}; "
            "it is not written, since it may belong to a same-symbol company elsewhere "
            "(leonarduk/NestFeather#9295). Add it by hand once checked (e.g. a depositary interest)."
        )
    text = _isin_text(raw)
    if _ISIN_RE.match(text):
        return f"the provider's ISIN {text} fails its check digit, so none is written; add the right one by hand."
    if text and text != "-":  # "-" is the provider's own "none" placeholder
        return f"the provider's ISIN {raw.strip()!r} is malformed, so none is written."
    return "no ISIN: the provider did not supply one, so none is written."


def _report(ticker: str, dry_run: bool, targets: Targets, meta: Dict[str, Any]) -> Dict[str, Any]:
    symbol, exchange = meta["ticker"].split(".")
    return {
        "ticker": ticker,
        "dry_run": dry_run,
        "status": "dry_run" if dry_run else "written",
        "target_root": str(targets.data_root),
        "files": {
            "instrument": {"path": str(targets.instrument_file(symbol, exchange)), "content": meta},
            "scaling_override": None,
            "timeseries": {"path": targets.timeseries_file},
        },
        "classification": {key: meta.get(key) for key in ("asset_class", "sector")},
        "price_basis": PRICE_BASIS_NOTE,
        "refusals": [],
        "warnings": [],
    }


def _check_real_run_target(targets: Targets) -> None:
    if not targets.instruments_dir.is_dir():
        raise ValueError(f"instruments directory {targets.instruments_dir} does not exist under the data root")
    if targets.timeseries_file.startswith("s3://"):
        raise ValueError("the timeseries cache is on S3; add_instrument only writes to a local data root")


def _add_scaling_or_roll_back(
    targets: Targets, instrument_path: Path, created_timeseries: bool, symbol: str, exchange: str
) -> None:
    """Add the pence entry; if that fails, remove the files this call created before re-raising."""
    try:
        _add_scaling_override(targets.scaling_overrides, symbol, exchange)
    except (ValueError, OSError) as exc:
        instrument_path.unlink(missing_ok=True)
        if created_timeseries:
            Path(targets.timeseries_file).unlink(missing_ok=True)
        removed = "instrument file and timeseries file were" if created_timeseries else "instrument file was"
        raise ValueError(f"could not update {SCALING_OVERRIDES_FILENAME} ({exc}); the new {removed} removed.") from exc


def _write_all(report: Dict[str, Any], targets: Targets, meta: Dict[str, Any], days: int) -> None:
    """Instrument file, history backfill, then the pence entry; a failed step undoes the earlier ones."""
    symbol, exchange = meta["ticker"].split(".")
    instrument_path = targets.instrument_file(symbol, exchange)
    created_timeseries = not Path(targets.timeseries_file).exists()
    _write_instrument_file(instrument_path, meta)
    if not backfill_history(meta["ticker"], days):
        instrument_path.unlink()  # the file this call created; nothing else was written
        raise ValueError(
            f"run_all_tickers stored no history for {meta['ticker']}; the new instrument file was removed."
        )
    written = [str(instrument_path), targets.timeseries_file]
    scaling = report["files"]["scaling_override"]
    if scaling is not None and scaling["action"] == "add":
        _add_scaling_or_roll_back(targets, instrument_path, created_timeseries, symbol, exchange)
        written.append(str(targets.scaling_overrides))
    report["files_written"] = written
    stored = history_checks(load_stored_history(symbol, exchange), symbol, exchange)
    report["stored_history"] = stored
    if stored.get("scale_switches") and not report["history"].get("scale_switches"):
        report["warnings"].append("the stored history has a scale switch the preview did not; inspect it.")


def add_instrument(
    ticker: str,
    dry_run: bool = True,
    history_days: int = DEFAULT_HISTORY_DAYS,
    allow_scale_switch: bool = False,
    proxy: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Core of the ``add_instrument`` tool (see :func:`register_admin_tools`)."""
    symbol, exchange = parse_ticker(ticker)
    days = _clean_days(history_days)
    targets = configured_targets(symbol, exchange)
    info = lookup_provider(symbol + get_yahoo_suffix(exchange))
    meta = build_metadata(symbol, exchange, info, load_classification_overrides(targets.classification_overrides))
    if proxy is not None:
        meta["proxy"] = proxy
    report = _report(f"{symbol}.{exchange}", dry_run is not False, targets, meta)
    report["proxy"] = _proxy_report(targets, meta)
    report["provider"] = info._asdict()
    report["history"] = history_checks(fetch_history_preview(symbol, exchange, days), symbol, exchange)
    report["history"]["source"] = "Yahoo preview fetch, in memory"
    report["files"]["scaling_override"] = _scaling_plan(targets, meta, symbol, exchange, report["warnings"])
    if "�" in meta["name"]:  # U+FFFD: the provider sent bytes it could not decode
        report["warnings"].append("the provider's name has an undecodable character; check it before a real run.")
    isin_warning = _isin_warning(info.isin, meta, exchange)
    if isin_warning:
        report["warnings"].append(isin_warning)
    if Path(targets.timeseries_file).exists():
        report["warnings"].append("a timeseries file already exists; a real run merges into it.")
    report["refusals"] = _refusals(targets, meta, report["history"], symbol, exchange, allow_scale_switch)
    if report["proxy"] and report["proxy"]["problems"]:
        report["refusals"].append(f"the proxy block is invalid: {'; '.join(report['proxy']['problems'])}.")
    if report["refusals"]:
        report["status"] = "refused"
        return report
    if report["dry_run"]:
        return report
    _check_real_run_target(targets)
    _write_all(report, targets, meta, days)
    return report


_F = TypeVar("_F", bound=Callable[..., Any])


def _tool_errors(func: _F) -> _F:
    """Only a ``ToolError``'s message reaches an mcp 2.x client, so convert bad input to one."""

    @functools.wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return func(*args, **kwargs)
        except (ValueError, OSError) as exc:
            raise ToolError(f"add_instrument failed: {exc}") from exc

    return wrapper  # type: ignore[return-value]


def register_admin_tools(server: Any) -> None:
    """Register ``add_instrument`` on ``server`` (``admin`` toolset)."""

    @server.tool(
        name="add_instrument",
        description=(
            "Admin: adds a new instrument (ticker as SYMBOL.EXCHANGE, e.g. GLTL.L or GDX.N) to the data "
            "root: writes instruments/<EX>/<SYM>.json with the provider's name, quote currency and ISIN "
            "(an ISIN the provider does not supply, or whose country prefix does not fit the exchange, is "
            "left out, never guessed), asset_class/sector from "
            "nestfeather's classifier, a 0.01 scaling_overrides.json entry for a pence (GBX) quote, and "
            "backfills history_days of daily prices (default 30 years). dry_run=true (the default) "
            "writes nothing and returns the would-be files plus history checks: first/last dates, rows, "
            "largest daily moves with volume, rows the spike guard would drop, and currency/scale "
            "switches. It refuses (status 'refused', reasons in refusals) when the instrument file "
            "already exists, the provider has no currency or history, or the history switches scale "
            "(e.g. ~100x, pence vs pounds) unless allow_scale_switch=true. Optional proxy: the "
            "instrument file's proxy block ({daily: [{ticker, weight, currency?, scale?, from?, to?}], "
            "long_history: [{column, weight}], basis, rationale, reviewed}), which says which stored "
            "series stand in before the instrument's own history; it is checked against the stored "
            "series and long-history columns, returned as proxy {block, problems}, and any problem "
            "refuses the call. Run it with dry_run=false only after the user has reviewed a dry run. "
            "Returns target_root, files, history, proxy, price_basis (closes are traded prices, "
            "split- but not dividend-adjusted), warnings and, for a real run, files_written and "
            "stored_history."
        ),
    )
    @_tool_errors
    def add_instrument_tool(
        ticker: str,
        dry_run: bool = True,
        history_days: int = DEFAULT_HISTORY_DAYS,
        allow_scale_switch: bool = False,
        proxy: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        return add_instrument(ticker, dry_run, history_days, allow_scale_switch, proxy)
