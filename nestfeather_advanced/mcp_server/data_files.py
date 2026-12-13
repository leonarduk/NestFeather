"""MCP tools that read raw files from the NestFeather data area.

``list_data_files`` and ``read_data_file`` let an assistant look at the source files
behind the curated tools, e.g. ``accounts/alex/ISA_transactions.json``, when no
curated tool answers the question. Paths are relative to the data root: the
backend config's ``data_root`` locally (which ``backend.config`` fills from the
``DATA_ROOT`` env var when set), or the ``DATA_BUCKET`` bucket when the backend
runs with ``app_env == "aws"`` (the same switch ``load_account_record`` uses), so
``accounts/<owner>/<file>`` means the same thing in both. ``boto3`` is imported
lazily: it comes from the nestfeather backend's requirements, which the MCP
server's Lambda image installs.

Read-only and always registered, on the same trusted-caller footing as
``get_portfolio(owner)``, which already exposes every owner's data. Guard rails:
paths must stay inside the root (no absolute paths, ``..`` or symlink escapes),
hidden segments such as ``.git`` are refused, only text formats in
``ALLOWED_SUFFIXES`` are listed or read, and a file larger than ``MAX_READ_BYTES``
is refused rather than truncated so a model never reasons over half a file.
"""

from __future__ import annotations

import functools
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Callable, Dict, List, Tuple, TypeVar

from mcp.server.mcpserver.exceptions import ToolError

from backend.common.data_loader import resolve_default_accounts_root
from backend.common.data_providers import DATA_BUCKET_ENV
from backend.common.path_utils import safe_join
from backend.config import config

ALLOWED_SUFFIXES = frozenset({".json", ".jsonl", ".csv", ".txt", ".md"})
MAX_READ_BYTES = 256_000
MAX_LIST_ENTRIES = 500

_F = TypeVar("_F", bound=Callable[..., Any])


def _tool_errors(func: _F) -> _F:
    """Re-raise a bad path or missing file as a ``ToolError`` so its message reaches the client."""

    @functools.wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return func(*args, **kwargs)
        except (OSError, ValueError, RuntimeError) as exc:
            raise ToolError(f"{func.__name__} failed: {exc}") from exc

    return wrapper  # type: ignore[return-value]


def normalise_path(path: str) -> str:
    """Return ``path`` as a relative POSIX path under the data root, or raise ValueError.

    Backslashes are accepted as separators; empty and ``.`` segments are dropped.
    Absolute paths, ``..`` and hidden segments (``.git``, ``.env``) are rejected.
    """

    raw = (path or "").strip().replace("\\", "/")
    if raw.startswith("/") or PureWindowsPath(raw).drive:
        raise ValueError(f"path must be relative to the data root, got: {path!r}")
    parts = [part for part in raw.split("/") if part not in ("", ".")]
    for part in parts:
        if part.startswith("."):
            raise ValueError(f"path may not contain '..' or hidden segments, got: {path!r}")
    return "/".join(parts)


def _check_suffix(rel: str) -> None:
    if PurePosixPath(rel).suffix.lower() not in ALLOWED_SUFFIXES:
        allowed = ", ".join(sorted(ALLOWED_SUFFIXES))
        raise ValueError(f"only {allowed} files can be read, got: {rel!r}")


def _check_size(rel: str, size: int) -> None:
    if size > MAX_READ_BYTES:
        raise ValueError(
            f"{rel} is {size} bytes, over the {MAX_READ_BYTES} byte limit; "
            "use a curated tool such as get_transactions or get_account instead"
        )


def _decode(rel: str, raw: bytes) -> Dict[str, Any]:
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ValueError(f"{rel} is not UTF-8 text") from None
    result: Dict[str, Any] = {"path": rel, "size_bytes": len(raw)}
    if PurePosixPath(rel).suffix.lower() == ".json":
        try:
            return {**result, "format": "json", "content": json.loads(text)}
        except json.JSONDecodeError as exc:
            # Still return the text: a broken file is exactly what someone may be debugging.
            result["json_error"] = str(exc)
    return {**result, "format": "text", "content": text}


def _use_s3() -> bool:
    """True in aws mode. Raises rather than quietly reading local files when the bucket is unset."""
    if config.app_env != "aws":
        return False
    if not os.getenv(DATA_BUCKET_ENV):
        raise RuntimeError(f"{DATA_BUCKET_ENV} is not set, so the data area cannot be read in aws mode")
    return True


def _local_root() -> Path:
    """The configured data root; an error, not a silent fallback, when it is missing.

    Only an unset ``data_root`` falls back to the backend's default accounts root.
    """
    configured = getattr(config, "data_root", None)
    if not configured:
        return resolve_default_accounts_root().parent
    root = Path(configured)
    if not root.is_dir():
        raise FileNotFoundError("the configured data_root (DATA_ROOT) does not exist or is not a directory")
    return root


def _local_list(rel: str) -> Tuple[List[str], List[Dict[str, Any]]]:
    root = _local_root()
    directory = safe_join(root, rel) if rel else root
    if not directory.is_dir():
        raise FileNotFoundError(f"no such directory: {rel or '.'}")
    dirs, files = [], []
    for entry in sorted(directory.iterdir(), key=lambda p: p.name.lower()):
        if entry.name.startswith("."):
            continue
        entry_rel = f"{rel}/{entry.name}" if rel else entry.name
        try:
            safe_join(root, entry_rel)
        except ValueError:
            continue  # a symlink resolving outside the root: don't disclose what it points at
        if entry.is_dir():
            dirs.append(entry_rel)
        elif entry.suffix.lower() in ALLOWED_SUFFIXES:
            files.append({"path": entry_rel, "size_bytes": entry.stat().st_size})
    return dirs, files


def _local_read(rel: str) -> bytes:
    target = safe_join(_local_root(), rel)
    if not target.is_file():
        raise FileNotFoundError(f"no such file: {rel}")
    _check_size(rel, target.stat().st_size)
    return target.read_bytes()


def _s3_client() -> Any:
    try:
        import boto3  # type: ignore
    except ImportError as exc:  # pragma: no cover - environment-specific
        raise RuntimeError("boto3 is not available") from exc
    return boto3.client("s3")


def _s3_list(rel: str) -> Tuple[List[str], List[Dict[str, Any]]]:
    bucket = os.environ[DATA_BUCKET_ENV]
    prefix = f"{rel}/" if rel else ""
    paginator = _s3_client().get_paginator("list_objects_v2")
    dirs, files = [], []
    for page in paginator.paginate(Bucket=bucket, Prefix=prefix, Delimiter="/"):
        for common in page.get("CommonPrefixes", []):
            name = common["Prefix"][len(prefix) :].rstrip("/")
            if name and not name.startswith("."):
                dirs.append(f"{prefix}{name}")
        for item in page.get("Contents", []):
            name = item["Key"][len(prefix) :]
            if name and not name.startswith(".") and PurePosixPath(name).suffix.lower() in ALLOWED_SUFFIXES:
                files.append({"path": item["Key"], "size_bytes": item.get("Size", 0)})
        if len(files) > MAX_LIST_ENTRIES:
            # Over the limit, so truncated is already known to be true: don't
            # request further pages of a huge prefix.
            break
    if rel and not dirs and not files:
        # S3 has no directories: an absent prefix and one holding only hidden or
        # unreadable files look the same.
        raise FileNotFoundError(f"no such directory, or nothing readable in it: {rel}")
    dirs.sort(key=str.lower)
    files.sort(key=lambda f: f["path"].lower())
    return dirs, files


def _s3_read(rel: str) -> bytes:
    bucket = os.environ[DATA_BUCKET_ENV]
    client = _s3_client()
    try:
        obj = client.get_object(Bucket=bucket, Key=rel)
    except client.exceptions.NoSuchKey:
        raise FileNotFoundError(f"no such file: {rel}") from None
    # get_object has only read the headers at this point; the size is checked
    # before the body is streamed, and the body is closed either way so a refused
    # read doesn't hold a pooled connection.
    body = obj["Body"]
    try:
        _check_size(rel, int(obj.get("ContentLength", 0)))
        return body.read()
    finally:
        body.close()


@_tool_errors
def list_data_files(directory: str = "") -> Dict[str, Any]:
    """Browse one directory of the raw data area (not recursive), to find a path for read_data_file.

    Use it only when no typed tool (list_owners, get_portfolio, get_account,
    get_transactions, ...) answers the question, or to see which file is
    behind one. ``directory`` is relative to the data root, e.g. ``accounts``
    or ``accounts/alex`` (default: the top level).

    Returns ``{directory, directories, files, truncated}``. ``files`` are
    ``{path, size_bytes}`` for readable types only (json, jsonl, csv, txt,
    md), at most 500, with ``truncated: true`` when there were more. Hidden
    entries are skipped.
    """

    rel = normalise_path(directory)
    dirs, files = _s3_list(rel) if _use_s3() else _local_list(rel)
    return {
        "directory": rel,
        "directories": dirs,
        "files": files[:MAX_LIST_ENTRIES],
        "truncated": len(files) > MAX_LIST_ENTRIES,
    }


@_tool_errors
def read_data_file(path: str) -> Dict[str, Any]:
    """Read one raw file from the data area; use it only when no typed tool covers the question.

    Prefer get_account, get_transactions, get_portfolio and the other typed
    tools: they normalise and enrich the same data. ``path`` is relative to
    the data root, e.g. ``accounts/alex/ISA_transactions.json``; find paths
    with list_data_files. Only json, jsonl, csv, txt and md files up to
    256,000 bytes; a larger file is refused, not truncated.

    Returns ``{path, size_bytes, format, content}``: ``format`` is ``json``
    with parsed ``content`` for a valid ``.json`` file, otherwise ``text``
    with the raw text (plus ``json_error`` when a ``.json`` file fails to parse).
    """

    rel = normalise_path(path)
    if not rel:
        raise ValueError("path is required")
    _check_suffix(rel)
    raw = _s3_read(rel) if _use_s3() else _local_read(rel)
    return _decode(rel, raw)


def register_data_file_tools(server: Any) -> None:
    """Register ``list_data_files`` and ``read_data_file`` on ``server``."""

    server.tool()(list_data_files)
    server.tool()(read_data_file)
