"""Verify boto_services.py's NEEDED_BOTO_SERVICES hasn't drifted from
backend/'s actual boto3.client(...)/boto3.resource(...) call sites.

backend.spec strips botocore's bundled per-service data down to just this
allowlist (see its own comment for why -- unfiltered, some deeply-nested
per-service paths blow past Windows' MAX_PATH and crash NSIS). If someone
adds a new boto3.client("some-new-service") call to backend/ without
updating the allowlist, the frozen exe fails at runtime with an obscure
UnknownServiceError instead of failing here, at build time, with a clear
message (nestfeather-advanced#71).

Run from nestfeather-advanced/ (wired into electron/build.mjs, right after the
frontend build and before pyinstaller):

    python electron/check_boto_services.py
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

from boto_services import NEEDED_BOTO_SERVICES

# backend/ here is a Windows junction into the sibling nestfeather repo (see
# backend.spec's _SIBLING_NESTFEATHER_ROOT comment) -- scan the real files
# through it rather than assuming a copy exists in this repo.
_BACKEND_DIR = Path(__file__).resolve().parent.parent / "backend"

_CALL_RE = re.compile(r'boto3\.(?:client|resource)\(\s*["\']([\w-]+)["\']')


def _find_actual_services() -> set[str]:
    used: set[str] = set()
    for py_file in _BACKEND_DIR.rglob("*.py"):
        if "__pycache__" in py_file.parts:
            continue
        text = py_file.read_text(encoding="utf-8", errors="ignore")
        for match in _CALL_RE.finditer(text):
            used.add(match.group(1))
    return used


def main() -> int:
    if not _BACKEND_DIR.is_dir():
        print(f"check_boto_services: {_BACKEND_DIR} not found, skipping.", file=sys.stderr)
        return 0

    actual = _find_actual_services()
    # "sts" is allowlisted for implicit credential resolution, not a direct
    # call site -- see boto_services.py's comment -- so it's expected to
    # never appear in `actual` and must not be flagged as unused.
    missing = actual - NEEDED_BOTO_SERVICES
    if missing:
        print(
            "check_boto_services: backend/ calls boto3 for service(s) "
            f"{sorted(missing)} that are NOT in NEEDED_BOTO_SERVICES "
            "(electron/boto_services.py). Add them there, or the frozen "
            "exe will fail at runtime with an UnknownServiceError.",
            file=sys.stderr,
        )
        return 1

    print(f"check_boto_services: OK ({sorted(actual)} all covered by NEEDED_BOTO_SERVICES).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
