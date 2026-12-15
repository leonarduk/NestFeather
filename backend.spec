# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for the NestFeather local backend (desktop packaging).

Bundles backend/local_api/main.py into a standalone executable so the
Electron installer (see electron/) can spawn it as a subprocess instead of
requiring a separately-installed Python environment. Run from the
repo root:

    pyinstaller backend.spec

Producing nestfeather-backend.exe under dist/nestfeather-backend/, which
electron/electron-builder.yml then copies into the installer's resources.
"""

from __future__ import annotations

import os
import sys

from PyInstaller.utils.hooks import collect_data_files, collect_submodules

# electron/boto_services.py is the single source of truth for
# NEEDED_BOTO_SERVICES below, shared with electron/check_boto_services.py so
# the two can't silently drift apart (nestfeather-advanced#71).
sys.path.insert(0, os.path.join(SPECPATH, "electron"))
from boto_services import NEEDED_BOTO_SERVICES  # noqa: E402
from seed_data import DEMO_ENV_VAR, demo_data_requested, seed_data_files  # noqa: E402

BLOCK_CIPHER = None

# config.yaml and data/ live at the repo root, next to backend/ and
# nestfeather_advanced/ (one repo since #12273; they used to sit in a sibling
# checkout). Check here rather than let the bundling below produce a frozen
# exe with no real configuration or demo data instead of a build-time error.
_REPO_ROOT = SPECPATH
for _required in ("config.yaml", "data"):
    if not os.path.exists(os.path.join(_REPO_ROOT, _required)):
        raise FileNotFoundError(
            f"Expected {_required!r} under the repo root {_REPO_ROOT!r}; "
            "bundling it would otherwise be skipped silently, producing an exe "
            "with no real configuration or demo data."
        )

datas = [
    ("backend/logging.ini", "backend"),
    # backend/config.py's _project_config_path() resolves to
    # Path(__file__).resolve().parents[1] / "config.yaml", the repo root in a
    # checkout. In the frozen exe backend/ is bundled as real files under
    # _MEIPASS, so parents[1] is _MEIPASS itself: without shipping
    # config.yaml at the bundle root, get_config() falls through to
    # all-defaults (data_root becomes "<bundle>/data", no accounts_root
    # override, etc.) instead of the app's real configuration.
    (os.path.join(_REPO_ROOT, "config.yaml"), "."),
    # backend/common/instruments.py's _resolve_instruments_dir() falls
    # back to Path(__file__).resolve().parents[2] / "data" / "instruments"
    # when config.data_root/instruments is absent. Ship the reference data
    # (instruments, prices, reference rates, ...) at the equivalent
    # bundle-relative location. electron/main.js copies this folder into a
    # fresh install's user data, so it must NOT hold accounts or demo
    # owners: a release starts with an empty portfolio. Set
    # NESTFEATHER_BUNDLE_DEMO_DATA=1 to bundle the demo accounts too.
    *seed_data_files(os.path.join(_REPO_ROOT, "data"), include_demo=demo_data_requested()),
]
datas += collect_data_files("nestfeather_advanced")

# collect_submodules() runs here, while the spec executes -- before
# Analysis(pathex=[SPECPATH]) below puts the repo root on sys.path. Without
# this insert it cannot find the top-level "backend" package and silently
# returns an empty list, so modules imported only by name (e.g. the
# backend.bots.jobs.* jobs the scheduler loads with importlib) were left out
# of the exe (nestfeather-advanced#878).
if SPECPATH not in sys.path:
    sys.path.insert(0, SPECPATH)
hiddenimports = collect_submodules("backend")
# nestfeather_advanced is imported directly by backend/ now, but its MCP tools and
# screeners are also loaded by name, which static analysis cannot see.
hiddenimports += collect_submodules("nestfeather_advanced")
# Fail here rather than ship an exe without the scheduled jobs:
# electron/check_bundle.py checks the built exe against the whole package.
if "backend.bots.jobs.price_refresh" not in hiddenimports:
    raise SystemExit(
        f"collect_submodules('backend') found {len(hiddenimports)} modules and "
        "not backend.bots.jobs.price_refresh; is backend/ linked under "
        f"{SPECPATH!r} and are its dependencies installed?"
    )
hiddenimports += collect_submodules("uvicorn")

app = Analysis(
    ["electron/run_backend.py"],
    # SPECPATH (this file's directory, i.e. the repo root) must be on the
    # analysis path explicitly: PyInstaller only auto-adds the entry
    # script's own directory (electron/) to sys.path, so without this the
    # top-level "backend" package is invisible to the
    # `from backend.local_api.main import app` import in run_backend.py,
    # producing a ModuleNotFoundError
    # at runtime. (collect_submodules("backend") above runs before this
    # applies, hence its own sys.path insert.)
    pathex=[SPECPATH],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=BLOCK_CIPHER,
    noarchive=False,
)
# botocore ships one data/ subdirectory per AWS service (~280 services,
# ~1900 files at time of writing) via its bundled PyInstaller hook, and the
# unfiltered set pushes deeply-nested paths like
# botocore/data/<service>/<version>/endpoint-rule-set-1.json.gz past
# Windows' legacy 260-char MAX_PATH once combined with the electron-builder
# output tree (release/win-unpacked/resources/backend/_internal/...).
# NSIS's makensis.exe does not opt in to Windows' long-path support, so it
# silently fails those files with "The system cannot find the path
# specified" -- app-builder's Go logger then tries to report every such
# failure in one padded table and overflows V8's max string length,
# crashing with an opaque "RangeError: Invalid string length" instead of
# the real error. Ship only the services backend/ actually calls via
# boto3.client(...)/boto3.resource(...) (see grep across backend/ for
# those call sites) plus the top-level files botocore needs for every
# service (endpoints.json, partitions data, etc.), rather than all of them.
def _keep_datum(entry):
    # A TOC entry is (dest, source, typecode); collect_data_files() sets
    # dest to the *directory* the file lands in (no filename), e.g.
    # "botocore\\data\\efs\\2015-02-01" -- not entry[0]'s source path.
    dest_dir = entry[0].replace("\\", "/")
    # backend.bots.store keeps bot runs and settings under <bundle>/data/bots
    # by default, so a dev checkout's nestfeather/data/bots holds that
    # machine's own bot history. It is not seed data: never ship it
    # (nestfeather-advanced#878).
    if dest_dir == "data/bots" or dest_dir.startswith("data/bots/"):
        return False
    if "botocore/data/" not in dest_dir:
        return True
    # dest_dir looks like "botocore/data/<service>/<version>" for a
    # per-service file, or "botocore/data" for a shared top-level one.
    after = dest_dir.split("botocore/data/", 1)[1] if "botocore/data/" in dest_dir else ""
    if "/" not in after:
        return True  # shared top-level file (endpoints.json, etc.)
    service = after.split("/", 1)[0]
    return service in NEEDED_BOTO_SERVICES


app.datas = [d for d in app.datas if _keep_datum(d)]

pyz = PYZ(app.pure, app.zipped_data, cipher=BLOCK_CIPHER)

exe = EXE(
    pyz,
    app.scripts,
    [],
    exclude_binaries=True,
    name="nestfeather-backend",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=True,
)

coll = COLLECT(
    exe,
    app.binaries,
    app.zipfiles,
    app.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name="nestfeather-backend",
)
