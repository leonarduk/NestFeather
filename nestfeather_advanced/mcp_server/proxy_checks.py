"""Inputs for checking an instrument's ``proxy`` block against the data root (#547).

The schema and the validator live in nestfeather (``backend.common.instrument_proxy``,
leonarduk/NestFeather#9480); nothing here re-implements them. This module only gathers
what :func:`validate_proxy` needs from the data root -- the stored ``timeseries/meta``
series a ``proxy.daily`` segment may point at, and the ``long_history`` columns the
annual-returns CSV actually has -- so ``add_instrument`` and ``get_data_quality_report``
judge proxies the same way. Read-only.
"""

from __future__ import annotations

import csv
import logging
from pathlib import Path
from typing import Any, Dict, FrozenSet, Iterable, List, Optional, Set

from backend.common.instrument_proxy import LONG_HISTORY_COLUMNS, LONG_HISTORY_RELATIVE_PATH, validate_proxy
from backend.timeseries.cache import list_cached_meta_tickers

logger = logging.getLogger(__name__)


def known_series_tickers(meta_dir: Optional[Path] = None) -> Set[str]:
    """``SYMBOL.EXCHANGE`` of every stored meta series.

    ``meta_dir`` (a local ``timeseries/meta`` directory) is listed directly; without
    it the backend's configured cache is listed (local or S3).
    """
    if meta_dir is None:
        pairs: Iterable = list_cached_meta_tickers()
    else:
        stems = (path.stem for path in meta_dir.glob("*.parquet")) if meta_dir.is_dir() else ()
        pairs = (stem.rpartition("_")[::2] for stem in stems)
    return {f"{symbol}.{exchange}".upper() for symbol, exchange in pairs if symbol and exchange}


def long_history_columns(data_root: Optional[Path]) -> FrozenSet[str]:
    """The documented ``long_history`` columns that the data root's CSV actually has.

    The CSV header also carries non-return columns (``year``, ``uk_cpi_inflation``,
    ``gbp_per_usd``: an FX level, never a return to weight), so only the schema's
    documented columns count. Without a readable CSV, all documented columns do.
    """
    path = Path(data_root) / LONG_HISTORY_RELATIVE_PATH if data_root else None
    if path is None or not path.is_file():
        return LONG_HISTORY_COLUMNS
    try:
        with path.open(encoding="utf-8", newline="") as fh:
            header = next(csv.reader(fh), [])
    except (OSError, UnicodeDecodeError) as exc:
        logger.warning("Cannot read long-history CSV header %s: %s", path, exc)
        return LONG_HISTORY_COLUMNS
    return LONG_HISTORY_COLUMNS & {column.strip() for column in header}


def proxy_problems(meta: Dict[str, Any], known_tickers: Set[str], columns: FrozenSet[str]) -> List[str]:
    """``validate_proxy`` with the data root's stored series and long-history columns."""
    return validate_proxy(meta, known_tickers=known_tickers, long_history_columns=columns)
