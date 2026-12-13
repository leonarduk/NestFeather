"""MCP tool ``get_ingest_status``: did an import load, and what did it drop? (#219)

Reads the per-run import summaries the nestfeather backend records for every import
(``backend.common.import_runs``, leonarduk/NestFeather#11769): the source file name,
when it ran, whether it succeeded, how many rows were read, accepted, rejected and
already stored, why rows were rejected, and which instruments had no ticker.

Read-only: it never re-runs an import and never reads a statement file. It sees only
what the backend recorded, so imports made before that shipped have no record.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from backend.auth import request_identity
from backend.common.authz import ensure_owner_access
from backend.common.errors import PermissionDeniedError
from backend.common.portfolio_loader import list_portfolios
from mcp.server.mcpserver.exceptions import ToolError

logger = logging.getLogger(__name__)

try:
    # Public, request-free since leonarduk/NestFeather#11797 (was the private backend.routes._accounts).
    from backend.common.accounts_root import resolve_accounts_root_from_state, resolve_owner_directory
except ModuleNotFoundError as exc:  # an nestfeather backend from before leonarduk/NestFeather#11797
    if exc.name not in ("backend.common.accounts_root", "backend.common"):
        raise
    resolve_accounts_root_from_state = None  # type: ignore[assignment]
    resolve_owner_directory = None  # type: ignore[assignment]
try:
    from backend.common.import_runs import MAX_RUNS, list_import_runs
except ModuleNotFoundError as exc:  # an nestfeather backend from before leonarduk/NestFeather#11769
    # Only "the module itself is absent" is the old-backend case; a missing dependency
    # inside it (or an ImportError of another kind) is a real fault and must surface.
    if exc.name not in ("backend.common.import_runs", "backend.common"):
        raise
    list_import_runs = None  # type: ignore[assignment]
    MAX_RUNS = 50

UNAVAILABLE = (
    "the nestfeather backend records no import runs (backend.common.import_runs, "
    "leonarduk/NestFeather#11769); update the nestfeather checkout"
)
ACCOUNTS_UNAVAILABLE = (
    "the nestfeather backend has no backend.common.accounts_root (resolve_accounts_root_from_state, "
    "resolve_owner_directory; leonarduk/NestFeather#11797); update the nestfeather checkout"
)
DEFAULT_LIMIT = 10

NOTES = [
    "Only imports made after the backend began recording runs appear; earlier imports have no record.",
    "rows_rejected counts rows the import skipped (the reason is in rejects); rows_duplicate counts rows "
    "already stored, which are not errors. status is 'partial' when any row was rejected and 'failed' when "
    "the file could not be parsed or written (see error; rows_read is then 0).",
    "unmapped_symbols are instruments an imported row names but gives no ticker for; importers do not look "
    "tickers up. That is not list_unmapped_symbols, which checks stored holdings and transactions against "
    "known instruments. rejects and unmapped_symbols are capped per run, while the row counts are exact.",
    "source matches a provider (e.g. hargreaves, moneyhub) or a source file name, ignoring case.",
]


def _accounts_root() -> Any:
    # No request here: the backend resolves the configured accounts root from config alone,
    # the same root the HTTP app falls back to (backend.common.accounts_root).
    return resolve_accounts_root_from_state()


def _checked_limit(limit: int) -> int:
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_RUNS:
        raise ToolError(f"get_ingest_status failed: limit must be a whole number from 1 to {MAX_RUNS}, got {limit!r}")
    return limit


def _named_owner(owner: str, accounts_root: Any) -> str:
    """The stored spelling of ``owner``, once the caller is known to be allowed to read it."""
    directory = resolve_owner_directory(accounts_root, owner)
    name = directory.name if directory is not None else owner
    ensure_owner_access(request_identity(), name, accounts_root)
    if directory is None:
        raise ToolError(f"get_ingest_status failed: owner {owner!r} not found; owners come from list_owners")
    return name


def _all_owners(accounts_root: Any) -> tuple[List[str], int, int]:
    """Every owner the caller may read, how many were refused, and how many could not be checked."""
    allowed: List[str] = []
    refused = errored = 0
    identity = request_identity()  # the caller, not an owner: a failure here is not a per-owner error
    for name in sorted({str(p.get("owner") or "") for p in list_portfolios()} - {""}):
        try:
            ensure_owner_access(identity, name, accounts_root)
        except PermissionDeniedError:
            refused += 1
        except (ValueError, OSError, RuntimeError) as exc:
            # An authz fault for one owner must not hide the others; it is counted, never named.
            logger.exception(
                "get_ingest_status: access check failed for an owner (%s); leaving it out", type(exc).__name__
            )
            errored += 1
        else:
            allowed.append(name)
    return allowed, refused, errored


def get_ingest_status(
    owner: Optional[str] = None,
    account: Optional[str] = None,
    source: Optional[str] = None,
    limit: int = DEFAULT_LIMIT,
) -> Dict[str, Any]:
    """Did a statement import load, and what did it drop? Recorded runs, newest first.

    Use it when imported data looks wrong (missing BUYs, odd tickers): it says
    whether the file loaded, how many rows were read, accepted and rejected (and
    why), and which imported rows named an instrument but gave no ticker. For
    stored symbols that match no known instrument use list_unmapped_symbols.
    Read-only: it never re-runs an import. ``owner`` is from list_owners (omit for every owner you may read);
    ``account`` keeps runs that touched that account; ``source`` keeps one
    provider (e.g. ``hargreaves``) or one file name. Both match the whole name in any
    case, never part of it. ``limit`` is 1-50 (default 10).
    Returns ``{owners_checked, owners_not_authorised, owners_errored, count, runs, notes}``.
    ``count`` is the number of runs returned (at most ``limit``), not the number matching. Each
    run is ``{id, owner, provider, source_file, accounts, started_at, finished_at,
    status, error, rows_read, rows_accepted, rows_rejected, rows_duplicate,
    rejects, unmapped_symbols}`` with ``status`` succeeded, partial or failed.
    Only imports recorded since the backend began keeping runs appear.
    """
    if list_import_runs is None:
        raise ToolError(f"get_ingest_status failed: {UNAVAILABLE}")
    if resolve_accounts_root_from_state is None or resolve_owner_directory is None:
        raise ToolError(f"get_ingest_status failed: {ACCOUNTS_UNAVAILABLE}")
    limit = _checked_limit(limit)
    owner = (owner or "").strip() or None
    try:
        accounts_root = _accounts_root()
        if owner is not None:
            owners, refused, errored = [_named_owner(owner, accounts_root)], 0, 0
        else:
            owners, refused, errored = _all_owners(accounts_root)
        # account/source matching is list_import_runs' documented contract: exact, case-insensitive,
        # source against provider or file name (leonarduk/NestFeather#11799).
        found = [run for name in owners for run in list_import_runs(name, account=account, source=source, limit=limit)]
    except (PermissionDeniedError, ValueError, OSError, RuntimeError) as exc:
        raise ToolError(f"get_ingest_status failed: {exc}") from exc
    # Sort on the datetimes: serialised ISO strings only order correctly when every offset matches.
    found.sort(key=lambda run: run.started_at, reverse=True)
    notes = list(NOTES)
    if errored:
        notes.append(
            f"{errored} owner(s) could not have their access checked because of an internal error and are "
            "missing from this listing; it is incomplete. Retry, or name an owner to see the error."
        )
    returned = found[:limit]
    return {
        "owners_checked": owners,
        "owners_not_authorised": refused,
        "owners_errored": errored,
        "count": len(returned),
        "runs": [run.model_dump(mode="json") for run in returned],
        "notes": notes,
    }


def register_ingest_tools(server: Any) -> None:
    """Register ``get_ingest_status`` on ``server``."""

    server.tool()(get_ingest_status)
