"""``get_run_log``: recent batch/job outcomes from the backend's bot run records (#223).

The backend keeps one run document per job (``backend.bots.runs``, the last 50 runs
each, including skipped and failed ones). This reads them; it never runs a job and
never writes.

Stored ``error`` fields are full Python tracebacks (``backend.bots.runner``), and
``summary`` can embed an exception message, so neither is returned as stored. Both go
through the backend's ``mask_secrets`` (``backend.logging_setup``, leonarduk/NestFeather#11798:
``redact_token`` for the configured Telegram token, ``sanitise_log_value`` for a single
line, then generic ``key=value`` / bearer credential masking), then are cut down:
``error`` to its final exception line (never a stack frame), and both capped at
``MAX_TEXT_CHARS``. Against an nestfeather without ``mask_secrets`` the tool refuses
rather than return unmasked text. The raw ``report`` is not returned, as it can hold
per-owner digest items; only its top-level numeric entries are, as ``counts``.
"""

from __future__ import annotations

import datetime as dt
import math
import re
from typing import Any, Callable, Dict, List, Optional

from backend import logging_setup
from backend.bots import registry, runs
from mcp.server.mcpserver.exceptions import ToolError

DEFAULT_LIMIT = 20
MAX_LIMIT = 100
MAX_TEXT_CHARS = 300
UNPARSEABLE = "<error text withheld: no exception line found>"

_FRAME = re.compile(r'^\s*(File "|Traceback \(most recent call last\))')
_TRACEBACK = "Traceback (most recent call last)"
UNAVAILABLE = (
    "the nestfeather backend has no backend.logging_setup.mask_secrets (leonarduk/NestFeather#11798), so run "
    "records cannot be returned with credentials masked; update the nestfeather checkout"
)


def _mask_secrets() -> Callable[[str], str]:
    """The backend's ``mask_secrets``, looked up at call time; ``ToolError`` if it has none.

    An nestfeather from before leonarduk/NestFeather#11798 has no ``mask_secrets``; a
    ``backend.logging_setup`` that fails to import still raises at module import.
    """
    masker = getattr(logging_setup, "mask_secrets", None)
    if masker is None:
        raise ToolError(UNAVAILABLE)
    return masker


def _clean(text: str) -> str:
    """Single line, configured token redacted, obvious credentials masked (backend ``mask_secrets``), capped.

    Fails closed: without ``mask_secrets`` nothing is returned, whichever caller asks.
    """
    line = _mask_secrets()(text)
    return line if len(line) <= MAX_TEXT_CHARS else line[: MAX_TEXT_CHARS - 1] + "…"


def _is_body(line: str) -> bool:
    """Not a traceback frame (``File ...`` / header) and not indented source or caret text."""
    return not _FRAME.match(line) and not line.startswith((" ", "\t"))


def error_line(error: Optional[str]) -> Optional[str]:
    """The exception line of a stored error, cleaned; None if blank.

    For a traceback (chained ones included) only the *last* ``Traceback`` block is read and
    its exception line is the first unindented line after the frames; the rest of a
    multi-line exception message is dropped. A stored error with no traceback (e.g.
    ``"Bot timed out"``) is a plain message: a single line is kept as it is and, for
    several lines, the last unindented one is returned. If no such line exists the text is
    withheld (``UNPARSEABLE``) rather than guessing at an earlier line.
    """
    if not error or not error.strip():
        return None
    lines = [ln for ln in error.splitlines() if ln.strip()]
    starts = [i for i, ln in enumerate(lines) if ln.startswith(_TRACEBACK)]
    if starts:
        candidates = [ln for ln in lines[starts[-1]:] if _is_body(ln)]
        picked = candidates[0] if candidates else UNPARSEABLE
    else:
        candidates = [ln for ln in lines if _is_body(ln)]
        picked = candidates[-1] if candidates else UNPARSEABLE
    return _clean(picked.strip())


def _counts(report: Any) -> Dict[str, float]:
    if not isinstance(report, dict):
        return {}
    return {
        str(k): v
        for k, v in report.items()
        if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
    }


def _utc(value: dt.datetime) -> dt.datetime:
    """Aware UTC; a naive value is taken as UTC (``RunRecord`` does the same on load)."""
    return value.replace(tzinfo=dt.timezone.utc) if value.tzinfo is None else value.astimezone(dt.timezone.utc)


def _iso(value: Optional[dt.datetime]) -> Optional[str]:
    return _utc(value).isoformat() if value else None


def _duration(value: Optional[float]) -> Optional[float]:
    """Seconds, or None when unknown (a running job) or not a finite number."""
    return value if value is not None and math.isfinite(value) else None


def _entry(record: runs.RunRecord) -> Dict[str, Any]:
    return {
        "job": record.bot_id,
        "run_id": record.id,
        "trigger": record.trigger,
        "status": record.status,
        "started_at": _iso(record.started_at),
        "finished_at": _iso(record.finished_at),
        "duration_seconds": _duration(record.duration_seconds),
        "summary": _clean(record.summary) if record.summary else None,
        "counts": _counts(record.report),
        "error": error_line(record.error),
    }


def _parse_since(since: Optional[str]) -> Optional[dt.datetime]:
    if since is None or not since.strip():
        return None
    try:
        parsed = dt.datetime.fromisoformat(since.strip())
    except ValueError:
        raise ToolError(f"since must be an ISO date or datetime (e.g. 2026-09-29), got {since!r}") from None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.timezone.utc)


def get_run_log(job: Optional[str] = None, since: Optional[str] = None, limit: int = DEFAULT_LIMIT) -> Dict[str, Any]:
    """Recent batch/job runs, newest first: status, start/end times, counts and any error.

    Use it to find out whether a scheduled job (price refresh, dividend refresh,
    pension report, bots...) ran, failed or was skipped. Read-only; it reads the
    backend's stored run records and never runs anything. Only jobs the backend
    records as bots appear; it holds the last 50 runs per job.

    ``job`` is a job (bot) id such as ``price-refresh``; omit for all jobs.
    ``since`` is an ISO date or datetime (UTC if no zone): only runs started at or
    after it. ``limit`` is 1-100 (default 20).

    Returns ``{count, runs, unreadable}``. Each run is ``{job, run_id, trigger,
    status, started_at, finished_at, duration_seconds, summary, counts, error}``.
    ``status`` is ``ok``, ``failed``, ``partial``, ``skipped`` or ``running``
    (``finished_at`` and ``duration_seconds`` are null while it runs). ``counts`` holds the numeric top-level entries of the
    run's report (e.g. rows updated). ``error`` is only the final exception line,
    credentials masked, never a stack trace. ``unreadable`` lists jobs whose
    history failed to load.
    """

    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_LIMIT:
        raise ToolError(f"limit must be an integer from 1 to {MAX_LIMIT}, got {limit!r}")
    cutoff = _parse_since(since)
    _mask_secrets()  # fail closed before reading any record on an nestfeather without it
    try:
        known = [bot.id for bot in registry.list_bots()]
    except Exception as exc:  # noqa: BLE001 - only a ToolError's message reaches the client
        raise ToolError(f"get_run_log failed: {_clean(f'{type(exc).__name__}: {exc}')}") from exc
    job = (job or "").strip() or None
    if job is not None and job not in known:
        raise ToolError(f"unknown job {job!r}; known jobs: {', '.join(sorted(known))}")
    collected: List[runs.RunRecord] = []
    unreadable: List[Dict[str, str]] = []
    for bot_id in [job] if job else known:
        try:
            collected.extend(runs.list_runs(bot_id))
        except Exception as exc:  # noqa: BLE001 - reported per job, like get_data_freshness
            unreadable.append({"job": bot_id, "error": _clean(f"{type(exc).__name__}: {exc}")})
    if cutoff is not None:
        collected = [r for r in collected if _utc(r.started_at) >= cutoff]
    collected.sort(key=lambda r: _utc(r.started_at), reverse=True)
    rows = [_entry(r) for r in collected[:limit]]
    return {"count": len(rows), "runs": rows, "unreadable": unreadable}


def register_run_log_tools(server: Any) -> None:
    """Register ``get_run_log`` on ``server``."""

    server.tool()(get_run_log)
