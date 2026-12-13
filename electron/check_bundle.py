#!/usr/bin/env python
"""Checks the PyInstaller output before electron-builder packages it.

Run from nestfeather-advanced/ after `pyinstaller backend.spec` and
electron/smoke_test.mjs (wired into build.mjs):

    python electron/check_bundle.py

Fails (exit 1) when either fault from nestfeather-advanced#878 is present:

1. A module of the backend package is missing from the exe. Every module
   found by walking backend/ (a junction into the sibling nestfeather repo)
   must be in the exe's PYZ archive, so a module imported only by name
   (e.g. backend.bots.jobs.price_refresh, loaded by the scheduler with
   importlib) cannot be silently left out again.
2. dist/nestfeather-backend holds files a running backend writes (bot runs,
   logs, caches). electron-builder.yml copies that directory into the
   installer as-is, so anything there ships to every user.
"""

from __future__ import annotations

import os
import sys
from importlib import metadata
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
DIST_DIR = REPO_ROOT / "dist" / "nestfeather-backend"
EXE_NAME = "nestfeather-backend.exe" if sys.platform == "win32" else "nestfeather-backend"

# Paths, relative to DIST_DIR, that only appear once the backend has run:
# run_backend.py's logs/ (relative to cwd), config.yaml's data_root
# (../nestfeather-data from the bundle root) and backend.bots.store's default
# bots store (<bundle root>/data/bots). The bundled seed data under
# _internal/data has no bots/ folder of its own.
FORBIDDEN = ("logs", "nestfeather-data", "_internal/logs", "_internal/data/bots")


def source_modules(package_dir: Path) -> set[str]:
    """Dotted names of every module in the package rooted at package_dir."""

    base = package_dir.parent
    modules: set[str] = set()
    for root, dirs, files in os.walk(package_dir, followlinks=True):
        if "__init__.py" not in files:
            dirs[:] = []  # not a package, so nothing below is importable
            continue
        dirs[:] = [d for d in dirs if d != "__pycache__"]
        rel = Path(root).relative_to(base)
        package = ".".join(rel.parts)
        modules.add(package)
        modules.update(f"{package}.{f[:-3]}" for f in files if f.endswith(".py") and f != "__init__.py")
    return modules


def _carchive_reader():
    """PyInstaller's CArchiveReader, a private API that has moved between releases.

    Imported here, not at module level, so the rest of this file stays
    importable (and testable) without PyInstaller.
    """

    try:
        from PyInstaller.archive.readers import CArchiveReader
    except (ImportError, AttributeError) as exc:
        try:
            version = metadata.version("pyinstaller")
        except metadata.PackageNotFoundError:
            version = "not installed"
        raise SystemExit(
            "[check-bundle] check_bundle.py depends on PyInstaller's private "
            "`PyInstaller.archive.readers.CArchiveReader` API, which is not "
            f"available in the installed PyInstaller ({version}). Pin PyInstaller "
            "to a compatible version or update check_bundle.py to its new "
            f"archive-reader API. Original error: {exc}"
        ) from exc
    return CArchiveReader


def bundled_modules(exe: Path) -> set[str]:
    """Module names in the PYZ archive embedded in the exe."""

    archive = _carchive_reader()(str(exe))
    pyz_names = [name for name in archive.toc if name.endswith(".pyz")]
    if not pyz_names:
        raise SystemExit(f"[check-bundle] No PYZ archive found in {exe}.")
    modules: set[str] = set()
    for name in pyz_names:
        modules.update(archive.open_embedded_archive(name).toc)
    return modules


def main() -> int:
    exe = DIST_DIR / EXE_NAME
    if not exe.is_file():
        print(f"[check-bundle] Backend exe not found at {exe}. Run `pyinstaller backend.spec` first.")
        return 1

    failed = False

    expected = source_modules(REPO_ROOT / "backend")
    missing = sorted(expected - bundled_modules(exe))
    if missing:
        failed = True
        print(f"[check-bundle] FAIL: {len(missing)} of {len(expected)} backend modules are missing from the exe:")
        for name in missing:
            print(f"  {name}")
    else:
        print(f"[check-bundle] All {len(expected)} backend modules are in the exe.")

    present = [rel for rel in FORBIDDEN if (DIST_DIR / rel).exists()]
    if present:
        failed = True
        print(f"[check-bundle] FAIL: {DIST_DIR} holds files written by a running backend:")
        for rel in present:
            print(f"  {rel}")
    else:
        print("[check-bundle] No runtime output in the build directory.")

    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
