# NestFeather desktop installer

Wraps the local app (frontend/ + backend/local_api) as a Windows Electron
installer, mirroring the pattern used by sing-attune's `frontend/electron`.

## How it works

- `run_backend.py` (in this folder) is the PyInstaller entry point — it runs
  the same FastAPI app as `backend/local_api/main.py` but with uvicorn's
  reload watcher disabled, since that assumes a normal `python main.py`
  invocation rather than a frozen executable.
- `main.js` spawns the packaged backend exe on `127.0.0.1:8000`, serves the
  built frontend over a small local http server on `127.0.0.1:5174` (not
  `file://`, so requests to the backend carry a real `Origin` header the
  backend's CORS allow-list can validate), waits for `/health`, then opens
  the window.
- The backend's actual portfolio data (accounts/instruments/prices/
  timeseries) is kept **outside** the installed app, in
  `app.getPath('userData')/data` (e.g. `%APPDATA%/NestFeather/data`), via a
  `DATA_ROOT` env var passed to the spawned backend — not inside
  `resourcesPath`, which gets overwritten on every reinstall/update and
  deleted on uninstall. `backend.spec`'s bundled `data/` (see below) is only
  ever used as a first-run seed, copied into that external directory once
  if it doesn't already exist; subsequent runs and app updates never touch
  or overwrite it.

## Updates

At launch the installed app checks this repo's latest GitHub release
(`updater.js`, using `electron-updater`). If it is newer, the app asks before
downloading and again before restarting; a download you postpone is installed
when you close the app.

This repo is private, so the check uses the token from your own GitHub CLI
sign-in (`gh auth login`). No token is built into the installer. Without `gh`,
or offline, the app starts as normal and skips the update.

The first installer with the updater has to be installed by hand. Releases
without installer files attached cannot be installed as updates.

### Publishing an update

Cutting a release (see the root README, "Releasing") builds the installer and
attaches it, its blockmap and `latest.yml` to the release. The workflow is
`.github/workflows/desktop-installer.yml`; it also runs for a release published
from the UI or with `gh`. Until it finishes, installed apps find the new release
without `latest.yml`, and skip the update.

- **Source:** the release tag of this repo, plus `nestfeather` `main`. The run
  summary records the `nestfeather` commit used.
- **Retry:** run **Actions → Desktop installer** with the tag. A failed run can
  leave only some files attached; a retry replaces them. Tags up to `v0.15.0`
  do not contain `electron/publish.mjs`, so the run stops with an error.
- **Cost:** it runs on a GitHub-hosted Windows runner, which is billed on this
  private repo (US$0.010 per minute, rounded up per job, drawn first from the
  plan's included usage).

To publish by hand instead, check out the tag in a clean checkout, build (see
below), then run:

```bash
node electron/publish.mjs
```

Publishing fails if GitHub holds no sha256 digest for an attached asset, because
a stale same-size copy would then pass the check. Pass `--allow-unverified` to
accept a name-and-size check for those assets (a warning names them).

The installer bundles `config.yaml` and `data/` (minus `accounts/` and `queries/`, unless demo is opted in) from the repo root, so build
from a clean checkout.

## Using your own data

By default the app keeps its data in `data/` under its Electron user-data folder
(`%APPDATA%\NestFeather`), seeded on first run with reference data only and an
empty portfolio (no accounts). Existing installs keep their folder untouched.
To build a demo package that also bundles `data/accounts`, set
`NESTFEATHER_BUNDLE_DEMO_DATA=1` before `node electron/build.mjs`. A machine that already ran the app under its old name (nestfeather) keeps using
its existing `%APPDATA%\nestfeather-desktop` (or `%APPDATA%\nestfeather`) folder, so
no data moves; see `user_data.js`. To use another folder, such as an `nestfeather-data` checkout, create
`settings.json` in that user-data folder:

```json
{ "dataRoot": "D:/workspace/GitHub/nestfeather/nestfeather-data" }
```

The app reads and writes that folder. If the file is invalid or the folder is
missing, the app shows an error and does not start.

Whichever data folder is used, the backend keeps its own state in the
user-data folder: bot run history and bot settings in `bots\`, and its log in
`backend\logs\backend.log` (the backend runs with `backend\` as its working
directory). None of it is kept in the install folder, which every update
replaces.

`DATA_ROOT` and `BOTS_STORAGE_URI` are set by the app each time it starts the
backend. They are not user settings: a value of either in `settings.json` is
not read (only `dataRoot` is, and it sets `DATA_ROOT`), and one in your
environment is overridden. To keep bot state elsewhere, use a different
user-data folder.

## Build steps (Windows)

`build.mjs` runs `electron/check_*.py` with `py -3` on Windows and `python3`
elsewhere. Set `PYTHON` to use another interpreter, such as the one that has
`pyinstaller` installed.

Run from the repo root, with a Python environment that has the backend
requirements and PyInstaller, and with `npm install` done in `frontend/` and
`electron/`:

```bash
node electron/build.mjs                  # NSIS installer (default)
node electron/build.mjs --target appx    # MSIX package for the Microsoft Store
node electron/build.mjs --target all     # both
```

`--target appx` first copies the tile images from `branding/icons/` into
`electron/build/appx/` (git-ignored). The `appx:` identity in
`electron-builder.yml` must match Partner Center exactly. The Windows build
needs Windows; the `Desktop build` GitHub workflow does it on a hosted runner.

The finished installer lands in `release/`.

## Known gaps / first-build TODOs

- App icon: `electron/build/icon.ico` (16-256 px) is the installer icon, and
  `icon.png` (512 px) is its source; both are copies of `branding/icons/`.
  Store tile images come from `branding/icons/` too. If the logo changes,
  replace `icon.png`, then from the repo root (needs ImageMagick) run:

  ```bash
  convert electron/build/icon.png -define icon:auto-resize=256,128,64,48,32,24,16 electron/build/icon.ico
  ```

  and commit both files. `tests/test_electron_icon.py` fails if the `.ico` is
  missing, malformed, or lacks the 16/32/48/256 px sizes.
- **Verified end-to-end on 2026-09-07** (PyInstaller build → backend exe →
  frontend build → `npm run package:win` NSIS installer → launching the
  packaged `release/win-unpacked/nestfeather.exe`): the backend exe starts,
  `/health` returns `{"status":"ok",...}`, the Electron window opens, and
  the Dashboard renders real portfolio data (3 portfolios, 5 accounts, 36
  holdings) pulled through the bundled backend's own API calls
  (`/portfolio-group/all`, `/instrument/batch`, `/owners`, etc., all
  200 OK).
  - `backend.spec` bundles `config.yaml` and the `data/` directory
    (including `data/instruments`) from the repo root (historically these lived in a sibling checkout reached
    through junctions; the repo is now a monorepo and `backend.spec` checks
    that they exist in-tree). Without this,
    `backend/config.py`'s `_project_config_path()` and
    `backend/common/instruments.py`'s `_resolve_instruments_dir()` both
    fall back to defaults relative to `_MEIPASS`/the frozen exe, which
    resolve to an empty/nonexistent directory in the frozen build — with
    the bundled `data/` in place, the app instead loads real demo
    portfolios/instruments on a fresh install .
  - `backend.spec` also adds `pathex=[SPECPATH]` (so the top-level
    `backend` and `nestfeather_advanced` packages are visible to PyInstaller's
    analysis).
- `npm run package:win` crashed during the NSIS step with `RangeError:
  Invalid string length` inside `builder-util`'s `Logger.createMessage`.
  The real cause, uncovered by re-running with `DEBUG=electron-builder`:
  botocore's bundled PyInstaller hook ships one `data/` subdirectory per
  AWS service (~280 services, ~1900 files), and some of the deeper
  per-service paths (e.g.
  `botocore/data/license-manager-user-subscriptions/2018-05-10/
  endpoint-rule-set-1.json.gz`) pushed the combined path past Windows'
  legacy 260-char `MAX_PATH` once nested under
  `release/win-unpacked/resources/backend/_internal/...`. `makensis.exe`
  doesn't opt in to Windows' long-path support, so it silently failed to
  copy those specific files with "The system cannot find the path
  specified"; electron-builder's Go-based `app-builder.exe` then tried to
  report every such failure in one padded table, and formatting that huge
  string overflowed V8's max string length — masking the real,
  much-smaller underlying error behind an opaque crash. Fixed in
  `backend.spec` by filtering `app.datas` post-`Analysis()` down to only
  the botocore per-service data `backend/` actually needs — found by
  grepping `backend/` for `boto3.client(...)`/`boto3.resource(...)` call
  sites: `s3`, `ses`, `sns`, `ssm`, `logs`, `dynamodb`,
  `bedrock-runtime`, plus `sts` (implicit credential-resolution
  dependency) — cutting the backend exe's total bundled file count from
  ~4180 to ~2290 and the deepest botocore paths well under `MAX_PATH`.
- `npm run package:win` also failed, on a separate run, after the
  installer artifact was already fully built (exe present, signed-skip,
  blockmap written) with `TypeError: Cannot read properties of null
  (reading 'channel')` in `app-builder-lib`'s
  `updateInfoBuilder.computeChannelNames` — caused by electron-builder
  auto-detecting a GitHub publish/auto-update provider (there's no
  `repository` field in `electron/package.json`) and then crashing when it
  tries to build update-channel info against that undetected provider.
  Fixed by setting `publish: null` in `electron-builder.yml`: this is a
  local-only desktop wrapper with no auto-update channel, so publish/update
  metadata isn't needed. (Since replaced by an explicit GitHub provider; see
  "Updates" above.)
- Also seen (transient, not a real config problem): NSIS's Windows-side
  unpack/rcedit/rename steps intermittently failed with `cannot execute` /
  `Unable to load file` / `The process cannot access the file because it
  is being used by another process` while rebuilding into `../release`.
  Root cause both times traced to a leftover process still holding a
  handle on files under `release/` — either a previous `nestfeather.exe`
  test run that hadn't fully exited, or (less often) Windows Defender's
  real-time scanner racing electron-builder for a lock on newly-written
  files. Killing any stray `nestfeather.exe`/`nestfeather-backend.exe`
  processes (`Get-CimInstance Win32_Process | Where-Object Name -match
  'nestfeather'`), deleting `release/`, and re-running `npm run package:win`
  resolved it every time; no config change was needed.
- **Fixed after the verification above**: the first end-to-end pass left
  `DATA_ROOT` unset, so the spawned backend fell back to its default
  `data_root` (a `data/` folder resolved relative to the frozen exe, i.e.
  `resourcesPath/backend/data` — the bundled seed data from `backend.spec`).
  That directory lives inside the app's own install location, which is
  wrong for real portfolio data: it's overwritten by every app update and
  removed entirely on uninstall. Fixed in `main.js` — `startBackend()` now
  passes `DATA_ROOT=<app.getPath('userData')>/data`, and
  `seedExternalDataIfMissing()` copies the bundled seed data there on first
  run only, never overwriting an existing external data directory.
## Fixes from PR #70's DeepSeek review and issue #71

- **Backend port is no longer hardcoded** (was: bound `127.0.0.1:8000`
  unconditionally, so anything else already listening there blocked the app
  from starting at all — logs showed `[Errno 10048] ... only one usage of
  each socket address ...` and the health check just timed out).
  `electron/run_backend.py` now reads `PORT` from the environment
  (defaulting to `8000` only when unset). `main.js`'s
  `findFreeBackendPort()` tries `8000` first and falls back to a random
  free port otherwise, passing the result via `PORT` when spawning the
  backend. The frontend's `/config.json` (fetched at startup by
  `frontend/src/main.tsx`, which calls `setApiBase(payload.apiBaseUrl)`) is
  now served dynamically by `main.js` with the actual resolved port,
  instead of the static (empty) `frontend/public/config.json`. Verified
  directly: launched the built exe with `PORT=8123` and confirmed
  `/health` responds there (see `electron/smoke_test.mjs`); separately
  confirmed `findFreeBackendPort()` picks a different port when `8000` is
  pre-occupied.
- **Stale backend process from a crashed/force-killed previous run is now
  cleaned up on next launch.** `window-all-closed`/`before-quit` only run
  on a normal quit — if the Electron app itself was force-killed or
  crashed, the spawned backend exe could be left running indefinitely,
  holding its port. `startBackend()` now writes the spawned PID to
  `<userData>/backend.pid`, and `killStaleBackendFromPreviousRun()` checks
  that file on the next launch: if the PID is still alive and its image
  name is still `nestfeather-backend(.exe)` (never touches a PID that's been
  reused by an unrelated program), it's killed before a new backend
  starts. This does **not** prevent orphaning at the moment of a crash —
  nothing app-level runs then — it only self-heals on the next launch.
  Verified by manually starting the exe, writing its PID to a pidfile, and
  confirming the cleanup logic found and killed it via `tasklist`/
  `taskkill`.
- **`backend.spec`'s botocore service allowlist can no longer silently
  drift from `backend/`'s actual usage.** The list (previously inlined in
  `backend.spec` as `_NEEDED_BOTO_SERVICES`) now lives in
  `electron/boto_services.py`, imported by both `backend.spec` and the new
  `electron/check_boto_services.py`, which greps `backend/` for
  `boto3.client(...)`/`boto3.resource(...)` call sites and fails loudly if
  any service isn't in the allowlist. Wired into `build.mjs` right after
  the frontend build, before the multi-minute `pyinstaller`/
  `electron-builder` steps, so a drift is caught in seconds rather than as
  an obscure `UnknownServiceError` in the frozen exe. Verified it currently
  passes against `backend/`'s real call sites (`s3`, `ses`, `sns`, `ssm`,
  `logs`, `dynamodb`, `bedrock-runtime`).
- **Added `electron/smoke_test.mjs`**, wired into `build.mjs` right after
  `pyinstaller backend.spec`: launches the built exe directly (no Electron
  involved, a different port than the app's default so it doesn't collide
  with a running dev instance), polls `/health`, and fails the build if it
  doesn't come up healthy within 30s — instead of only finding out via a
  broken packaged app after the full (much slower) NSIS packaging step.

Still open (tracked, lower priority): code signing, and true
crash-time orphan prevention (a Windows Job Object or equivalent, rather
than the next-launch self-heal above).
