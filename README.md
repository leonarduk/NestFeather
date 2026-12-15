<img src="branding/icons/icon-512.png" alt="NestFeather icon" width="96" align="right">

# NestFeather

<p align="center">
  <a href="https://github.com/leonarduk/NestFeather/releases/latest"><img src="https://img.shields.io/github/v/release/leonarduk/NestFeather?label=Download%20for%20Windows&style=for-the-badge" alt="Download NestFeather for Windows, latest release"></a>
</p>

<p align="center">
  <a href="https://github.com/leonarduk/NestFeather/releases/latest"><b>Download the latest Windows installer</b></a><br>
  On the release page, pick the installer named <code>NestFeather-&lt;version&gt;-x64.exe</code>.
</p>

A personal, local-first investment tracker for UK households: ISAs, SIPPs and general accounts, pensions, cash, tax allowances and retirement planning, in one place. It runs on your own machine against your own data. It is a portfolio project, not a product or a service.

[![CI](https://github.com/leonarduk/NestFeather/actions/workflows/ci.yml/badge.svg)](https://github.com/leonarduk/NestFeather/actions/workflows/ci.yml)
[![License: PolyForm Noncommercial 1.0.0](https://img.shields.io/badge/license-PolyForm%20Noncommercial%201.0.0-blue.svg)](LICENSE)

![Dashboard with demo data](docs/assets/qa-screenshots/dashboard.png)

All screenshots and sample data here are made up. No real accounts are included.

| Portfolio view | Scenario stress test | Pension forecast |
| --- | --- | --- |
| ![Portfolio](docs/assets/qa-screenshots/portfolio-view.png) | ![Scenario](docs/assets/qa-screenshots/scenario.png) | ![Pension](docs/assets/qa-screenshots/pension.png) |

More pages are in [`docs/assets/qa-screenshots/`](docs/assets/qa-screenshots/).

## What it does

- **Portfolio and accounts:** holdings per owner and wrapper (ISA, SIPP, brokerage, savings), cost basis and gain/loss, allocation, performance over time, transactions, reports.
- **Planning:** pension forecast and drawdown strategy, retirement readiness, tax allowances and cash-drag views, trading-cost analysis.
- **Research and risk:** instrument pages and screener, scenario and historical stress tests, value-at-risk and Sharpe, data-quality checks on price history.
- **Assistant (optional):** a chat panel and several AI-assisted jobs (statement reconciliation, plan brief, data steward and others) that use tools exposed by an MCP server in this repo.
- **Desktop packaging:** an Electron wrapper that bundles the backend with PyInstaller for Windows (`electron/`).

## Architecture

```mermaid
flowchart LR
    UI["React + TypeScript SPA<br/>frontend/ (Vite)"] -->|REST| API["FastAPI backend<br/>backend/"]
    API --> Data[("Data root<br/>JSON accounts, instruments,<br/>parquet price history")]
    API --> Feeds["Price and news feeds<br/>Yahoo, Stooq, Alpha Vantage"]
    API --> Chat["Assistant<br/>backend/chat/"]
    Chat -->|BYOK| LLM["Ollama, DeepSeek,<br/>OpenAI, Claude"]
    Chat -->|MCP, HTTP| MCP["MCP server<br/>nestfeather_advanced/mcp_server/"]
    MCP --> Engines["Advanced features module<br/>risk, compliance, allowances,<br/>screener, stress tests<br/>nestfeather_advanced/"]
    Desktop["Electron shell<br/>electron/"] --> UI
    Desktop --> API
```

- **Backend** (`backend/`): FastAPI app factory `backend.app:create_app`, local entry point `backend.local_api.main:app`. Domain logic is kept out of routes; background jobs ("bots") handle refreshes and digests.
- **Advanced features** (`nestfeather_advanced/`): a separate Python package for the heavier calculation engines (risk, compliance rules, tax allowances, screener, stress tests) and the MCP server. The backend imports it when present, and the MCP server can run as its own process.
- **Frontend** (`frontend/`): React, TypeScript, Vitest tests, en-GB formats only.
- **Data:** plain files under a configurable data root. `data/` and `demo-data/` hold small synthetic samples; your own data lives elsewhere (set `data_root` in `config.yaml` or the `DATA_ROOT` environment variable).
- **Tests:** about 700 pytest modules under `tests/`, Vitest in `frontend/tests/`, Electron tests in `electron/`.
- **CI:** [`.github/workflows/ci.yml`](.github/workflows/ci.yml) runs ruff, black, pytest, eslint, `tsc`, Vitest and a Vite build on GitHub-hosted runners with a read-only token and no secrets.

## Run it locally

Needs Python 3.11 (see `.python-version`) and Node 24 (what the CI uses).

```bash
python -m pip install -r requirements.txt
npm --prefix frontend install

bash scripts/bash/run-local-api.sh      # backend (see config.yaml for the port)
npm --prefix frontend run dev           # frontend dev server
```

PowerShell equivalents are in `scripts/*.ps1`. Run the tests with `python -m pytest` and `npm --prefix frontend run test -- --run`. See [`docs/CONTRIBUTOR_RUNBOOK.md`](docs/CONTRIBUTOR_RUNBOOK.md) for more detail. Price-history fixtures under `tests/data/` are synthetic.

## Build the desktop app

The Windows installer is built from `electron/` with PyInstaller and electron-builder. It is not code-signed, so Windows SmartScreen will warn when you run it.

**One click, on GitHub:** open **Actions → Desktop build → Run workflow**. When it finishes, download `nestfeather-windows-installer` from the run page. Pushing a tag such as `v0.1.0` also attaches the installer to a GitHub Release:

```bash
git tag v0.1.0 && git push origin v0.1.0
```

**Locally, on Windows** (Python 3.12, Node 24, and Git on the path):

```powershell
python -m pip install -r requirements.txt pyinstaller
npm --prefix frontend ci
npm --prefix electron ci
git tag v0.0.0        # only if the repo has no vX.Y.Z tag yet; the installer takes its version from the nearest tag
node electron/build.mjs --target nsis
```

The installer lands in `release/`. More detail is in [`electron/README.md`](electron/README.md).

## Offline, keys and data sources

- **Default is offline.** `config.yaml` ships with `market_data.offline_mode: true`, so the app makes no price-feed calls until you set it to `false`. Demo data works offline.
- **Price and news sources** are Yahoo Finance (through `yfinance`), Stooq and, if you add a key, Alpha Vantage (off unless `alpha_vantage_enabled` is set). These providers' terms generally allow personal use only. If you turn feeds on, you are responsible for complying with their terms. Nothing here redistributes market data.
- **No AI key needed.** Without a key or a running Ollama, the assistant and AI-assisted jobs report that no model is available, and every non-AI page works as normal.
- **Bring your own key (BYOK).** Set `DEEPSEEK_API_KEY`, `OPENAI_API_KEY` or `ANTHROPIC_API_KEY` in the environment, or point to a local Ollama. Keys are read from the environment and never need to be in a tracked file. Nothing is sent anywhere until you pick a provider.
- **Alpha Vantage:** `ALPHA_VANTAGE_KEY` in the environment.

## Not financial advice

NestFeather gives information and modelled illustrations based on your own assumptions. It is not financial, tax or investment advice, and I am not authorised by the FCA. Figures can be wrong. Check anything that matters with a regulated adviser or official guidance (HMRC, Pension Wise, MoneyHelper).

## How it was built: AI-assisted development

This is a solo project built with heavy use of AI coding agents (Claude, plus automated review and QA passes), and I want to be plain about that. In practice:

- I set direction, wrote the requirements and issues, made the design and scope decisions, and reviewed and merged the work. The agents wrote a large share of the code, tests and documentation.
- Quality was enforced by process, not by trust: every change went through a pull request with CI (lint, type-check, pytest, Vitest, Electron tests) and an automated review, and I merged only green work.
- Some parts are better exercised than others. Treat it as a well-tested personal tool, not as audited financial software. This repository is a snapshot: the full development history, with thousands of small agent-authored pull requests, is kept in a private repository and is not published.
- Several `docs/decisions/*.md` files record design trade-offs. They are the best place to see how I reason about the code.

## Licence

[PolyForm Noncommercial 1.0.0](LICENSE). You may read, run, modify and share this for noncommercial purposes. Commercial use is not permitted. This is a source-available licence, not an OSI open-source one.

Third-party dependencies keep their own licences. The NestFeather icon in `branding/` is an original design.

## Support

NestFeather is free for noncommercial use. If it is useful to you, you can [sponsor me on GitHub](https://github.com/sponsors/leonarduk). Entirely optional.
