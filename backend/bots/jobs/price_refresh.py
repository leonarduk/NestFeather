"""Desktop price-refresh job, run by the bot scheduler (``backend.bots.adapters``).

After refreshing prices the optional trading agent can be triggered. The
behaviour is controlled via the ``NESTFEATHER_ENABLE_TRADING_AGENT`` environment
variable so installs can enable or disable automated trading without code
changes.

The bot runner (``backend.bots``) records every run on the Bots page, skips a
scheduled firing when the bot is disabled there, and runs jobs inside
:func:`backend.auth.system_job_context`. A refresh failure is logged and
returned as an ``{"error": ...}`` result rather than raised.
"""

from __future__ import annotations

import logging
import os
from datetime import UTC, datetime

from backend.common.prices import refresh_prices
from backend.logging_setup import sanitise_exception_traceback, sanitise_log_value

try:  # trading agent is optional; skip if missing
    import trading_agent  # type: ignore
except Exception:  # pragma: no cover - only hit when package missing
    trading_agent = None

logger = logging.getLogger(__name__)


def _run_refresh():
    _refresh_failed = False
    try:
        result = refresh_prices()
    except Exception as exc:
        logger.error(
            "Price refresh failed: %s; traceback: %s",
            sanitise_log_value(exc),
            sanitise_exception_traceback(exc),
        )
        ts = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        result = {"error": str(exc), "tickers": [], "snapshot": {}, "timestamp": ts}
        _refresh_failed = True

    # Skip the trading agent when prices are unavailable — running it against an
    # empty or stale snapshot could produce incorrect trade signals.
    if (
        not _refresh_failed
        and os.getenv("NESTFEATHER_ENABLE_TRADING_AGENT", "").lower() in {"1", "true", "yes"}
        and trading_agent is not None
    ):
        trading_agent.run()

    return result
