# Contributor Runbook

This is the opinionated setup path for contributors who want to run NestFeather locally with realistic data, switch between local auth-disabled and auth-enabled flows, run the most relevant tests, and understand the deployment-oriented checks that matter before shipping changes.

For the broader product overview, see [docs/README.md](README.md). For repo-wide agent guidance, see [AGENTS.md](../AGENTS.md).

## 0. Automated code reviews

Before pushing, be aware that pull requests trigger automated AI code reviews via Claude and GPT workflows. These reviews are advisory and posted as PR comments. For details on how these workflows operate, failure handling, and debugging tips, see [docs/AI_REVIEW_WORKFLOWS.md](AI_REVIEW_WORKFLOWS.md).

### CI runs only the areas a PR affects

A PR does not run the whole test suite. The shared reusable workflow
`.github/workflows/_classify-change.yml` runs `scripts/classify_change.py`
once and publishes a flag per area; `ci.yml`,
`frontend-tests.yml` and `iac-validation.yml` all gate their jobs on those
same flags, so they cannot disagree about what a PR touched.

| Area | Gated jobs | Triggered by (see `AREA_PATH_RULES`) |
| --- | --- | --- |
| `backend` | `backend-tests` (backend steps only; hygiene steps always run), `python-compatibility`, `validate-backend-deps` | `backend/**`, `tests/**`, `data/**`, `requirements*.txt`, `pyproject.toml`, `pytest.ini`, `mypy.ini`, `config*.yaml`, `scripts/**.py` |
| `frontend` | `frontend-checks`, `frontend-smoke`, `frontend-tests` | `frontend/**`, root `package.json`/`package-lock.json`, `backend/contracts_spa.py` |
| `cdk` | `cdk-tests`, `cdk-validation` | `cdk/**`, `infra/**`, root `package.json`/`package-lock.json` |
| `shell` | `shell-tests` (bats), `lint-shell-scripts` | `**/*.sh`, `scripts/bash/**`, `tests/bash/**`, `Dockerfile*`, `docker/**`, `docker-compose*.yml`, `deploy/**`, `Jenkinsfile*` |

Some checks are deliberately **never** gated, because they are what verifies
the gating: the hygiene steps of `backend-tests` (branch-protection, CSS snapshot, lockfile and diagram validation),
`lint-workflows`, plus `super-linter`, `pr-lint`, `issue-lint` and
`empty-pr-check`.

**The classifier only ever widens.** It is designed so that being wrong costs
wall-clock, never coverage:

- **Doc-only PRs skip every area.** When every changed line is a blank line, a
  full-line comment (`#` in Python; `//`/`/* */` in TS/JS), or content inside a
  `*.md`/`docs/**`/`.github/ISSUE_TEMPLATE/**` file, all area flags are false.
  Any real code line, config file, permission-bit change, or rename touching a
  non-doc path makes the PR non-doc-only.
- **An unrecognised path runs everything.** A file matching no rule in
  `AREA_PATH_RULES` widens to every area, so adding a new top-level directory
  cannot silently skip suites.
- **CI's own machinery runs everything.** Any change under `.github/**`, or to
  `classify_change.py` itself, sets every area — a change to the gating never
  narrows the suite that validates it.
- **Failure runs everything.** A `push` to `main`, a missing base SHA, or a
  classifier crash all classify as "every area affected". Jobs gate on
  `<area> != 'false'` (never `== 'true'`) so empty outputs from a failed
  classifier run the job rather than skipping it.

#### Adding or changing an area

1. Add the path glob to `AREA_PATH_RULES` in `scripts/classify_change.py`.
   Rules are **first-match-wins**, so a narrow rule must precede any broader
   rule it sits inside (`tests/bash/**` before `tests/**`).
2. For a genuinely new area, add it to `AREAS`, declare it as an output in
   `.github/workflows/_classify-change.yml`, and gate the job with
   `if: "!cancelled() && needs.classify-change.outputs.<area> != 'false'"`.
3. If the gated job is a required check, update **both**
   `.github/rulesets/default-branch-protection.json` and
   `EXPECTED_REQUIRED_CHECKS` in
   `scripts/check_branch_protection_required_checks.py` in the same PR. Use the
   job's check-run name (its `name:`, or its job id if it has none) — not the
   `Workflow / Job` label. An admin must then apply the ruleset in the repo's
   GitHub settings (there is no automated drift check any more).
4. `tests/scripts/test_classify_change.py` and
   `tests/scripts/test_ci_area_gating.py` enforce the mapping and the gating
   invariants; extend them alongside the change.

See [issue #5594](https://github.com/leonarduk/NestFeather/issues/5594) for the
original doc-only fast path and
[issue #5722](https://github.com/leonarduk/NestFeather/issues/5722) for the
generalisation to per-area gating.

## 1. Supported run modes at a glance

| Mode | When to use it | Backend entrypoint | Frontend entrypoint | Auth expectation | Data expectation |
| --- | --- | --- | --- | --- | --- |
| Local API + frontend | Daily development against local/demo data | `bash scripts/bash/run-local-api.sh` | `npm --prefix frontend run dev` | Usually disabled via `auth.disable_auth: true` | Local `data/` or configured `DATA_ROOT` |
| Local auth-enabled | Verify Google sign-in and protected routes before deploy | `bash scripts/bash/run-local-api.sh` with auth env/config set | `npm --prefix frontend run dev` | Enabled | Local data plus Google OAuth configuration |
| Test mode | Fast automated validation while editing | `pytest` / frontend Vitest | n/a | Usually mocked or disabled in tests | Fixtures under `tests/` and sample repo data |
| Smoke mode | End-to-end checks against a running stack | Existing backend/frontend deployment or local stack | Existing backend/frontend deployment or local stack | Optional token depending on target | Uses the configured smoke identity only |

There is also a third, additive auth path — a scoped, read-only demo link
(`demo_link_enabled` / `demo_link_owner` / `demo_link_ttl_hours` in
`config.example.yaml`, ships off by default) that is not one of the modes
above and does not change any of them. See [docs/AUTH.md § Demo link (scoped
read-only token)](AUTH.md#demo-link-scoped-read-only-token).

## 2. Install dependencies

From the repository root:

```bash
python -m pip install -r requirements.txt -r requirements-dev.txt
npm install
npm --prefix frontend install
```

Notes:

- **JWT namespace conflict**: the `jwt` package (v1.x, from PyPI) and `PyJWT` (listed in `requirements.txt` as `pyjwt`) both install into the `jwt` module namespace. If the standalone `jwt` package is present in your environment it will shadow `PyJWT`, causing `AttributeError: module 'jwt' has no attribute 'encode'` in tests. Fix by running `pip uninstall jwt` before `pip install -r requirements.txt`.
- Python formatting/lint configuration lives in `backend/pyproject.toml`, while pytest and coverage defaults live in the root `pyproject.toml`.
- Branch protection required-check policy lives in `docs/BRANCH_PROTECTION.md`. It is validated on every PR by `python scripts/check_branch_protection_required_checks.py` (repo files only) and daily against live GitHub settings by `python scripts/check_live_branch_protection.py`. Required contexts are check-run names (`Backend tests and repo hygiene`), **not** the `Workflow / Job` labels the Actions UI shows.
- The frontend already has its own `package.json`; use `npm --prefix frontend ...` from the repo root unless you intentionally `cd frontend`.

## 3. Environment variables you are most likely to need

Copy `.env.example` to `.env` if you want a local file-backed setup, or export the variables directly in your shell.

If you work across the sibling repos in this workspace (`nestfeather`, `nestfeather-advanced`,
`nestfeather-mcp`, ...) and got tired of copying the same `.env` into every repo root or
worktree, `scripts/bash/run-local-api.sh` / `scripts/run-backend.ps1` also fall back to a
single external file when no repo-local `.env` exists: `~/workspace/GitHub/nestfeather/.env.shared`
(one level above every repo — that folder is a plain directory, not a git repo, so this file
is never at risk of being staged or committed). Override the path with the `NESTFEATHER_ENV_FILE`
environment variable if you keep it elsewhere. A repo-local `.env`, when present, still takes
priority — this is additive, not a breaking change.

### Core local/runtime variables

| Variable | Required when | Example | What it controls |
| --- | --- | --- | --- |
| `DATA_ROOT` | Optional for local runs | `DATA_ROOT=./data` | Overrides the configured application data root. |
| `LOCAL_LOGIN_EMAIL` | Optional for auth-disabled local UX | `LOCAL_LOGIN_EMAIL=demo@example.com` | Makes the UI/backend behave like a specific local user while auth stays disabled. |
| `DISABLE_AUTH` | Optional override | `DISABLE_AUTH=true` | Overrides `auth.disable_auth` from `config.yaml`. |
| `APP_ENV` | Optional override | `APP_ENV=local` | Selects `local`, `production`, or `aws` runtime behavior. |
| `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` | Optional | `123456:token` / `123456789` | Enables Telegram alert forwarding. |
| `ALPHA_VANTAGE_KEY` | Optional unless using Alpha Vantage-backed features | your own key (`demo` only serves `IBM`) | Enables Alpha Vantage integrations without storing the secret in git. News skips Alpha Vantage when unset. |
| `HEADLINE_MAX_AGE_HOURS` | Optional | `72` | Sets the maximum age of headlines shown in Market Overview. Read once at startup; a running process must be restarted for a change to take effect. |
| `TIMESERIES_CACHE_BASE` | Optional | `TIMESERIES_CACHE_BASE=./data/timeseries` | Overrides the configured timeseries cache directory. |

### Timeseries cache layout and price basis

Under the timeseries cache base (`<data root>/timeseries` in nestfeather-data):

| Path | Contents |
| --- | --- |
| `meta/<SYMBOL>_<EXCHANGE>.parquet` | Daily `Date, Open, High, Low, Close, Volume, Ticker, Source`. Prices are the **traded price** (#9340): Yahoo is called with `auto_adjust=False`, so `Close` is split-adjusted (history restated in post-split units, matching holdings' unit counts) but **not** dividend-adjusted. |
| `corporate_actions/<SYMBOL>_<EXCHANGE>.parquet` | One row per event: `Date` (ex-date), `Action` (`dividend`, `split`, `capital_gain`), `Value` (cash per share in the price's units, or the split ratio), `Currency`, `Source`. Filled from the same Yahoo call as the prices and merged incrementally; read with `backend.timeseries.corporate_actions.load_dividends`. A successful fetch writes the file even with no events (#9567); its pandas metadata (`DataFrame.attrs["confirmed_from"]`) records the date the events are complete from (the earliest fetch window's start). |

Valuations use `Close` as stored. For total return (price plus reinvested
dividends) use `backend.timeseries.total_return.total_return_index`; never
store a total-return or dividend-adjusted series as `Close`. Performance and
risk consumers (scenario returns, VaR, both sides of alpha and tracking
error, trading-agent volatility; #9370, #9571) go through
`total_return_closes` / `total_return_frame`, which load the stored dividends
and report a `return_basis`: `total`, or `price` when the ticker has no
`corporate_actions` file (dividend history unknown -- never read as "no
dividends paid"), or its file has no dividends but is only confirmed from
after the first close (a rolling fetch that checked just the last few days).
The alpha / tracking-error portfolio side reports
`portfolio_return_basis` `total`, `price` or `mixed` (per holding, cash
excluded) plus `portfolio_price_basis_share`. Price displays and valuations
(`timeseries_for_ticker` and
its 7d/30d changes, `ledger_performance`, `compute_owner_performance`,
`compute_max_drawdown`) stay on the traded price. Stooq
back-adjusts for dividends, so `backend.timeseries.source_basis` only lets
its rows into a cached series when every shared date matches the traded
price. `scripts/repair_dividend_basis_timeseries.py` reports (and with
`--apply` repairs) files stored on the old dividend-adjusted basis.

### Local auth-enabled mode

| Variable | Required when | Example | What it controls |
| --- | --- | --- | --- |
| `GOOGLE_AUTH_ENABLED` | Required to enable Google auth via env | `GOOGLE_AUTH_ENABLED=true` | Enables Google ID-token based authentication. |
| `GOOGLE_CLIENT_ID` | Required when Google auth is enabled | `GOOGLE_CLIENT_ID=...apps.googleusercontent.com` | Google OAuth client used by backend and frontend config. |
| `ALLOWED_EMAILS` | Recommended when auth is enabled | `ALLOWED_EMAILS=user@example.com,admin@example.com` | Restricts login to specific email addresses. |

### Smoke mode variables

| Variable | Required when | Example | What it controls |
| --- | --- | --- | --- |
| `SMOKE_URL` | Recommended for non-default targets | `SMOKE_URL=https://example.com` | Base URL used by backend and frontend smoke suites. |
| `TEST_ID_TOKEN` | Optional, but required for protected targets | `TEST_ID_TOKEN=<jwt-or-id-token>` | Bearer token used by backend smoke requests. |
| `SMOKE_AUTH_TOKEN` | Optional | `SMOKE_AUTH_TOKEN=<access-token>` | Stored in frontend local storage for authenticated smoke checks. |
| `SMOKE_IDENTITY` | Optional | `SMOKE_IDENTITY=demo` | Overrides the configured smoke owner/slug used by backend smoke requests. |

### Frontend-specific variables

| Variable | Required when | Example | What it controls |
| --- | --- | --- | --- |
| `VITE_NESTFEATHER_API_BASE` | Required when the backend is not at `http://localhost:6468` | `VITE_NESTFEATHER_API_BASE=http://localhost:6468` | Base URL for frontend API requests. |
| `VITE_API_URL` | Optional fallback | `VITE_API_URL=https://api.example.com` | Secondary frontend API base fallback. |
| `VITE_APP_BASE_URL` | Optional for build/deploy flows | `VITE_APP_BASE_URL=https://app.example.com` | Used by frontend build/deploy tooling. |
| `VITE_API_TOKEN` | Optional | `VITE_API_TOKEN=<token>` | Build/runtime token consumed by frontend workflows that expect it. |

## 4. Data directory expectations and caveats

NestFeather depends heavily on realistic local/demo data.

- `config.yaml` currently points `paths.data_root` at `../nestfeather-data`, not the repository-local `./data` directory.
- `DATA_ROOT` overrides that config and is the safest way to point the app at a different dataset for local work.
- The backend resolves account data relative to the active data root, typically under `accounts/`.
- Many tests and smoke flows assume that representative data exists under `data/accounts/` or the configured equivalent.
- Local page-cache files are written under `data/cache/` (or the active data root equivalent).
- The local startup script will try to sync data from S3 when `DATA_BUCKET` is set; otherwise it skips the sync.

### Stored market reference data (timeseries cache)

Under the timeseries cache base (`paths.timeseries_cache_base`, normally `{data_root}/timeseries`), alongside the per-instrument `meta/{TICKER}_{EXCHANGE}.parquet` price files:

| Path | Columns | Contents | Written by | Read with (no network) |
| --- | --- | --- | --- | --- |
| `fx/{CCY}.parquet` | `Date`, `Rate` | Daily rate as **GBP per 1 unit of `CCY`** (Yahoo `{CCY}GBP=X` close). The single canonical FX store, from `fx_history_start` (default 2007-01-01). | `refresh_fx_cache` / `refresh_fx_cache_for_tickers` in `backend/timeseries/cache.py` | `backend.timeseries.cache.load_fx_history(curr, start=None, end=None)` |
| `boe/{SERIES}.parquet` | `Date`, `Value`, `Series`, `Units`, `Source` | Bank of England IADB daily series, in percent, from 2007-06-01: `IUDBEDR` Bank Rate, `IUDSNPY` / `IUDMNPY` / `IUDLNPY` 5/10/20-year nominal par gilt yields. One row per BoE publication day. | `refresh_boe_series` in `backend/timeseries/boe_rates.py` | `backend.timeseries.boe_rates.load_boe_series(code, start=None, end=None)` (long) or `load_boe_rates(codes=None, start=None, end=None)` (wide) |

- Both are refreshed by the scheduled price refresh (`refresh_prices` in `backend/common/prices.py`), never on request paths, and skipped in offline mode. Refreshes only append dates after the last stored one; FX also backfills (once per process) when a file starts after `fx_history_start`.
- `fx_reference_currencies` (default `USD, EUR, CAD`) are always refreshed; any other currency an instrument is priced in is added automatically. Both keys are optional `config.yaml` settings.
- The synthetic `{CCY}GBP.FX` instruments (the currency links on the holdings and instrument tables) are served from `fx/{CCY}.parquet`; there are no `meta/{CCY}GBP_FX.parquet` copies.

### Practical guidance

- If you already have the companion data repo or a synced local dataset, set `DATA_ROOT` to that location before starting the backend.
- If you want repo-local demo data for quick experiments, ensure the needed files exist under `./data` and export `DATA_ROOT=./data`.
- `./demo-data` is a separate, repo-local dataset meant for local demo walkthroughs and manual UI exploration (`DATA_ROOT=demo-data`). It's intentionally kept apart from `./data`, which several tests read directly (see `tests/conftest.py`'s default `DATA_ROOT` and `tests/test_main.py::test_get_account_demo_fallback`) — don't treat the two as interchangeable, and don't assume trimming one is safe for the other without running the full test suite against the result. `demo-data` currently has two owners (`demo-owner`, `sarah`) with realistic multi-lot holdings across a variety of instrument types; avoid naming a `demo-data` owner literally `demo` — that slug is reserved by `auth.demo_identity` (see below) and gets special-cased out of normal owner listings.
- Do not casually rename or remove demo owners referenced by `auth.demo_identity`, `auth.smoke_identity`, tests, or smoke scripts.
- When auth is disabled, `auth.demo_identity` and `LOCAL_LOGIN_EMAIL` determine what the app treats as the active user.

## 5. Daily local development workflow

### Recommended local API + frontend flow

1. Install dependencies.
2. Decide which dataset you want to use and export `DATA_ROOT` if needed.
3. Start the backend:

   ```bash
   bash scripts/bash/run-local-api.sh
   ```

4. Start the frontend in a second shell:

   ```bash
   npm --prefix frontend run dev
   ```

5. Open the Vite URL shown in the terminal, usually `http://localhost:2568`.

This path is preferred over outdated docs that still mention `uvicorn app:app`.

On Windows, `.\scripts\run-all.ps1` does all of this in one step: it stops
whatever backend, frontend and MCP server are running on their usual ports, then
starts `run-mcp-server.ps1`, `run-backend.ps1` and `run-frontend.ps1` from that
checkout, each in its own window. If anything else holds one of those ports, it
reports the process and leaves everything as it was.

### Running multiple local instances side by side

`scripts/bash/run-local-api.sh` and `scripts/run-backend.ps1` pick the first
free port starting at `server.uvicorn_port` (default `6468`) instead of
failing if it's already bound, so a second checkout (e.g. a separate
worktree or clone for a different set of changes) can run its own backend at
the same time. The port actually chosen is logged to the terminal and
written to `.local/ports/backend.port` (gitignored, one per checkout).

`vite.config.ts` reads that file automatically when you start the frontend
dev server (`npm --prefix frontend run dev`, or either `run-frontend`
script) and points `VITE_NESTFEATHER_API_BASE` at the matching backend — the
terminal and browser console both log which backend URL was picked. This
only happens for the dev server; explicitly setting `VITE_NESTFEATHER_API_BASE`
(env var or `.env`) always wins, and production builds/AWS deployments are
unaffected since they don't run the dev server or read `.local/ports/`.

The frontend dev server itself still uses Vite's own port-clash handling
(`2568`, incrementing if busy) — nothing extra to configure there.

Both defaults spell the halves of the name on a phone keypad: **ALOT → 2568**
for the frontend and **MINT → 6468** for the backend (#7811). They replace
Vite's `5173` and uvicorn's `8000`, which every other JS/Python project on the
machine also claims.

**Scope**: one backend per checkout at a time. `.local/ports/backend.port`
lives at the repo root, so two backends started from the *same* checkout
still race for the same file (last one to finish starting wins) — run
concurrent instances from separate worktrees/clones instead, each with its
own `.local/`.

To pin the port instead (#11482), either:

- set `UVICORN_PORT=<port>` (bash and PowerShell) or pass `-Port <port>`
  (`run-backend.ps1`): that port is used exactly, ahead of
  `server.uvicorn_port`; or
- set `UVICORN_PORT_FIXED=1` to require the configured `server.uvicorn_port`.

A pinned port that is already in use stops the script with a non-zero exit
and `Port N is already in use ...`, rather than shifting. Without that check
Windows would let a second backend bind the same `0.0.0.0` port silently, and
requests would keep reaching the first one. Precedence is `-Port`, then
`UVICORN_PORT`, then `server.uvicorn_port`.

```bash
UVICORN_PORT=6611 bash scripts/bash/run-local-api.sh   # 6611 or a clear error
```

#### Restarts creeping up a port (stale listeners on Windows)

Symptom: every restart of the backend lands one port higher (6468, 6469, …),
and `netstat -ano` shows the earlier ports still `LISTENING` under PIDs that
no longer exist.

Cause: with `--reload`, uvicorn's reloader binds the port and hands the socket
to a worker it spawns with `multiprocessing`. If the reloader is killed
outright (the desktop app stopping a preview, `taskkill /F`, closing the
window), nothing stopped that worker: it kept the socket and kept serving the
old code. Windows reports the socket under the dead reloader's PID. Those
ports are genuinely in use, so the launchers rightly skip them.

What prevents it now:

- The backend's and the MCP server's workers exit on their own when their
  reloader dies (`backend/local_api/parent_watchdog.py`), however the reloader
  was killed. The launchers serve nestfeather-advanced's MCP app through
  `backend.local_api.mcp_app:app` for this (#11522); an MCP server started by
  hand as `nestfeather_advanced.mcp_server.app:app` has no watchdog.
- `run-local-api.sh` stops the backend and MCP server process trees when it
  exits or gets INT/TERM/HUP (on Windows with `taskkill /T`).
- On Windows, `run-local-api.sh`, `run-backend.ps1` and `run-mcp-server`
  (`.sh` / `.ps1`) clear a worker already orphaned on the MCP port before
  starting the server. By hand:
  `python -m backend.utils.mcp_server_process clear-orphan [--port 8001]`.
  `clear-orphan` does nothing on macOS/Linux.

To clear other orphaned workers (e.g. ones from before these fixes), stop every
`multiprocessing` child whose parent has exited (add `-WhatIf` to
`Stop-Process` to preview):

```powershell
Get-CimInstance Win32_Process -Filter "Name='python.exe'" | Where-Object { $_.CommandLine -match 'spawn_main\(parent_pid=(\d+)' -and -not (Get-Process -Id $Matches[1] -ErrorAction SilentlyContinue) } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
```

`.\scripts\run-all.ps1` already stops such workers on the usual ports before
it starts the stack.

### Minimal local env example

```bash
export DATA_ROOT=./data
export LOCAL_LOGIN_EMAIL=demo@example.com
bash scripts/bash/run-local-api.sh
npm --prefix frontend run dev
```

### Running the chat (MCP) agent locally

The header's chat drawer calls `POST /chat`, which runs a tool-calling loop
over nestfeather-advanced's MCP server. It uses Ollama or DeepSeek and needs no AWS credentials.

`scripts/bash/run-local-api.sh` and `scripts/run-backend.ps1` start the MCP
server for you in the background (on `http://localhost:8001/mcp`, logging to
`logs/mcp-server*.log`) and stop it when the backend exits. They need a sibling
`nestfeather-advanced` checkout, or `NESTFEATHER_ADVANCED_DIR` pointing at one. They skip it
when `START_MCP_SERVER=0`, when `MCP_SERVER_URL` points somewhere other than
localhost, or when the port is already listening (assumed to be a server you
started yourself; an orphaned reload worker is cleared instead). `MCP_SERVER_PORT` changes the port. The MCP server reloads
when a `.py` file under `nestfeather_advanced/` or `backend/` changes (its own cache
writes don't trigger it); set `MCP_SERVER_RELOAD=0` to turn that off. Edits to
nestfeather-data JSON still need a restart (`--restart` / `-Restart`).

The same checkout is also put on the backend's own `PYTHONPATH`, so advanced-only
backend features (the screener, risk, the strategy stress test's long-history
proxies) work locally, and with reload on, edits under `nestfeather_advanced/` restart
the backend too. Set `BACKEND_USE_ADVANCED=0` to run the backend free-only.

```bash
export CHAT_PROVIDER=ollama          # or deepseek / openai / anthropic (need DEEPSEEK_API_KEY / OPENAI_API_KEY / ANTHROPIC_API_KEY); default: ollama
export CHAT_MODEL=qwen3.5:9b         # any tool-calling model; defaults: qwen3.5:9b (ollama), deepseek-chat, gpt-5 (openai), claude-sonnet-5-5 (anthropic)
# export CHAT_BASE_URL=...           # optional; defaults: http://localhost:11434/v1, https://api.deepseek.com/v1, https://api.openai.com/v1, https://api.anthropic.com/v1
bash scripts/bash/run-local-api.sh
```

A chat turn has no time limit locally. Anywhere else (`app_env` not `local`)
it stops after 25s and replies "took too long, try a narrower question". On
AWS, API Gateway's HTTP API cuts the request off at 30s anyway, and the user
would otherwise see a bare 503 (#7945). `CHAT_TURN_TIMEOUT_SECONDS` overrides
the limit; `0` turns it off.

To run the MCP server on its own, in the foreground in a separate terminal,
use its startup script. It loads the same `.env` / `.env.shared` as the
backend scripts and takes an optional port (default `MCP_SERVER_PORT`, else
8001). Start it before the backend, which then finds the port in use and
leaves it alone; otherwise set `MCP_SERVER_URL=http://localhost:<port>/mcp`
for the backend.

```bash
bash scripts/bash/run-mcp-server.sh [port]         # macOS/Linux
.\scripts\run-mcp-server.ps1 [-Port 8001]           # Windows PowerShell
```

Add `--restart` (bash, before the port) or `-Restart` (PowerShell) to stop
the MCP server already on the port first; anything else holding the port is
left alone. To stop it without starting a new one, run
`python -m backend.utils.mcp_server_process stop [--port 8001]` from the repo
root. Restart from a **new** terminal after adding a credential such as
`NESTFEATHER_MCP_BRAVE_API_KEY` as a Windows user variable: a running server,
the backend, and terminals opened earlier keep their old environment, so the
Support page's **Restart** button doesn't pick it up either.

The MCP server imports the backend and nestfeather-advanced once at startup, so
merged changes (new tools, fixes) need a restart. On a local run the Support
page's **MCP server** panel (next to the MCP tools list) shows whether it is
running, its PID and start time, the nestfeather-advanced commit, the tool count, and
whether code changed after it started; **Restart** stops it and starts a fresh
one in the background with the script above, logging to `logs/mcp-server.log`.
See "Restarting the Local MCP Server" in `docs/TECHNICAL_SUPPORT.md`.

On Windows its log may show `ConnectionResetError: [WinError 10054]`
tracebacks after chat turns. They're harmless noise from asyncio's Windows
event loop when the backend closes its per-turn MCP connection; the requests
themselves have already succeeded.

These can also live in `.env.shared`. Pick a model that supports tool
calling; reasoning-only models such as `deepseek-r1` on Ollama don't.

Some MCP tools need their own credential in the **MCP server's** environment.
Both start paths pass the env along: the scripts above export the variables
from `.env` / `.env.shared` (bash `source`, or `Import-NestFeatherEnv` in
`scripts/lib/local-dev.ps1`), and the MCP server process inherits them. Put
these keys in the same env file as the chat settings and restart the backend
script (or `run-mcp-server`) to pick them up:

| Variable | Tool | Without it |
| --- | --- | --- |
| `NESTFEATHER_MCP_BRAVE_API_KEY` | `search_web` ([Brave Search API](https://brave.com/search/api/) subscription token) | Each call reports "Web search is not configured", so the assistant's portfolio review skips its news step (#9198). |
| `NESTFEATHER_MCP_GITHUB_TOKEN` | `create_github_issue` (fine-grained token with Issues write access to the repo set in `mcp_github_repo`) | Each call reports that issue creation is not configured. |

These are secrets: keep them in your gitignored `.env` or in `.env.shared`,
never in `config.yaml`. The admin page's **MCP tools** list (Support →
Configuration) shows "Not configured" with the reason under any tool the MCP
server reports as missing its credential, so you can check without asking
the assistant. This needs an nestfeather-advanced that reports it; older servers
show nothing.

Besides the MCP data tools, the chat can open pages of the app ("go to the
transactions page"). That tool, `navigate_to_page`, is handled by this backend
(`backend/chat/local_tools.py`), not the MCP server. The drawer sends the menu
pages enabled for the user with each turn (`frontend/src/utils/chatPages.ts`),
and the model can only open one of those. Beside it, the read-only `list_pages`
tool returns those pages with the one-line purpose and scope params set on each
entry in `frontend/src/routes/registry.ts` (`chatPurpose`, `chatParams`), so the
model can pick the page that answers a request before opening it.

The chat can also hand over a report as a file ("export that as a spreadsheet").
The `export_file` tool (`backend/chat/export_file_tool.py`) renders a table as
CSV, Excel (`.xlsx`) or Word (`.docx`) in memory; `POST /chat` returns it
base64-encoded in `files`, and the drawer shows a download button under the
reply. Files are not saved with the conversation, and are capped at 5000 rows
and 2 MB per reply. Like every chat tool it can be switched off on the admin
page.

### Regenerating the docs screenshots

`docs/assets/qa-screenshots/*.png` are captured against this repo's own bundled
demo dataset (`DATA_ROOT=data`), never against a contributor's personal data,
so they're safe to commit to a public repo. To refresh them after a UI
change:

```bash
DATA_ROOT=data bash scripts/bash/run-local-api.sh   # backend, :6468
npm --prefix frontend run dev                        # frontend, :2568
node frontend/scripts/capture-qa-screenshots.mjs
```

The script temporarily flips `config.yaml`'s `reports` tab and
`local_login_email` on to reach pages that need them, then restores the
values it found on disk before it ran. Because `PUT /config` rewrites
`config.yaml` without its comments, it also snapshots the file's bytes first
and writes them back at the end, so `git diff config.yaml` stays empty. It
pre-dismisses the first-run help banner, and counts a page stuck on
"Loading... retrying configuration." as skipped rather than saved. It's not
wired into CI — run it manually and review the diff before committing.

If your everyday app (possibly on private data) already holds :2568, run the
demo stack on spare ports and point the script at it with `QA_FRONTEND_URL`.
The backend must allow that origin via `CORS_ORIGINS`, or every page stays on
"Loading... retrying configuration.":

```bash
CORS_ORIGINS=http://localhost:2578 DATA_ROOT=data bash scripts/bash/run-local-api.sh
npm --prefix frontend run dev -- --port 2578
QA_FRONTEND_URL=http://localhost:2578 node frontend/scripts/capture-qa-screenshots.mjs
```

### Capturing the offline demo walkthrough

For the interview/demo flow (Cognito hosted-UI login → portfolio dashboard →
one drill-down) there's a `--demo` mode that writes a short, ordered set of
annotated screenshots plus a self-contained `index.html` into
`docs/assets/qa-screenshots/demo/`. It's the fallback for when the room has
no reliable network/VPN access to click through a live app or localhost —
open `demo/index.html` straight from disk and present with no network.

```bash
DATA_ROOT=data bash scripts/bash/run-local-api.sh   # backend, :6468
npm --prefix frontend run dev                        # frontend, :2568
node frontend/scripts/capture-qa-screenshots.mjs --demo
```

The login step is best-effort: if the Cognito hosted UI isn't reachable (no
network, or auth disabled locally) it is skipped and the walkthrough starts
at the dashboard, and `index.html` says so instead of claiming a login leg.
`01-login.png` is only produced against an auth-enabled stack that redirects to the
hosted UI (see section 6); the documented local commands above run with auth
disabled and will not capture it. Like the main run, it restores `local_login_email` to the
value it found on disk before it ran.

## 6. Local auth-enabled mode

Use this when you need to verify sign-in, protected routes, or production-like auth assumptions.

1. Configure Google auth values:

   ```bash
   export GOOGLE_AUTH_ENABLED=true
   export GOOGLE_CLIENT_ID=your-client-id.apps.googleusercontent.com
   export ALLOWED_EMAILS=you@example.com
   ```

2. Ensure auth is not disabled:

   ```bash
   export DISABLE_AUTH=false
   ```

3. Start the backend and frontend with the same commands as local development.
4. Confirm the frontend points at the correct backend, especially if you are not using the default localhost port:

   ```bash
   export VITE_NESTFEATHER_API_BASE=http://localhost:6468
   npm --prefix frontend run dev
   ```

### Caveats for auth-enabled local mode

- `GOOGLE_CLIENT_ID` is effectively required whenever `GOOGLE_AUTH_ENABLED=true`.
- If `DISABLE_AUTH` remains true, the app will continue to use demo/local identity behavior instead of enforcing auth.
- `ALLOWED_EMAILS` is not strictly mandatory, but without it you may get broader login access than intended.
- Smoke and test flows may still use mock or token-driven auth instead of interactive Google sign-in.

### Debugging auth failures

Auth fails at two boundaries; check them in this order:

1. **Gateway authorizer (deployed AWS only).** A request rejected by the API
   Gateway Cognito JWT authorizer (e.g. a `/owners` 401) never reaches the
   Lambda, so it is invisible in the Lambda logs. Open the
   `BackendApiAccessLogGroup` CloudWatch log group, filter by the failing
   `routeKey`, and read `authorizerError` / `status`.
2. **Backend token handling.** As an admin (an email in `ADMIN_EMAILS`), call
   `GET /whoami` with `Authorization: Bearer <token>`. It returns
   `token_present`, the decoded `claims` (`sub`, `email`, `exp`, `iss`,
   `token_use`, `aud`), and `allowed_email_match`. It is admin-gated and never
   echoes the raw token. Note: `/whoami` cannot see gateway rejections — those
   are step 1.

See `docs/AUTH.md` → "Diagnosing auth failures" for full details.

## 7. Test mode

Use the smallest validation that matches your change.

### Backend-focused

```bash
pytest
```

For a narrower run while iterating:

```bash
pytest tests/<path_to_test>.py
```

### Frontend-focused

```bash
npm --prefix frontend run lint
npm --prefix frontend run test -- --run
```

### Python formatting and lint

```bash
make format
make lint
```

## 8. Smoke mode

Smoke mode assumes there is already a reachable backend and, for combined checks, a reachable frontend.

The backend smoke checks write data, so they only ever act as the smoke identity (`demo`), never as another owner the backend lists. Start the backend on the bundled fixtures (`DATA_ROOT=data`); against a data root without that account the run stops at the preflight check.

### Run backend smoke checks only

```bash
npm run smoke:test
```

### Run backend + frontend smoke orchestration

```bash
npm run smoke:test:all
```

### Run frontend smoke only

```bash
npm --prefix frontend run smoke:frontend
```

### Examples

Against the default local stack:

```bash
npm run smoke:test
npm run smoke:test:all
```

Against a deployed target:

```bash
SMOKE_URL=https://example.com npm run smoke:test:all
SMOKE_URL=https://example.com TEST_ID_TOKEN=token npm run smoke:test
SMOKE_URL=https://example.com npm --prefix frontend run smoke:frontend
```

### Smoke-mode caveats

- Backend smoke checks default to `http://localhost:6468` when `SMOKE_URL` is unset.
- Frontend smoke checks default to `http://localhost:2568` when `SMOKE_URL` is unset.
- Protected environments need `TEST_ID_TOKEN` and sometimes `SMOKE_AUTH_TOKEN`.
- The smoke owner defaults to `auth.smoke_identity` from `config.yaml` unless you export `SMOKE_IDENTITY`.

## 10. Deployment-related checks

Before or alongside deployment work, group checks by task.

### Validate Python/backend changes

```bash
make lint
pytest
```

### Validate frontend changes

```bash
npm --prefix frontend run lint
npm --prefix frontend run test -- --run
npm --prefix frontend run build
```

### Validate smoke coverage expectations

```bash
npm run smoke:test
npm run smoke:test:all
```

## 11. Quick troubleshooting

- **Frontend cannot reach backend**: set `VITE_NESTFEATHER_API_BASE` explicitly and confirm the backend is listening on the configured host/port.
- **Unexpected demo user or owner**: check `LOCAL_LOGIN_EMAIL`, `DISABLE_AUTH`, `auth.demo_identity`, and `auth.smoke_identity`.
- **Missing data or empty portfolio**: confirm the active `DATA_ROOT` and whether your dataset includes the expected owner under `accounts/`.
- **Unexpected portfolio scope**: the merged portfolio lives at `/`; inspect the
  `owner` and `account` query parameters rather than treating
  `/portfolio/:owner` as a separate page. Legacy owner URLs redirect to the
  equivalent `/?owner=...` scope.
- **Smoke preflight fails**: start the local backend/frontend or set `SMOKE_URL` to a reachable deployment.
- **Google auth errors locally**: verify `GOOGLE_AUTH_ENABLED=true`, `DISABLE_AUTH=false`, and a non-empty `GOOGLE_CLIENT_ID`.

## 12. Canonical command index by task

### Install

```bash
python -m pip install -r requirements.txt -r requirements-dev.txt
npm install
npm --prefix frontend install
```

### Run locally

```bash
bash scripts/bash/run-local-api.sh
npm --prefix frontend run dev
```

### Format and lint

```bash
make format
make lint
npm --prefix frontend run lint
```

### Tests

```bash
pytest
npm --prefix frontend run test -- --run
npm --prefix frontend run coverage
```

### Smoke

```bash
npm run smoke:test
npm run smoke:test:all
npm --prefix frontend run smoke:frontend
```

### Codex browser-testing proof of concept

```bash
npm run smoke:test:codex:poc
```

For setup and exploratory Codex+MCP usage, see [docs/CODEX_PLAYWRIGHT_MCP.md](CODEX_PLAYWRIGHT_MCP.md).

## 13. Jenkins mirror of GitHub Actions

The root [`Jenkinsfile`](../Jenkinsfile) mirrors the core GitHub Actions
workflows so the same checks can run on a Jenkins server when GitHub Actions
is unavailable (e.g. quota exhaustion, disabled Actions, or a local CI
requirement). The GitHub workflows remain the source of truth and are not
modified.

### Workflow → Jenkins stage mapping

| GitHub Actions workflow / job | Jenkins stage | Notes |
| --- | --- | --- |
| `ci.yml` `backend-tests` (hygiene steps) | `Repo Hygiene` | Branch-protection, lockfile platform coverage, architecture-diagram checks |
| `ci.yml` `backend-lint` | `Backend Lint` | ruff + black over `backend/` and `tests/`; Jenkins lints the whole tree (non-PR path) |
| `ci.yml` `backend-tests` (backend steps) | `Backend Integration Tests` | Contract sync, mypy, provider parity, full pytest suite with coverage |
| `ci.yml` `validate-backend-deps` | `Validate Backend Deps` | Duplicate-name check, dry-run resolution, root-venv startup import |
| `ci.yml` `python-compatibility` | `Python 3.11 Compat` | Lightweight 3.11 health + parity smoke |
| `ci.yml` `frontend-checks` | `Frontend Checks` | npm lint, `tsc -b` type-check, Vitest run + coverage, npm audit |
| `frontend-tests.yml` `frontend-tests` | `Frontend Checks` | Also runs SPA contract sync and sitemap health check (Python steps) |
| `ci.yml` `frontend-smoke` | `Frontend Smoke` | Optional; enable with `RUN_FRONTEND_SMOKE=true` (downloads Playwright browsers) |
| `ci.yml` `cdk-tests` | `CDK Tests` | `pytest cdk/tests/` against root requirements |
| `iac-validation.yml` `cdk-validation` | `CDK Validation & Dry-Run` | cdk/tests against `cdk/requirements.txt` venv, then `cdk synth` |
| `cdk-dry-run.yml` `cdk-synth` | `CDK Validation & Dry-Run` | prod dry-run synth + `--method=template` guard grep |
| `ci.yml` `shell-tests` | `Shell Tests` | bats tests for deploy shell scripts (AWS CLI calls are mocked) |

### Intentionally not mirrored

These GitHub-only jobs are not mirrored: AI PR-review bots
(`claude-pr-review.yml`, `gpt-pr-review.yml`, `deepseek-pr-review.yml`,
`_ai-pr-review.yml`), `deploy-lambda.yml`, GitHub housekeeping
(`stale.yml`, `label-ai-issues.yml`, `sync-changes-requested-label.yml`,
`dependabot-auto-merge.yml`, `empty-pr-check.yml`,
`pr-lint.yml`, `issue-lint.yml`, `conflict-check.yml`, `project-status-in-review.yml`),
`lint-workflows` (actionlint — GitHub workflow YAML linter),
`lint-shell-scripts` (shellcheck — already `continue-on-error` in ci.yml),
Codecov uploads, the private `cicaid` automation tests (token-gated in ci.yml's
`backend-tests` job via `CICAID_PRO_TOKEN`; skipped when the secret is absent), and the
optional AWS/S3 data sync (already optional in the workflows; the pytest suite
stubs all AWS interactions).

### Running the pipeline

1. Create a Jenkins pipeline job pointing at this repository with the script
   path `Jenkinsfile`.
2. Install the required Jenkins plugins (Manage Jenkins → Plugins):
   - **Docker Pipeline** (provides `docker.image(...).inside`; the pipeline
     fails at the first stage with `No such property: docker` without it)
   - **HTML Publisher** (publishes the backend coverage report)
   - **JUnit** (publishes pytest results)
3. Add a **`GITHUB_TOKEN` credential** (GitHub credentials for checkout; the
   repo is public so checkout works without it, but the pipeline references
   it via `credentialsId` and logs a warning when missing).
4. Ensure the Jenkins agent has **Docker** available (the pipeline runs every
   stage inside containers via `docker.image(...).inside`) and network access
   to npm/pip registries.
5. Set the `BRANCH` parameter (default `*/main`) to the ref you want to build.
6. Optionally enable `RUN_FRONTEND_SMOKE` for the Playwright smoke stage.

Expected run time is long (full backend pytest suite runs in both
`Backend Integration Tests` and `Lambda Compat`, mirroring CI), so set an
adequate job timeout; the pipeline itself allows 180 minutes.

### One job per check (STAGE parameter)

The Jenkinsfile has a `STAGE` parameter so you can either run the full
pipeline (`STAGE=all`, the default) or create **separate jobs, one per check**
(like GitHub Actions' separate jobs — each with its own build history and
dashboard entry). Valid values: `repo-hygiene`, `backend-lint`,
`backend-integration`, `validate-deps`, `py311-compat`,
`frontend-checks`, `cdk-tests`, `cdk-validation`, `shell-tests`,
`frontend-smoke`.

To create a per-check job:

1. New Item → **Pipeline**, e.g. `nestfeather-backend-lint`.
2. **Pipeline → Definition: Pipeline script from SCM** → Git →
   `https://github.com/leonarduk/NestFeather.git`, credentials `GITHUB_TOKEN`,
   branch `*/main` (or the branch you want), Script Path `Jenkinsfile`.
3. Tick **This project is parameterized** and add a **Choice Parameter**
   `STAGE` with the single value for that job (e.g. `backend-lint`). Only the
   matching stage runs; all other stages are skipped.
4. Save and build. Repeat for each check you want as its own job.

The full-pipeline job (`STAGE=all` or the default) still works unchanged;
PR builds in a Multibranch Pipeline use whatever `STAGE` you set there.

### Pull-request builds (Multibranch Pipeline)

To build pull requests and post results back on the PR, create a **Multibranch
Pipeline** job (New Item → Multibranch Pipeline) instead of a plain pipeline
job. The same `Jenkinsfile` handles both modes:

- In a multibranch job, the GitHub branch source checks out the PR revision
  before the pipeline runs. The `Checkout` stage detects this via
  `env.CHANGE_ID` and skips its own checkout (so it builds the PR's code, not
  `*/main`).
- The job discovers new PRs and re-runs on updates automatically (see scan
  triggers below).
- The GitHub Branch Source plugin publishes the build result as a commit
  status (the green/red check on the PR).
- On success/failure the pipeline also posts a comment to the PR via
  `notifyPullRequest()`, using the `GITHUB_TOKEN` credential. The comment is
  best-effort: a missing credential logs a warning and never fails the build.

Multibranch job configuration:

1. **Branch Sources → GitHub** — API endpoint `https://api.github.com`,
   credentials: a GitHub token with `repo` scope (reuse the `GITHUB_TOKEN`
   credential), owner `leonarduk`, repository `nestfeather`.
2. **Discover pull requests from origin** — recommended strategy: "Merging the
   pull request with the current target branch revision" (builds the merge
   result, closest to GitHub Actions) or "The current pull request revision"
   (builds the head).
3. **Build Configuration** — Script Path: `Jenkinsfile`.
4. **Scan Repository Triggers** — "Periodically if not otherwise run" (e.g.
   every 5 minutes) and/or a GitHub webhook to your Jenkins URL. The periodic
   scan is what re-runs builds when a PR is updated if no webhook is
   configured.
