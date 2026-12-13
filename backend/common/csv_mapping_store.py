"""Saved CSV column mappings, one per named provider (#12332).

A mapping holds only column names and formats, no financial data, so one
household-wide file (``csv_mappings.json``, beside ``property.json``) is kept
rather than one per owner.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Dict

from backend.common.accounts_store import LocalAccountsStore, S3AccountsStore
from backend.common.conditional_store import PreconditionFailed
from backend.common.csv_mapping import ColumnMapping
from backend.common.property import _documents
from backend.logging_setup import sanitise_log_value

logger = logging.getLogger(__name__)

MAPPINGS_FILE = "csv_mappings.json"
_WRITE_ATTEMPTS = 10
MAX_MAPPINGS = 100


class MappingsBusyError(RuntimeError):
    """The file kept changing under a write, which was therefore not made."""


def _load(documents: Any) -> tuple[Dict[str, Any], str | None]:
    stored = documents.read(MAPPINGS_FILE)
    if stored is None:
        return {}, None
    try:
        loaded = json.loads(stored.data.decode("utf-8-sig"))
    except ValueError as exc:
        # Left untouched: refuse to overwrite a file we cannot read.
        raise MappingsBusyError(f"{MAPPINGS_FILE} could not be read") from exc
    mappings = loaded.get("mappings") if isinstance(loaded, dict) else None
    if not isinstance(mappings, dict):
        raise MappingsBusyError(f"{MAPPINGS_FILE} could not be read")
    return mappings, stored.tag


def read_mappings(store: LocalAccountsStore | S3AccountsStore) -> Dict[str, Dict[str, Any]]:
    """Every saved mapping that still validates, by provider name."""
    try:
        mappings, _ = _load(_documents(store))
    except MappingsBusyError as exc:
        logger.warning("No saved mappings: %s", sanitise_log_value(exc))
        return {}
    valid: Dict[str, Dict[str, Any]] = {}
    for name, raw in mappings.items():
        try:
            valid[name] = ColumnMapping.model_validate(raw).model_dump()
        except ValueError:
            logger.warning("Skipping invalid saved mapping %s", sanitise_log_value(name))
    return dict(sorted(valid.items(), key=lambda item: item[0].casefold()))


def _change(store: LocalAccountsStore | S3AccountsStore, apply: Any) -> bool:
    documents = _documents(store)
    for _ in range(_WRITE_ATTEMPTS):
        mappings, tag = _load(documents)
        if not apply(mappings):
            return False
        data = (json.dumps({"mappings": mappings}, indent=2) + "\n").encode("utf-8")
        try:
            documents.write(MAPPINGS_FILE, data, expect_tag=tag)
        except PreconditionFailed:
            continue
        return True
    raise MappingsBusyError("The saved mappings are being changed; try again")


def save_mapping(store: LocalAccountsStore | S3AccountsStore, name: str, mapping: ColumnMapping) -> None:
    def apply(mappings: Dict[str, Any]) -> bool:
        if name not in mappings and len(mappings) >= MAX_MAPPINGS:
            raise ValueError(f"At most {MAX_MAPPINGS} mappings can be saved")
        mappings[name] = mapping.model_dump()
        return True

    _change(store, apply)


def delete_mapping(store: LocalAccountsStore | S3AccountsStore, name: str) -> bool:
    def apply(mappings: Dict[str, Any]) -> bool:
        return mappings.pop(name, None) is not None

    return _change(store, apply)
