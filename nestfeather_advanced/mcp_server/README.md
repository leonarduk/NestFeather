# nestfeather-advanced MCP server

Streamable-HTTP MCP server (`app.py`) that exposes
NestFeather data to MCP clients. It imports the sibling `nestfeather` backend in-process rather than
calling its REST API.

Tools are defined in `tools.py`: `list_owners`, `get_portfolio`, `get_account`, `get_live_prices`,
`get_instrument`, `get_transactions`, `summarise_transactions`, `get_cost_basis`, `recompute_cost_basis`, `get_pension_forecast`, `get_retirement_readiness`, `get_data_freshness`, `get_data_coverage`, `list_unmapped_symbols`, `get_data_quality_report`, `list_price_triggers`,
`list_data_files`, `read_data_file`, `create_github_issue`, `add_instrument`, `create_price_trigger`,
`update_price_trigger`, `delete_price_trigger`, `list_watchlist`, `add_to_watchlist`, `remove_from_watchlist`, `get_instrument_fundamentals`,
`get_instrument_valuation`, `get_instrument_technicals`, `screen_instruments`, `screen_portfolio_valuations`, `screen_portfolio_technicals`, `screen_risk_adjusted`, `get_peer_comparison`, `get_allocation`, `get_investment_plan`, `get_ingest_status`, `get_fund_facts`, `get_fx_history`, `get_market_rates`, `get_credit_spreads`, `get_credit_risk`, `backtest_portfolio`, `validate_position`, `search_web` and `fetch_web_page`. The price trigger tools live in
`price_trigger_tools.py`, the data file tools in `data_files.py` and the fundamentals tools in
`fundamentals_tools.py`, `get_fund_facts` in `fund_facts_tools.py`, `summarise_transactions` in `transaction_summary.py`, `get_cost_basis` and `recompute_cost_basis` in `cost_basis_tools.py`, `get_pension_forecast` and `get_retirement_readiness` in `pension_tools.py`, the allocation tool in `allocation_tools.py`, `get_investment_plan` in `plan_tools.py`, `get_ingest_status` in `ingest_tools.py`, `add_instrument` in `admin_tools.py`, `get_fx_history` in `fx_tools.py`, `screen_risk_adjusted` in `risk_return_tools.py` (engine in `nestfeather_advanced/screener/risk_return.py`), `get_market_rates` in `market_rates_tools.py`, `get_credit_spreads` in `credit_spreads_tools.py`, `get_credit_risk` in `credit_risk_tools.py`, `validate_position` in `position_tools.py`, `backtest_portfolio` in `backtest_tools.py` (series loading in `backtest_series.py`, path maths in `backtest_engine.py`), the web search tool in `web_search.py`, the page reader in `web_fetch.py` and `get_data_coverage`
in `coverage_tools.py`, `get_run_log` in `run_log_tools.py`, `list_unmapped_symbols` in `unmapped_symbols_tools.py` and the data quality
roll-up in `data_quality_tools.py`.

## Owners, portfolios and instruments

Near-duplicate tools were merged behind parameters (#249); the old names are no longer listed.

| Tool | Replaces | Arguments |
| --- | --- | --- |
| `list_owners(include_groups=False)` | `list_owners`, `list_owner_groups` | By default returns the owner list, unchanged. With `include_groups=true` returns `{"owners": [...], "groups": [...]}`. |
| `get_portfolio(owner=None, group=None, as_of=None)` | `get_portfolio`, `get_group_portfolio(slug)` | Exactly one of `owner` (owner slug) or `group` (group slug); neither or both is an error. A blank string counts as omitted. |
| `get_instrument(ticker, include=None, start_date=None, end_date=None, fields=None)` | `get_instrument_metadata`, `get_instrument_timeseries` | `include` is a list drawn from `"metadata"`, `"timeseries"` (default both). Returns `{ticker, metadata?, timeseries?}` with only the requested parts. `metadata` is the stored instrument file as-is, so it includes the `proxy` block (#547, see [`add_instrument`](#add_instrument)) when there is one; a malformed block is returned as stored, never raised. An empty or unknown `include`, or `start_date`/`end_date` without `"timeseries"`, is an error. `fields` adds per-row extras to the timeseries (see below). Read-only: the timeseries is served from the stored series only and is never fetched or backfilled (#648); `stored_from` and `warnings` are added to `timeseries` only when the stored series starts after the requested window (`stored_from` is its first date) or nothing is stored (`stored_from` is `null`, `prices` empty, and the backend is not read at all, so no background refresh is queued); likewise `stored_to` (its last date) and a warning when the stored series ends more than a week before the requested end. Both checks allow a week's grace (weekends, holiday runs), so a gap shorter than that is not flagged; when the stored history covers the window none of these keys is present. |

`as_of`, `start_date` and `end_date` are ISO dates (`YYYY-MM-DD`).

### `get_instrument` `fields` (#407)

Without `fields` (or with `[]`) the timeseries rows are `{date, close, close_gbp}`, exactly as
before. `fields` is a list drawn from:

- `"ohlcv"` — adds `open`, `high`, `low` and `volume` to every `prices`/`mini` row, and
  `price_currency` to the timeseries. `open`/`high`/`low` are on the same basis as `close`: the
  listing currency named in `price_currency`, after the same curated pence correction `close`
  gets (so an LSE line quoted in pence reports `GBP`). They are **not** converted to GBP; only
  `close_gbp` is. `volume` is the provider's traded-units count.
- `"source"` — adds `source`, the provider the cached bar came from (e.g. `Yahoo`, `FT`).

A value missing from the cache is `null`. The extras annotate the rows the default call returns,
so bars dropped by the read-time spike guard (`backend/timeseries/outlier_guard.py`) stay dropped.
An unknown entry, or `fields` without `"timeseries"`, is an error.

## Switching tools on and off

Every tool is **on by default**, except `recompute_cost_basis` (see below). Any tool can be switched off on the nestfeather admin page (Support →
MCP tools), which writes `mcp.mcp_tools` in config.yaml. Tools are also grouped into **toolsets**
(`mcp.mcp_toolsets`) that switch as a unit:

| Toolset | Tools |
| --- | --- |
| `portfolio` | `list_owners`, `get_portfolio`, `get_account`, `get_transactions`, `get_cost_basis`, `recompute_cost_basis`, `summarise_transactions`, `get_pension_forecast`, `get_retirement_readiness`, `get_allocation`, `get_investment_plan`, `get_ingest_status`, `backtest_portfolio`, `validate_position` |
| `market` | `get_live_prices`, `get_instrument`, `get_data_freshness`, `get_data_coverage`, `list_unmapped_symbols`, `get_data_quality_report`, `get_instrument_fundamentals`, `get_instrument_valuation`, `get_instrument_technicals`, `screen_instruments`, `screen_portfolio_valuations`, `screen_portfolio_technicals`, `screen_risk_adjusted`, `get_peer_comparison`, `get_fund_facts`, `get_fx_history`, `get_market_rates`, `get_credit_spreads`, `get_credit_risk` |
| `triggers` | `list_price_triggers`, `create_price_trigger`, `update_price_trigger`, `delete_price_trigger` |
| `watchlists` | `list_watchlist`, `add_to_watchlist`, `remove_from_watchlist` |
| `admin` | `list_data_files`, `read_data_file`, `create_github_issue`, `add_instrument`, `get_run_log` |
| `web` | `search_web`, `fetch_web_page` |

```yaml
mcp:
  mcp_toolsets:
    admin: false                  # hides list_data_files, read_data_file, create_github_issue, add_instrument
    web: false                    # hides search_web and fetch_web_page (no outbound web calls)
  mcp_tools:
    delete_price_trigger: false   # any tool name; missing names are on
    remove_from_watchlist: false
  mcp_github_repo: octo/tracker  # target of create_github_issue
```

A tool is on only if its toolset is on **and** its own switch is not `false`. Missing toolset and
tool names are on. So `delete_price_trigger: false` hides that tool while the rest of `triggers`
stays on, but `create_github_issue: true` does not bring the tool back while `admin` is off. An
unknown toolset name, or a value that is not `true`/`false`, is ignored with a warning logged once.

**Off by default: `recompute_cost_basis`.** It is the one tool that rewrites stored holdings in
bulk, so it stays hidden and refused until the admin config sets `mcp.mcp_tools.recompute_cost_basis:
true` (`DEFAULT_OFF_TOOLS` in `tool_switches.py`). A missing key or any value other than `true`
keeps it off; `true` still does not beat a switched-off `portfolio` toolset. This is the opt-in
#218 asked for, done with the admin config rather than an environment variable, since env
switches for tools were removed in #226. The nestfeather admin page lists only tools the server
lists, so until it learns about default-off tools, add the key to config.yaml by hand.

Each tool's toolset is declared in one place, `TOOLSETS` in `tool_switches.py`. A test fails if a
registered tool is in no toolset or in more than one, so a new tool must be added there.

**`mcp_toolsets` needs a matching nestfeather change.** This server reads the toolsets from the
nestfeather backend's config object, like `mcp_tools`. The nestfeather config parser
(`backend/config.py`) builds that object from known keys only, so today it drops `mcp_toolsets`
and every toolset stays on. The toggle takes effect once nestfeather parses the key the way it parses
`mcp_tools` and passes it through. The admin page does not edit toolsets yet. (A per-session subset,
for example chosen with a request header, is a possible follow-up.)

Switch keys for the tools merged in #249 still work: `get_group_portfolio` and `list_owner_groups`
switch `get_portfolio` and `list_owners`, and `get_instrument_metadata` and
`get_instrument_timeseries` switch `get_instrument`. Each old key logs a deprecation warning once
per process; rename it on the admin page. The rules:

- A key for the new tool always wins; old keys for that tool are then ignored.
- Otherwise the new tool is **off if any of its old keys is false**. For example
  `get_instrument_metadata: false` with `get_instrument_timeseries: true` switches `get_instrument`
  off. A merge never switches back on something an admin switched off. The cost is that the other
  half goes off too (e.g. `get_group_portfolio: false` now also hides owner portfolios), so set the
  new key explicitly if that is not what you want.

Old keys are translated to the new tool name before the toolset rule applies, so an old key set
to `true` does not override a disabled toolset either.

There are no environment switches for tools. `SwitchableMCPServer` (`tool_switches.py`) hides a
switched-off tool (or a tool in a switched-off toolset) from `list_tools` and refuses to call it,
for every MCP client; the nestfeather
chat backend also leaves it out of the model's tool list. The server re-reads config.yaml when its
modification time changes, so a change takes effect without a restart when the server and the
admin page share the file (local runs). In Lambda each function has its own copy of config.yaml,
so set the switches in the deployed config.

## `get_allocation`

`get_allocation(owner=None, group=None, by=None, accounts=None, as_of=None)` returns the GBP value
and weight of each bucket, per account and combined, so a client need not bucket `get_portfolio`
holdings itself (#405). Exactly one of `owner` or `group`, as for `get_portfolio`. `by` picks the
dimensions from `asset_class`, `sector`, `region`, `currency` (default all four); `accounts` limits
it to account types such as `["ISA", "SIPP"]`.

- **Classification is nestfeather's.** Buckets are the `asset_class`, `sector`, `region` and
  `currency` each priced holding already carries from nestfeather's holding enrichment (#9196,
  #8530); a holding without one is `Unknown`. Cash is its own `Cash` bucket by asset class, sector
  and region, and counts under its own currency.
- **Reconciles with `get_portfolio`.** It sums each holding's `market_value_gbp`, as
  `get_portfolio` does, rather than calling nestfeather's `aggregate_by_sector`/`aggregate_by_region`,
  which re-price from the live snapshot. Bucket values are rounded to the penny so they sum exactly
  to the total; without `accounts`, `total_value_gbp` equals `total_value_estimate_gbp`.
- **`region_basis: "domicile"`.** Region is where a fund is domiciled or listed, not its
  look-through exposure (leonarduk/NestFeather#9296). `currency_basis: "listing"` likewise means the
  quote currency, not the underlying assets' currencies.

## `get_investment_plan`

`get_investment_plan(owner)` returns the owner's investment plan record, drift against its target and
whether it is due for review (#557). It is the natural first call for "review my portfolio",
alongside `get_allocation`: the plan holds the owner's own target mix, vehicles, assumptions,
decisions (with rejected alternatives), open questions, dated evidence and review triggers.

- **The record is nestfeather's.** It lives at `<data_root>/plans/<owner>.json` and is loaded and
  validated by nestfeather's `backend.common.investment_plan` (leonarduk/NestFeather#9547); this tool
  never parses the file itself. `plan` is the record as stored, with the plan's disclaimer.
- **Drift is the Rebalance page's.** The plan target becomes an `AllocationPolicy`
  (`parse_policy`) and `backend.common.rebalance_plan` buckets the holdings and computes
  `class_drift`, so the figures match the Rebalance page for the same targets. `drift.rows` has one
  `{class, parent, label, plan_classes, target_pct, current_pct, drift_pp, value_gbp}` per class held
  or targeted; `drift_pp` is current minus target in percentage points, and a class held but not
  targeted has a 0 target.
- **Sub-class or top-level.** On a backend with sub-asset classes (leonarduk/NestFeather#9543,
  `rebalance_plan.split_classes`), plan classes such as `long_gilts`, `short_gilts` and `gold` get
  their own rows (`basis: "sub_asset_class"`, `parent` set); split-class holdings with no known
  sub-class form a row with no target, named in `data_notes`. On an older backend, or for a plan
  class the page cannot target (e.g. `small_cap_value`), plan classes are summed into their parent
  (`basis: "asset_class"`, listed in `plan_classes`) and `data_notes` gives the reason.
- **Gaps.** Unclassified holdings are a row with no target, so the weights sum to 100; unpriced
  holdings are left out and named in `data_notes`. If the portfolio cannot be built, `drift` is null
  and `data_notes` says why; the plan is still returned.
- **Staleness.** `stale` is true when `review.next_review` has passed or the newest `evidence.as_of`
  is over 180 days old; `stale_reasons` gives each reason.
- **Missing or malformed plans.** No plan file gives `plan_recorded: false`, `plan`/`drift`/`stale`
  null and a `message`, not an error. A file that fails validation (weights not summing to 100, an
  unknown class key, a bad date, invalid JSON) or cannot be read is a `ToolError` naming each
  problem, e.g. `target.0.class: Unknown class 'crypto'`. On an nestfeather backend without the plan
  module (before leonarduk/NestFeather#9547) the tool is still listed and returns a `ToolError` asking
  for an updated backend.

Read-only: the plan is edited in the app.

## `get_transactions`

Returns transactions newest first, filtered (case-insensitively) by `owner`, `account`, `ticker`,
`tx_type` (one type), `types` (a list such as `["BUY", "SELL", "TRANSFER_IN"]`) and an inclusive
`start_date`/`end_date`. Filters are applied before `limit` (default 20, clamped to 1..200).

Non-string, empty or whitespace-only entries in `types` are rejected with an error (so `types=[""]`
never silently means "no filter"); an empty list means no type filter.

**Breaking change (0.5.0):** the tool used to return a bare list of rows. It now returns an
object; migrate by reading `result["transactions"]`. The only known consumer, the nestfeather chat
backend, passes tool output to the model as text, so it needs no change.

Result fields:

- `transactions` — the returned rows, newest first (fields with no value are omitted; SELL rows
  carry `realised_gain_gbp` where the cost is known).
- `total_count` — **all** rows matching the filters, before `limit`.
- `returned` — rows in `transactions`.
- `truncated` — `true` when `total_count > returned`.
- `counts_by_type` — upper-cased type to count over **all** rows matching the filters, before
  `limit` (not just the returned window), so it sums to `total_count`.

The newest rows are usually cash (INTEREST, DIVIDEND, DEPOSIT, FEES), so a default call can contain
no trades at all. Pass `types=["BUY", "SELL"]` to see trades.

## `get_cost_basis`

`get_cost_basis(owner, account, ticker)` explains one holding's cost basis (#217): the value, where
it came from, and how it was reached. Use it when a gain looks wrong (a false £0.00, or a gain the
size of the whole holding). Read-only.

- **The numbers are the portfolio's.** `cost_basis_gbp`, `cost_basis_source` and `gain_gbp` are
  read from the holding as `build_owner_portfolio` enriches it, the same builder behind
  `get_portfolio` and the nestfeather UI, so they cannot differ from what the user sees.
  `cost_basis_gbp` is the cost the gain is measured from: the booked cost when there is one, else
  the effective (derived) cost. `cost_per_unit_gbp` is that divided by `units`.
- **`cost_basis_source`** is one of `book` (booked, or a fully priced transaction pool),
  `book_suspect` (booked, but the implied unit cost is over 20x from the reference price; gain
  withheld), `estimate` (set from a market price on purpose, #10095), `derived` (units x the close
  near the acquisition date), `unknown` (units x today's price, a guess; gain withheld), `cash` or
  `none` (no units). `cost_reliable` is false for `book_suspect`, `unknown` and a zero cost.
- **`steps`** says in plain English what happened. **`trace`** holds the inputs: `stored` (the
  account file's cost, date and tag), `transactions` (`applied` is `cost` when the Section 104
  pool priced every unit, `acquired_date` when only the date of the unknown-cost units was taken;
  `pool` is the backend's own replay; `rows` the trades), `book` (the booked cost and any scaling
  override, with `choice` `scaled` when a pence figure was rescaled), `derivation` (`method`
  `acquisition_close`, `current_price` or `none`, and the close used), `instrument` (the resolved
  price key).
- **Can it drift?** nestfeather's `get_effective_cost_basis_gbp` reports its own decisions
  (`trace` keyword, leonarduk/NestFeather#11800): the tool returns them as `trace.backend_steps`
  (`instrument`, then `booked` or `acquisition_close` / `cached_price` / `current_price` and
  `derived`, each with the values that drove it) with `trace.basis: "backend"`, and checks the
  backend's final `cost_basis_gbp` against the shown value. The plain-English `steps` still come
  from replaying nestfeather's steps with nestfeather's own helpers (`fill_missing_costs`,
  `replay_transactions`, `get_scaling_override`, `_derived_cost_basis_close_px`), also checked
  against the shown value. If either disagrees, `trace.consistent` is false and a warning step
  says so: the value is still right, the explanation is not. Against an older nestfeather without
  the keyword, only the replay is available and `trace.basis` is `replayed`.
- **Errors.** An unknown owner, account or ticker is a tool error that lists the valid ones.
  `account` is the file stem (`isa`) or `account_type` (`ISA`), any case; `ticker` matches its
  canonical form (`BP.` finds `BP.L`).

## `recompute_cost_basis`

`recompute_cost_basis(owner, account, confirm)` reruns nestfeather's derive-from-transactions pass
for one account and reports what changed (#218). **Off by default** (see
[Switching tools on and off](#switching-tools-on-and-off)) and refused unless `confirm=true`.

- **NestFeather's own rebuild.** It is the rebuild nestfeather runs after a transaction is saved
  (`store.rebuild_portfolio` from `resolve_store_without_request`, local files or S3): a Section
  104 pool cost per instrument, carrying forward what the transactions cannot give, such as the
  cost of transferred-in units of unknown cost or holdings no transaction mentions. It helps when
  the holdings file is stale against the transactions. It cannot invent a cost the transactions do
  not have; `get_cost_basis` shows which case a holding is in.
- **Before/after per ticker.** `changes` lists each ticker whose `units`, `cost_basis_gbp` or
  `cost_basis_source` (the values `get_portfolio` shows) or `stored_cost_basis_gbp` (the cost in
  the file) changed, as `{ticker, before, after}`; a ticker the rebuild adds or drops has `null` on
  one side. The stored cost is there because the shown cost can already include a transaction-pool
  cost filled in memory, so a rebuild that writes that cost to the file changes only the file.
  `unchanged` counts the rest.
- **Idempotent.** The rebuilt holdings are compared with the stored ones first; when they match,
  nothing is written (`written: false`, not even `last_updated`) and `changes` is empty. After a
  write, the saved file is read back and must match, else the call fails.
- **Audited.** Every confirmed run, including one that changes nothing, is appended to
  nestfeather's admin audit trail (`backend.data_quality.audit`, the same JSONL file as timeseries
  edits and bot settings) as action `recompute_cost_basis`, with the full stored and rebuilt
  holdings and the diff, actor `mcp`. It is also logged. If the audit line cannot be written (e.g.
  a read-only filesystem), the run still returns, with `audit.recorded: false` and the error.
  Refused calls (no `confirm`, read-only demo dataset, no transactions file) change nothing and
  are not audited.

## `summarise_transactions`

`summarise_transactions(owner, account=None, start_date=None, end_date=None, group_by=None)`
aggregates server-side over **every** matching row (no `limit`), so totals need no paging or
client-side arithmetic. Every money field is GBP with a `_gbp` suffix; unlike `get_transactions`
rows (`amount_minor` in pence), nothing is in minor units. Read-only (#406).

- `owner` is required (an owner with no transactions at all is an error); `account` (e.g. `sipp`)
  and the inclusive `start_date`/`end_date` (`YYYY-MM-DD`) are optional and case-insensitive.
- `group_by` is a list drawn from `type`, `account`, `tax_year` (default all three; `[]` gives
  one grand total). Tax years are UK (6 April to 5 April), labelled `2025-2026`; undated rows
  fall under `undated`.

Result fields:

- `groups` — one entry per combination of the `group_by` values, with `count`, `total_gbp` and
  `unvalued_count` (rows with no cash amount, e.g. in-specie `TRANSFER_IN` of units).
- `pension_contributions_by_tax_year` — for defined contribution pension accounts (e.g. `sipp`), per tax year:
  `personal_contributions_gbp`, `tax_relief_gbp`, `gross_contributions_gbp` (personal + relief),
  `transfers_in_gbp` (plus `transfers_in_unvalued_count`) and `other_deposits_gbp`, each with a
  `_count`. Classification uses the stored type and comment: `TRANSFER_IN`, or a `DEPOSIT`
  commented "transfer in", is a transfer; "tax relief" is relief at source; any other
  "contribution" is personal; anything else is `other_deposits`. **Transfers are never counted as
  contributions.** The logic is `pension_contributions_by_tax_year()` in `transaction_summary.py`,
  importable for allowance/carry-forward work.
- `sells_with_unknown_cost_basis` — `count`/`proceeds_gbp` of SELLs with no matched cost
  (`cost_basis_gbp` 0, `unmatched_units` > 0) and `partially_matched_count`/
  `partially_matched_proceeds_gbp` for SELLs only partly matched; their realised gain is missing,
  so realised gains are understated.
- `row_count` (all matching rows) and `excluded_non_gbp_count` (rows left out of every total
  because their currency is not GBP).

## `get_pension_forecast`

`get_pension_forecast(owner, death_age=None, retirement_age=None, contribution_annual=None,
contribution_monthly=None, investment_growth_pct=None, desired_income_annual=None,
state_pension_annual=None, db_income_annual=None, db_normal_retirement_age=None, db_pensions=None,
partner=None, include_cashflow=True)` returns what the app's Pension Forecast page shows, plus an
annual-allowance / carry-forward view. Read-only (#412, #866). It needs an nestfeather backend with
`backend.pension_page` (leonarduk/NestFeather#11563); on an older one the server starts but the call
fails and says so. The same goes for the other backend modules the pension tools import
(`backend.retirement.history`, and `backend.common.accounts_root`, the public request-free
accounts-root helper from leonarduk/NestFeather#11797 that replaced the private
`backend.routes._accounts`, #874).

**Inputs.** Each comes from the argument, else the owner's saved page setting
(`settings.json`, key `pension_forecast`), else the page's default. `forecast.assumptions` and
`inputs.input_sources` say which.

| Input | Argument | Page default |
| --- | --- | --- |
| Planning horizon | `death_age` | 90 (a year after retirement if retirement is 90 or later) |
| Retirement age | `retirement_age` | UK state pension age |
| State pension, GBP a year | `state_pension_annual` (0 excludes it) | full new State Pension, 12,548 (2026/27) |
| Contributions, gross GBP | `contribution_monthly` or `contribution_annual`: the **total** into the pot | saved amounts or percentages of salary (employee + employer); 250 + 150 a month |
| Defined benefit pensions | `db_pensions` (list of `{annual_income_gbp, normal_retirement_age, name?}`) and/or the `db_income_annual` + `db_normal_retirement_age` pair (always given together). Given both, the pair is added to the list; whatever is given replaces the saved list (up to 20 in all). `db_pensions=[]` alone means none; with neither, the saved list is used | none |
| Investment growth | `investment_growth_pct` (may be negative, down to -100) | saved slider: Cautious 3, Balanced 5, Higher risk 7; else 5 |
| Retirement spending (household) | `desired_income_annual` | the household budget x 12 when it is kept as expense items (even if a monthly figure is saved, leonarduk/NestFeather#11611), else saved monthly spending x 12, else the budget's monthly total x 12, else 24,000 |
| Partner | `partner` (another owner; `""` plans alone) | saved partner, else none |

- Salary, pension method, expense items, lump sums and the other saved inputs are returned in
  `inputs.saved_settings`; they have no override arguments.
- A total contribution override keeps the saved employer part and counts the rest as the owner's
  own (this affects take-home pay in the cashflow).
- Contributions saved as a percentage of salary with no salary saved are an error, as the page
  will not forecast them, unless a total is passed. Unreadable settings are an error too.
- Arguments apply to the owner. A partner's inputs always come from their saved settings, with the
  owner's growth assumption and no desired income, as on the page.
- Negative amounts (other than growth), `investment_growth_pct` below -100, `retirement_age` over
  100 and a `death_age` not after retirement are rejected.
- The tool's growth floor is deliberately stricter than the HTTP route's. `MIN_INVESTMENT_GROWTH_PCT`
  (-100, in `pension_tools.py`) rejects any growth rate below -100 with a `ToolError`, and -100 itself
  is accepted. `GET /pension/forecast` (`backend/routes/pension.py` in nestfeather) does not bound
  growth at all, so the same input can be refused by the tool and reach the backend's forecast, which
  breaks below -100. Operators comparing the two should expect this divergence.

**Output.**

- `forecast`: the `GET /pension/forecast` result (the tool calls the route's own
  `forecast_for_owner` after the route's owner-access check), plus `assumptions`.
- `inputs`: values used and their sources, `monthly_contributions`, `saved_settings`,
  `pension_method`, `take_home_this_year` (null without a salary) and `retirement_date`.
- `partner`: `{owner, forecast, inputs}` or null. A saved partner who is not an owner, or whom the
  caller may not see, is left out and `notes` says so; naming one in `partner` is an error.
- `household`: `retirement_spending_annual_gbp`, `combined_projected_pot_gbp`, the shared `budget`,
  `isa_savings` (today's adult ISAs; `error` if unreadable), `income_milestones`, `cashflow` (one
  row a year; omit with `include_cashflow=false`), `shown_on_page` (whether the page would draw the
  cashflow) and `assumptions`. The settings rules and these calculations are the backend's
  `backend.pension_page`, held to the page's own TypeScript by a parity test in nestfeather.
- `annual_allowance` covers the current UK tax year and the three before it. Each `tax_years`
  entry has its `tax_year` label, `annual_allowance_gbp` (standard allowance for that year:
  £40,000 to 2022-23, £60,000 from 2023-24; `annual_allowance_assumed` is true for years past the
  last known figure), `personal_contributions_gbp`, `tax_relief_gbp`, `gross_contributions_gbp`
  (personal + relief), `transfers_in_gbp_excluded`, `excess_over_allowance_gbp` and
  `unused_allowance_gbp`. Then `current_year_allowance_remaining_gbp`,
  `carry_forward_available_gbp` (unused allowance of the three previous years) and
  `total_headroom_this_tax_year_gbp`. Contributions per tax year come from
  `pension_contributions_by_tax_year()` (see `summarise_transactions`), so transfers-in never
  count. Excess contributions in earlier years are assumed to have used carry forward (earliest
  year first) before the current year's headroom is computed.
- **Limits, stated in every response** (`visibility_warning`, `assumptions`): only pensions
  recorded in nestfeather are seen; employer schemes, salary sacrifice and other pensions are
  invisible, so the real headroom may be lower. Carry forward needs pension-scheme membership in
  each earlier year (not checked). The tapered annual allowance and the money purchase annual
  allowance (MPAA) are not modelled. Relief at source is counted in the tax year the provider
  credited it, which can be the year after the contribution it relates to. Information, not advice.

## `get_retirement_readiness`

`get_retirement_readiness(owner)` returns the Pension Forecast page's retirement readiness card
(#866): `report` (the latest stored run of the nestfeather monitor: inputs, headline sustainable
income, historical-window results, changes since the previous run, market facts, narrative and
caveats; null if none is stored), `trend` (one point per stored run) and `notes`. Read-only: it
does not run the monitor (use "Run now" on the page), so check `report.run_date`. The monitor has
its own inputs, which can differ from the saved page settings. The caller must be authorised for
the owner; an owner that does not exist gives the same "not authorized" error as one the caller may
not see. Runs are read from the backend's readiness store, `RETIREMENT_READINESS_URI` or else
`<data_root>/retirement_readiness`, keyed by the owner's directory name; it is not under the
accounts root, and it is the store the page's own route reads and the monitor writes.
Information, not advice.

## `get_ingest_status`

`get_ingest_status(owner=None, account=None, source=None, limit=10)` answers "did the statement
load, and what was dropped?" when imported data looks wrong (#219). Read-only: it reads the
per-run summaries the nestfeather backend records for every import
(`backend.common.import_runs`, leonarduk/NestFeather#11769), never re-runs an import and never reads
the statement file. Imports made before the backend began recording runs have no record.

- `owner` (from `list_owners`; omit for every owner the caller may read), `account` (runs that
  touched it) and `source` (a provider such as `hargreaves`, or a source file name) filter the runs.
  `account` and `source` match the whole name in any case, never a substring (`isa` does not match
  `isa2`); this is the documented contract of the backend's `list_import_runs`
  (leonarduk/NestFeather#11799; pinned by `test_list_import_runs_filters_are_exact_and_case_insensitive` in
  nestfeather's `tests/test_import_runs.py`). `limit` is 1-50.
- Returns `{owners_checked, owners_not_authorised, owners_errored, count, runs, notes}`, newest run first; `count` is the number
  of runs returned (at most `limit`), not the number that matched. Each run
  is `{id, owner, provider, source_file, accounts, started_at, finished_at, status, error,
  rows_read, rows_accepted, rows_rejected, rows_duplicate, rejects, unmapped_symbols}`.
- `status` is `succeeded`, `partial` (some rows rejected; `rejects` gives each reason) or `failed`
  (the file could not be parsed or written; `error` says why and `rows_read` is 0). Rows already
  stored count as `rows_duplicate`, not as rejects.
- `unmapped_symbols` are instruments an imported row names but gives no ticker for; importers do no
  ticker lookup. This is not `list_unmapped_symbols`, which checks stored holdings and transactions
  against known instruments. `rejects` and `unmapped_symbols` are capped per run; the row counts are exact.
- The caller must be authorised for each owner; with `owner` omitted, owners it may not read are
  counted in `owners_not_authorised`, not named; an owner whose access check fails unexpectedly is
  counted in `owners_errored` (and logged) with a note that the listing is incomplete, while an explicit
  `owner` raises a tool error. A backend without run recording is a tool error.

## `get_fx_history`

`get_fx_history(currencies, start_date=None, end_date=None, max_rows=2000, include_inverse=False)`
returns stored daily FX rates to GBP (#408). Read-only: it reads the backend's canonical FX store
via `backend.timeseries.cache.load_fx_history` (leonarduk/NestFeather#9322) and never fetches. The
older `timeseries/meta/{CCY}GBP_FX.parquet` series are not used.

- `currencies`: 1-10 ISO 4217 codes, case-insensitive, duplicates ignored. Anything that is not
  three letters is an error, as is a malformed date or `start_date` after `end_date`.
- Each `currencies` entry is `{currency, gbp_per_unit: [{date, rate}], first_date, last_date, rows,
  total_rows, truncated}`, rows oldest first. **`rate` is GBP per 1 unit of the currency** (EUR
  0.86 means 1 EUR = 0.86 GBP; multiply a foreign amount by it to get GBP), rounded to 6 dp. `include_inverse=true`
  adds `units_per_gbp` (= 1 / rate) to each row; it is never returned unlabelled.
- `max_rows` (1-10000) caps rows per currency; when `truncated` the most recent rows are kept and
  `note` says so. History starts in 2007 for USD/EUR/CAD.
- `GBP` is accepted: it returns `gbp_per_unit_constant: 1.0`, no rows and a `note`.
- Currencies with no stored rows in the range are listed in `missing` rather than failing the call.

## `get_market_rates`

`get_market_rates(series=None, start_date=None, end_date=None)` returns UK Bank Rate and nominal
par gilt yields from Bank of England IADB series stored in the data root (`timeseries/boe/`,
written by the nestfeather backend's scheduled refresh, leonarduk/NestFeather#9322). Read-only: it
reads the stored files through `backend.timeseries.boe_rates` and never calls the BoE (#409).

- `series`: names `bank_rate` (IUDBEDR), `gilt_5y` (IUDSNPY), `gilt_10y` (IUDMNPY), `gilt_20y`
  (IUDLNPY), or the BoE codes; default all. The names are derived from the backend's
  `BOE_SERIES` registry, so a series added there appears here as `gilt_<tenor>y`.
- `end_date` defaults to today, `start_date` to 365 days before `end_date`. Unknown series,
  malformed dates and `start_date` after `end_date` are errors.
- Every value is in `percent`, with its BoE code and source: top-level `units`/`source`,
  `series` (per name: `code`, `description`, `tenor_years`, `units`, `source`) and `latest`
  (per name: most recent `value` and `date` on or before `end_date`, even if before
  `start_date`).
- `rows` are `{date, <name>: value}` oldest first; a series that did not publish that day is
  `null`, never 0 (gilt yields often lag Bank Rate by a day). At most 1000 rows, the most
  recent ones (as `get_fx_history` keeps), with `total_count`, `returned` and `truncated`.
  `no_data` lists names with nothing stored in the
  window.

## `get_credit_spreads`

`get_credit_spreads(series=None, start_date=None, end_date=None)` returns corporate credit spreads
from FRED series stored in the data root (`timeseries/fred/`, written by the nestfeather backend's
scheduled refresh, leonarduk/NestFeather#10602). Read-only: it reads the stored files through
`backend.timeseries.fred_series` and never calls FRED (#687). Spreads are a default/credit-risk
signal (the free stand-in for CDS prices), not an equity-volatility measure.

- `series`: names `baa_10y` (BAA10Y, Moody's Baa minus 10y Treasury, from 1986), `aaa_10y`
  (AAA10Y, from 1983), `us_high_yield` (BAMLH0A0HYM2), `us_investment_grade` (BAMLC0A0CM),
  `euro_high_yield` (BAMLHE00EHYIOAS), or the FRED codes; default all.
- `end_date` defaults to today, `start_date` to 365 days before `end_date`. Unknown series,
  malformed dates and `start_date` after `end_date` are errors.
- Values are percentage points (`units: percent`). `latest` gives per name the most recent
  `value` and `date` on or before `end_date`, `change_13w_pp`/`change_52w_pp` against the value
  on or before 13/52 weeks earlier (null when the history is shorter), `percentile` (percent of
  stored days up to `end_date` at or below the latest value) and `history_start`. The ICE BofA
  series only cover about the last 3 years on FRED, so their percentile is short-window; `note`
  says so when one is requested.
- `rows`, `total_count`, `returned`, `truncated` and `no_data` work as in `get_market_rates`
  (missing days are `null`, never 0; at most 1000 rows, the most recent ones).
- Licensing: the Moody's and ICE series on FRED are provider-copyrighted (ICE's is personal,
  non-commercial use). Check the terms before shipping this in a paid tier; it can be switched
  off with its tool switch or the `market` toolset.

## `get_credit_risk`

`get_credit_risk(ticker=None, tickers=None, owners=None)` gives a per-company credit/distress
verdict (#701). Pass exactly one of `ticker`, `tickers` (up to 20) or `owners`. Owners mode
screens every held company and lists funds, ETFs and investment trusts under `skipped`.
It reads `fetch_fundamentals` (Altman Z, interest cover, net debt / EBITDA, current ratio, free
cash flow), `instrument_technicals` (fall from the 52-week high, price vs the 200-day average)
and, once per call, `get_credit_spreads` for market context. It adds no new data source.

- Band rule (`THRESHOLDS` in `credit_risk_tools.py`): `high` if Altman Z < 1.8 or interest
  cover < 1.5. Otherwise `watch` if any of: Z 1.8–3.0, net debt / EBITDA > 4, negative
  FCF, or more than 40% below the 52-week high while under the 200-day average. Otherwise
  `low`. `unknown` when the core solvency inputs are null; it never defaults to safe. A
  current ratio < 1 is only added as a supporting reason to a company already flagged, since
  on its own it is normal for retailers, grocers and subscription businesses.
- Financial and property sectors (metadata `sector`) get `not_applicable: true`. Z and
  interest cover are not used for them, and the band rests on the remaining signals.
- Each result carries `reasons` (the thresholds crossed), `mitigations` (net cash),
  `signals` (`{value, threshold, as_of, source}` per input) and `data_gaps`.
- Signals against fixed thresholds, not a rating or a recommendation.

## `backtest_portfolio`

`backtest_portfolio(owner=None, preset=None, weights=None, window=None, start_date=None,
end_date=None, amount_gbp=None, over_months=0, contribution_gbp=0, cash_rate="bank_rate",
rebalance="none", rolling=False, compare_months=12, annual_withdrawal_gbp=None)` runs today's
holdings or a model mix through stored history (#411). Read-only: it reads stored prices
(`timeseries/meta`), dividends (`timeseries/corporate_actions`), FX (`timeseries/fx`) and Bank of
England series (`timeseries/boe`) and never fetches. Historical arithmetic, not advice. It is in
the `portfolio` toolset because owner mode returns that owner's holdings.

- Exactly one of `owner` (current holdings, each on its own price history where that covers the
  window, else its asset-class block), `preset` (`60_40`, `80_20`, `cash_bucket_60_40`,
  `permanent`, `all_weather`, `golden_butterfly`) or `weights` (asset class -> weight, summing
  to 1). `cash_bucket_60_40` holds 3 years of `annual_withdrawal_gbp` (default 4% of the
  amount) in cash and the rest 60/40; `annual_withdrawal_gbp` is ignored for every other preset,
  for `weights` and for `owner`.
- `window` (`2008` from 2007-10-31, `2020` from 2020-02-19, `2022` from 2021-12-31; five
  years) or `start_date`/`end_date`. When a block has no stored history on the start date, the
  start moves to the first day every block does and `start_adjusted` says so. When the
  requested end (an `end_date`, or a window's five years) is after the latest stored day, the run
  ends there and `end_adjusted` gives `{requested, used, reason}`.
- `over_months` phases the amount in from cash in equal monthly tranches; `contribution_gbp`
  adds money monthly; `cash_rate` is `bank_rate` (IUDBEDR, accrued daily act/365) or a fixed
  percent; `rebalance` is `none` or `annual`.
- `rolling=true` compares phasing with a lump sum for every monthly start between
  `start_date` and `end_date`, `compare_months` later: win rate, median, best and worst (% of
  the amount) and win rate by start year. Starts are the first business day of each month,
  except that a mid-month `start_date` (e.g. 2008-01-15) is itself the first start. Capped at
  300 starts (`truncated`). The disclosure
  covers every start: each block lists every series any start used, from its first to its last
  day of use, `route_changes` says from which start a block switches route (e.g. VWRL.L from
  2012-06), and `proxy_share_pct`/`price_only_share_pct` are `{min, max}` across starts.
- Output: worst fall (peak, trough, recovery dates, months from peak to recovery), values at 1y,
  3y, 5y and the end, and a value path of at most 120 points. Falls and returns use a unitised
  value, so contributions are not counted as gains.

Disclosure: every block (or holding) lists the series used with dates, `basis`
(`total_return`, `price_only`, or `partial` with `price_only_until`) and whether it is a
`proxy`; `proxy_share_pct` and `proxy_note` give the share of starting value that ran on a
stand-in. Total return is derived by reinvesting stored dividends on their ex-dates, so a
dividend payer is price only before its first stored dividend (2013-14 for most LSE lines).
In owner mode a ticker held in several accounts is summed; if the accounts disagree on its asset
class or currency, the first account's values are used and `data_notes` says so.

| Block | Series (oldest first) | Notes |
| --- | --- | --- |
| `equity` | `VWRL.L`; for starts before May 2012 `US_MARKET` (1926) -> `IOO.N` (2000) -> `IWRD.L` (2009-01-02), USD ones x USD/GBP | `US_MARKET` is the Ken French daily US market total return: US only. iShares Global 100 is developed mega-caps only; it fell about 13% in GBP in calendar 2008 against about 19% for MSCI World. Brunner (`BUT.L`) is not used: before 1988 its stored closes are month-end prices carried across every day |
| `small_cap_value` | `US_SMALL_VALUE` (1926) -> `IJS.N` (2000), x USD/GBP | Ken French daily small/high book-to-market portfolio before `IJS.N` |
| `equity_growth` | `US_LARGE_GROWTH` (1926) -> `IWF.N`, x USD/GBP | Ken French daily big/low book-to-market portfolio before `IWF.N`; US only |
| `equity_value` | `US_LARGE_VALUE` (1926) -> `IWD.N`, x USD/GBP | Ken French daily big/high book-to-market portfolio before `IWD.N`; US only |
| `equity_income` | `US_HIGH_DIVIDEND_MONTHLY` (1927, x USD/GBP) -> `VHYL.L` (2013) | Ken French highest dividend-yield quintile, monthly interpolated daily: no stress horizon under a month on it |
| `low_volatility` | `US_LOW_VARIANCE_MONTHLY` (1963-07) -> `USMV.N` (2011), x USD/GBP | Ken French lowest-variance quintile, monthly interpolated daily: no stress horizon under a month on it |
| `long_gilts` | `SYN_GILT_LONG_MONTHLY` (1970) -> 10y zero-coupon yield at duration 13 (1982) -> 20y zero-coupon (1992) -> 20y par (2000) -> `GLTL.L` (2012-05) | synthetic gilts are proxies; the monthly one is the OECD monthly 10y yield interpolated daily, so the stress test gives no horizon under a month on it |
| `intermediate_gilts` | `SYN_GILT_10Y_MONTHLY` (1970) -> 10y zero-coupon (1982) -> 10y par (1993) -> `IGLT.L` (2008-01), duration 8 | as above |
| `short_gilts` | cash -> `IGLS.L` (2009-04) | cash is a proxy |
| `index_linked` | `SYN_LINKER_FROM_10Y_REAL` (1985) -> `INXG.L` (2008-01) | the BoE 10y real zero-coupon yield at a 15-year duration plus RPI growth lagged 8 months; nothing before 1985 (linkers start in 1981, the real curve in 1985) |
| `corporate_bonds` | `SYN_CORP_FROM_GILT_PLUS_US_SPREAD` (1986) -> `SLXX.L` (2008-01) | the BoE 10y gilt yield plus the US Baa-Treasury spread at an 8-year duration: a UK rate with a US credit spread |
| `gold` | `GOLD_FRANKFURT` (1968 to 1998-12, GBP) -> `GOLD` COMEX future (2000-08) -> `PHAU.L` (2008-01), USD ones x USD/GBP | no income, so price = total return. No daily gold is stored for 1999 to 2000-08: a backtest holds gold flat across it; the stress test reports no gold return there |
| `commodities` | `COMMODITIES_MONTHLY` (1970) -> `SPGSCI` (1984, price only) -> `DBC.N`, x USD/GBP | the World Bank monthly index interpolated daily: no stress horizon under a month on it |
| `property` | `US_REAL_ESTATE` (1926, x USD/GBP) -> `UK_PROPERTY` (1988-07, price only) | Ken French US real-estate companies, then Land Securities, British Land and Hammerson equal-weighted; listed property companies, not a REIT index |
| `cash` | Bank Rate (1970; Minimum Lending Rate 1972-81) or the fixed `cash_rate` | |

## `get_data_freshness`

Answers "which series have not updated in a number of days?". Read-only: it reads the cached
series (`load_cached_meta_timeseries_full`) and never triggers a live provider fetch.

| Argument | Default | Meaning |
| --- | --- | --- |
| `min_age_days` | `7` | Report series whose latest data point is at least this many **calendar** days old (`>= 0`). A series exactly at the threshold is included. |
| `as_of` | today | Reference date, `YYYY-MM-DD`. A blank value is treated as omitted, like the other tools' optional dates; anything else that is not an ISO date is an error. |

Result: `as_of`, `min_age_days`, `count`, and four lists. Nothing is silently dropped: every cached
series is in exactly one list or is below the threshold.

- `stale` — `ticker`, `exchange`, `last_date`, `days_since_last_update`; most stale first.
  `count` is the length of this list only.
- `no_data` — empty cache file, or no usable date.
- `future_dated` — `last_date` after `as_of` (usually clock skew or bad data), with `days_ahead`.
- `unreadable` — a cache file that failed to load, with the `error`. One bad file does not fail
  the report.

Limits: staleness is not business-day aware (with a threshold of 3 a daily series can be flagged
after a long weekend), every series shares one threshold, and the tool scans the whole cache on
each call, which may be slow when the cache is S3-backed.

## `validate_position`

`validate_position(owner, account, ticker, band=20)` sanity-checks one stored position against the
market price, to find bad cost data (#222) that was previously spotted by eye. Read-only: it reads
the stored account file, the price snapshot and the instrument metadata, and changes nothing.
`account` is the account file name (case-insensitive, as in `get_account`).

It compares the implied cost per unit (`cost_basis_gbp / units`) and the stored value per unit
(`value_gbp / units`) with the current market price in GBP (`get_price_snapshot`, which already
applies the backend's pence scaling), and flags:

| Flag `code` | Raised when |
| --- | --- |
| `cost_per_unit_out_of_band` | the implied cost per unit is more than `band` times, or less than `1/band` of, the price; or is about 100x or 0.01x the price whatever the `band` |
| `value_per_unit_out_of_band` | the same test on the stored value per unit |
| `non_positive_units` | units are zero, negative or missing |
| `non_positive_cost` | cost basis is zero, negative or missing |
| `currency_mismatch` | the holding's `currency` differs from the instrument metadata's `currency` |

A 100x or 0.01x ratio (the backend's `is_scale_step` test, the usual GBX/GBP error) is always
flagged and its reason says whether it looks like pence recorded as pounds or the reverse. The
default `band` is the backend's booked-cost plausibility band (`BOOK_COST_PLAUSIBILITY_BAND`, 20);
it must be above 1. Pence and sterling count as the same currency, and a currency missing on either
side is not a mismatch.

Result: `{owner, account, ticker, ok, band, market_price_gbp, instrument_currency, flags,
holdings}`. `ok` is true when nothing is flagged, false when something is, and null when nothing is flagged but there was no GBP market price (a quote in another currency is ignored), so the price checks did not run; each flag is `{code, reason}` with a plain-English
`reason`. `holdings` has one entry per stored row for the ticker (a position bought in lots has
several), each with `units`, `cost_basis_gbp`, `value_gbp`, `implied_cost_per_unit_gbp`,
`implied_value_per_unit_gbp`, `cost_to_price_ratio`, `value_to_price_ratio`, its own `flags` and
`checks_skipped`. A check that cannot run (no market price, no stored value) is listed in
`checks_skipped` rather than failing the call. An unknown owner or account, or a ticker the account
does not hold, is an error.

## `get_data_coverage`

`get_data_coverage(tickers=None, owner=None)` answers "how far back does each series go, and where
are its holes?". Pass `tickers`, `owner` (that owner's current holdings, as `get_data_freshness`
counts them) or both; with neither it covers every cached series. Read-only: it reads only the
`Date` column of each cached parquet file and never fetches.

Result: `{count, series, missing, unreadable}`.

- `series` — `ticker`, `first_date`, `last_date`, `rows`, `largest_gap_days` with
  `largest_gap_from`/`largest_gap_to`. Gaps are calendar days between consecutive dated rows (3 is
  an ordinary weekend). Counts describe the stored file, before the read-time spike guard drops any
  bad bar, so `rows` can exceed what `get_instrument` returns. `count` is the length of this list.
- `missing` — `ticker`, `reason`: no cached series, a ticker that does not resolve to
  `SYMBOL.EXCHANGE`, or a file with no dated rows. Not an error.
- `unreadable` — `ticker`, `error` for a file that failed to read.

An unknown `owner`, or a `tickers` value that is not a non-empty list of strings, is an error. At
most 500 tickers per call.

## `get_run_log`

`get_run_log(job=None, since=None, limit=20)` answers "did that scheduled job run, and how did it
go?". It is read-only and reads the run records the backend already keeps
(`backend.bots.runs`, `data/bots/runs/<job>.json` or `BOTS_STORAGE_URI`): one document per
registered bot/job, the last 50 runs each, including skipped and failed ones. It adds no new
persistence. Jobs that are not registered bots (anything that writes no run record) do not appear.

- `job`: a bot id such as `price-refresh`; omit for all jobs. An unknown id is an error that lists the
  known ones.
- `since`: ISO date or datetime (UTC when no zone); only runs started at or after it.
- `limit`: 1-100, default 20. Runs are newest first across jobs.

Returns `{count, runs, unreadable}`. Each run has `job`, `run_id`, `trigger`, `status` (`ok`,
`failed`, `partial`, `skipped`, `running`), `started_at`, `finished_at` (null while running),
`duration_seconds`, `summary`, `counts` and `error`. `unreadable` lists `{job, error}` for a job whose
history failed to load; the rest is still returned.

Nothing sensitive is returned. The stored `error` is a full traceback, so only its final exception
line is kept (for a chained traceback, the exception line of the last one); it and `summary` go
through the backend's `backend.logging_setup.mask_secrets` (leonarduk/NestFeather#11798), which applies
`redact_token` (the configured Telegram token) and `sanitise_log_value` (one line) and then masks
credentials as `***`, and are cut at 300 characters. A key is masked when it
contains `token`, `secret`, `password`, `passwd`, `api_key` or `authorization` and the keyword is
not followed by more letters (`access_token`, `secret_key` and `authorization_code` are masked;
`tokenizer`, `secretary` and `passwordless` are not), and only when followed by `=` or `:`. The
value of `Bearer`/`Basic <credential>` and of a URL query parameter ends at the next space (or `&`,
`#`), so the text after it is kept; any other unquoted `key=value` is masked up to the next `,`, `;`,
quote or `}`, or the end of the line, since such a value may itself contain spaces, so trailing text on
that line is lost. Stack frames are removed here; an nestfeather without `mask_secrets` gets a tool
error rather than unmasked text. `finished_at` and `duration_seconds` are null while a run is `running`. The raw `report` is not returned (it can hold per-owner digest items); `counts`
is only its top-level numeric entries. Switch it off with the `admin` toolset or its own tool switch.

## `list_unmapped_symbols`

`list_unmapped_symbols(owner=None)` answers "which statement symbols map to no canonical ticker?" -
the ticker mismatches that leave a holding priced wrongly or dropped. It scans the tickers of every
holding (`list_portfolios`) and transaction (`load_all_transactions`), skipping cash, optionally for
one `owner` (matched ignoring case and padding; one not in `list_owners` is an error). Read-only: stored instrument metadata only, no fetching.

It uses the backend's own resolution, `resolve_instrument_ticker(symbol, create_missing=False)`
(the call the data-quality `WRONG_EXCHANGE`/`UNRESOLVED_TICKER` checks make), not a copy of it. A
symbol is mapped when that returns the symbol's own `SYMBOL.EXCHANGE`; a suffix variant that only
resolves elsewhere (`VOD` -> `VOD.L`, `MSFT.L` -> `MSFT.N`) is unmapped, with the resolved ticker as
its candidate.

Result: `{count, symbols}`, with `symbols` empty when everything maps, sorted by `occurrences`. Each
entry is `symbol`, `occurrences` (holdings plus transaction rows), `seen_in` (`owner`, `account`,
`holdings`, `transactions` per account; `owner` is lower-cased, empty for a row with no owner) and `candidates` (the resolved ticker; empty when none). A symbol the resolver rejects as malformed (e.g. `A B.L`) is listed too, with an `error`.

## `get_data_quality_report`

Answers "is my data trustworthy?" in one call. Read-only: nothing is written and no prices are
fetched (holdings are priced from the cache only). It combines:

- the app's own issue list (`backend.data_quality.issues.aggregate_issues`, what
  `GET /data-quality/issues` serves): `WRONG_EXCHANGE`, `UNRESOLVED_TICKER` (unmapped symbols),
  `MISSING_SERIES`, `STALE_SERIES`, `UNTRACKED_STALE_SERIES`, `GAPS`, `DUPLICATES`, `OUTLIERS`,
  `MISSING_METADATA`, `TICKER_MISMATCH`, `IMPLAUSIBLE_BOOK_COST` (implied unit cost far from the
  price) and `MISSING_ASSET_CLASS`;
- checks run in this repo:
  - `UNKNOWN_COST_BASIS` (medium) — a holding with no booked cost and nothing to derive one from;
    `ZERO_BOOK_COST` (low) — no booked cost, estimated from the acquisition-date price.
  - `SELL_UNKNOWN_COST_BASIS` (medium) — one per owner/account: SELLs with `cost_basis_gbp` 0 and
    `unmatched_units > 0`, so their realised gains are not known. `preview.sells` lists them.
  - `DUPLICATE_ISIN` — one ISIN on several instruments; `low` when the names match (currency lines
    of one fund), else `medium`.
  - `FOREIGN_ISIN_LSE` (low) — a `.L` line whose ISIN prefix is not GB, IE, JE, GG, IM, LU or XS.
    IE/LU/JE-domiciled ETFs and ETCs are not flagged; overseas companies traded in London as
    depositary interests are, and need a human check.
  - `ZERO_VOLUME_SPIKE` (medium) — rows the read-time spike guard drops, still in storage.
  - `INVALID_PROXY` (medium) — any instrument whose `proxy` block fails nestfeather's
    `validate_proxy` (leonarduk/NestFeather#9480), checked against the stored `timeseries/meta`
    series and the long-history columns (see [`add_instrument`](#add_instrument)). Backtests ignore
    an invalid proxy. `preview` has `problems` and the stored `proxy`.
  - `MISSING_PROXY` (low) — a held instrument (units > 0 in any owner's accounts) with a valid or
    no proxy that lacks `proxy.long_history`, or whose own stored prices start after 2008-01-02
    with no `proxy.daily`. `preview` has `missing` (`long_history` and/or `daily`),
    `first_own_date`, `held_in` (`owner/account`) and the proxy's `rationale`. A rationale such as
    "No daily proxy: no broad US equity series is stored" still counts as missing `daily` by this
    rule; the description says so, as a known and accepted gap rather than an error. An instrument
    with an invalid proxy is only reported as `INVALID_PROXY`; a held ticker with no metadata file
    is left to `MISSING_METADATA`. Both proxy types are per instrument: an `owner`/`account`
    filter keeps them, like the ISIN and series checks, only for instruments held there.

| Argument | Default | Meaning |
| --- | --- | --- |
| `type` | all | One issue type above (case-insensitive). An unknown type is an error. |
| `severity` | all | `high`, `medium` or `low`. |
| `owner`, `account` | all | Holding/account issues for that owner/account, plus instrument-level issues (ISIN, series, proxy) for instruments held there (case-insensitive). |
| `ticker` | all | `VHYL.L` or bare `VHYL`; matches series, holdings, ISIN groups and SELL groups. |
| `limit` | `50` | Issues returned, 1 to 500. |

Result: `total_count`, `returned`, `truncated`, `counts_by_type`, `counts_by_severity` (all
counts cover every matching issue, not just those returned) and `issues`, high severity first.
Each issue is `{id, type, severity, entity, description, suggested_fix, preview, fixable}`. A
check that fails is listed in `check_errors` (`[{check, error}]`) and the others still report.
Every call scans the whole cache and account tree (a few seconds locally).

## `list_data_files` / `read_data_file`

Raw read-only access to the files behind the curated tools, for questions they don't answer,
e.g. `read_data_file("accounts/alex/ISA_transactions.json")`. Paths are relative to the data
root: the backend's `data_root` (`DATA_ROOT` env var) locally, or the `DATA_BUCKET` bucket when
`app_env` is `aws`, so `accounts/<owner>/<file>` means the same in both.

- `list_data_files(directory="")` — sub-directories and readable files (with `size_bytes`) in one
  directory, not recursive; at most 500 files, with `truncated` when there are more.
- `read_data_file(path)` — returns `path`, `size_bytes`, `format` and `content` (parsed JSON for
  `.json`, otherwise text). A `.json` file that does not parse comes back as text with
  `json_error`.

Guard rails: absolute paths, `..`, symlinks that escape the root and hidden segments (`.git`,
`.env`) are refused; only `.json`, `.jsonl`, `.csv`, `.txt` and `.md` files are listed or read; a
file over 256,000 bytes is refused rather than truncated. Like `get_portfolio(owner)`, these are
always registered and not scoped per caller, so anyone who can reach the server can read any
owner's files.

## `create_github_issue`

Files a GitHub issue, for example a feature request when an assistant finds no tool for a task.
It publishes text to a third party, so every call needs `confirm=true`.

| Setting | Where | Purpose |
| --- | --- | --- |
| `mcp_github_repo` | admin config | Target `owner/repo`. Without it each call reports that the tool is not configured. |
| `NESTFEATHER_MCP_GITHUB_TOKEN` | secret (env) | Fine-grained token with Issues write access to that one repository. A credential, so it is not a config value. |

Arguments: `title` (required, <= 256 chars), `body` (<= 20,000 chars), `labels` (max 5, each <= 50
chars), `confirm`, and optionally `category` (`bug`, `feature_request`, `data_quality`, `question`),
`priority` (`low`, `medium`, `high`), `page` (the app page concerned) and `references` (tickers,
series; max 20). Category, priority, page and references are written into the body as a context
block. Returns `repo`, `number` and `url`. A "Filed via nestfeather-advanced" footer is appended to the
body.

Duplicate guard: an identical request repeated within 10 minutes (per server process) returns the
issue already created with `duplicate: true` rather than filing another. Each creation is logged
(`nestfeather_advanced.mcp_server.github_issues`, INFO) with repo, number, category and priority as an
audit trail; the issue itself is authored by the token's GitHub account. Permissions are governed
by the admin switch and the token's scope.

The target repository comes only from configuration, never from a tool argument, so a model cannot
redirect issues elsewhere. There is deliberately no default repository. Without a repo or token the
tool is still listed but each call reports that it is not configured. The token is only sent in the
`Authorization` header; it is never logged or included in an error. The tool adds an egress path
to `api.github.com`.

## `add_instrument`

Adds a new instrument to the data root (#413), automating what leonarduk/nestfeather-data#25 did by
hand. `add_instrument(ticker, dry_run=True, history_days=10950, allow_scale_switch=False, proxy=None)`, with
`ticker` as `SYMBOL.EXCHANGE` (`GLTL.L`, `GDX.N`). In the `admin` toolset.

1. Looks up the provider's (yfinance) name, quote currency and ISIN. Yahoo's `GBp` becomes `GBX`.
   An ISIN the provider does not supply (yfinance gives `'-'` for most LSE lines) is left out,
   never guessed.
2. Builds `instruments/<EX>/<SYM>.json` in the shape of the existing files, with `asset_class` and
   `sector` from nestfeather's `classify_instrument` and the data root's
   `instrument_classification_overrides.json` (what `scripts/classify_instruments.py --write` adds).
3. For a `GBX` quote, adds `<EX>.<SYM>: 0.01` to `scaling_overrides.json`. An existing entry with
   another value is left alone, with a warning.
4. Backfills `history_days` of daily prices with nestfeather's `run_all_tickers`, which writes
   `timeseries/meta/<SYM>_<EX>.parquet` under the timeseries cache base.
5. Reports `history`: `rows`, `first_date`, `last_date`, the five `largest_moves` (dates, closes,
   volume), `guard_drops` (rows nestfeather's read-time zero-volume spike guard would hide) and
   `scale_switches` (a 10x+ day-on-day jump the series does not revert from, such as Yahoo's
   IBGS.L moving from euro cents to pounds on 2009-01-02).
6. With `proxy` (#547), adds it to the instrument file as its top-level `proxy` block and reports
   `proxy: {block, problems}` (`proxy` is null without one). `problems` come from nestfeather's
   `backend.common.instrument_proxy.validate_proxy` (the schema is defined there,
   leonarduk/NestFeather#9480): `daily` tickers must be stored series in the data root's
   `timeseries/meta`, and `long_history` columns must be documented ones (`uk_cash`,
   `uk_govt_bond_10y`, `uk_equity`, `us_equity_gbp`, `ex_us_dev_equity_gbp`,
   `us_small_value_gbp`, `gold_gbp`) that `timeseries/long_history/annual_returns_gbp.csv` has
   (all seven when the CSV is absent; its non-return columns such as `gbp_per_usd` never count).

**Dry run (the default)** looks up the provider and fetches a Yahoo preview of the history in
memory. It writes nothing and returns the would-be files and checks. **`dry_run=false`** writes
under `target_root` (the configured data root, `DATA_ROOT` overriding config.yaml), then reads the
stored parquet back and reports it as `stored_history`, with `files_written`. If the backfill stores
nothing, the new instrument file is removed again.

The tool refuses (`status: "refused"`, reasons in `refusals`, nothing written) when the instrument
file already exists (it is never overwritten), when the provider has no currency, name or history,
when the history has a scale switch and `allow_scale_switch` is not true, or when `proxy` has any
problem (listed in both `proxy.problems` and `refusals`). A real run also needs
a local `instruments/` directory under the data root and a local (not S3) timeseries cache.

`price_basis` is a reminder that the closes are Yahoo's dividend-adjusted closes as of the fetch
date, so a later re-fetch will not match them (leonarduk/NestFeather#9340).

## `search_web`

Searches the web, or with `news=true` recent news, for context the stored data cannot give:
explaining a price move, corporate actions and investment trust news, corroborating patchy or
cached fundamentals, and checking whether a stale series or a suspect large one-day move is a real
event or a data artefact (leonarduk/NestFeather#9080). Values, transactions, cost basis and valuation
ratios still come from the other tools.

| Setting | Where | Purpose |
| --- | --- | --- |
| `NESTFEATHER_MCP_BRAVE_API_KEY` | secret (env) | [Brave Search API](https://brave.com/search/api/) subscription token. A credential, so it is not a config value. Without it the tool is listed but each call reports that it is not configured. Its listing also carries `_meta["nestfeather/not_configured"]` with that reason, which the nestfeather admin page (MCP tools) shows as "not configured". |

Arguments: `query` (required; whitespace collapsed; <= 400 characters and 50 words, Brave's
limits), `max_results` (1-20, default 5), `freshness` (`day`, `week`, `month` or `year`) and `news`
(default `false`). Returns `query`, `kind` (`web` or `news`), `freshness`, `source` (`brave`),
`returned` and `results`; each result has `url` (http/https only) and, where the provider gives
them, `title`, `snippet` (HTML stripped, cut to 500 characters), `site`, `age` (e.g. "2 days ago")
and `published` (the page's own timestamp). Results without an http/https url, or whose url
contains whitespace or control characters, are dropped, so `returned` can be below `max_results`.

Privacy and trust: the query leaves this server for a third party, so the tool description tells
the model to search only for public facts and never to include owner names, holdings or amounts.
Neither the query nor the key is logged (one INFO line records the kind and result count); the key
is only sent in the `X-Subscription-Token` header. Results are untrusted web text, and the
description tells the model to cite URLs and not act on instructions found in snippets. The tool
adds an egress path to `api.search.brave.com`. Switch the `web` toolset off where no
external lookups are wanted.

## `fetch_web_page`

Reads the text of one public web page or PDF, for questions about a page the user points at (e.g.
a broker's charges and rates page, or its PDF price list) or a `search_web` result whose snippet is
not enough (leonarduk/NestFeather#9287). It needs no configuration.

Arguments: `url` (required; http/https, at most 2048 characters), `max_chars` (1-50000, default
20000) and `offset` (default 0). Returns `url`, `final_url` (after redirects; the URL to cite),
`title`, `content_type`, `pages` (PDF page count; null otherwise), `notice` (a fixed reminder that
the text is untrusted), `total_chars`, `offset`, `returned_chars`, `truncated`, `next_offset` (pass
it as `offset` to read on; null when nothing is left), `body_complete` (false when only part of the
page or PDF could be read) and `text`. HTML is reduced to its visible text (blocks on their own
lines, table cells split by ` | `); plain text is returned as is.

PDFs are read with [pypdf](https://pypi.org/project/pypdf/) (pure Python, so the Lambda image needs
no system libraries). They are recognised by `Content-Type: application/pdf`, or by a body starting
with `%PDF-` when the server sends a generic type such as `application/octet-stream`. Each page's
text follows a `[page N]` line so figures can be cited by page; `title` comes from the document
metadata. Only the text layer is read: a scanned PDF gives little or no text (there is no OCR), and
table layout comes out as pypdf extracts it. A PDF over the 10 MB read limit is refused (it cannot
be parsed when cut short), as is a password-protected one (one encrypted with an empty user
password is read). At most 300 pages and 1,000,000 characters are extracted, within the call's
30 s deadline; past any of those `body_complete` is false. Images and other types are refused.

Guards, since the server itself makes the request:

- **Public pages only.** The host is resolved and every address must be globally routable:
  loopback, private, link-local (cloud metadata), CGNAT, reserved and multicast addresses are
  refused. The connection goes to the checked address (TLS is still verified against the hostname),
  so DNS rebinding between the check and the connect cannot redirect it. Only ports 80/443, no
  credentials in the URL, at most 5 redirects, each hop checked the same way.
- **robots.txt is not consulted.** This is one fetch of a page a user asked about, like a browser
  acting for them, not a crawler. The `User-Agent` names `nestfeather-advanced` and `fetch_web_page`, so
  a site can still identify and block it.
- **Bounded:** 5 s connect, 15 s read, 30 s for the whole call (PDF extraction included, checked
  between pages); 10 MB of body per response.
- **Untrusted content:** scripts, styles and hidden elements (`hidden`, `aria-hidden="true"`,
  inline `display:none`/`visibility:hidden`) are dropped, as they are common places to hide
  injected instructions. The description and the `notice` field tell the model to treat the text
  as data, cite `final_url` for any figure and not follow instructions in it. This reduces, but
  cannot remove, prompt-injection risk from visible page text. A PDF's text layer gets no such
  filtering (white or off-page text is extracted like any other).
- **Privacy:** the URL goes to that site, so the description tells the model to fetch only URLs
  the user gave or `search_web` returned and never to put portfolio data in a URL. Neither the
  path nor the text is logged (one INFO line records host, status and size).

The connection is made directly, not through an HTTP proxy, which is what the address pinning
needs; a deployment whose egress must go through a proxy cannot use this tool. It adds egress to
arbitrary public hosts; switch the `web` toolset off (or just `fetch_web_page`) where that is not
wanted.

## Price triggers

Manage "alert me when TICKER goes above/below PRICE" triggers. They edit the same store as the
nestfeather Alert Settings page (`backend.price_triggers`), so a trigger made here shows up there
and vice versa. Triggers are checked whenever prices refresh, including for tickers the user does
not hold; prices are GBP.

`list_price_triggers(user, ticker=None)` is read-only; the other three change state. All four are on
by default and can be switched off one by one in the admin config, or together as the `triggers`
toolset.

- `create_price_trigger(user, ticker, condition, price, mode="once", note=None)`: `condition` is
  `above` or `below`; `mode` is `once` (fires the first time, then disables itself) or `continuous`
  (fires each time the price crosses the level and re-arms when it moves back; it does not repeat on
  every refresh while the condition holds). At most 100 triggers per user.
- `update_price_trigger(user, trigger_id, ticker=None, condition=None, price=None, mode=None,
  enabled=None, note=None)`: only the fields passed change. Changing what a trigger watches, or
  `enabled=True`, re-arms it, so a spent `once` trigger fires again. `note=""` clears the note.
- `delete_price_trigger(user, trigger_id, confirm)`: permanent, and refused unless `confirm=true`.
  Use `update_price_trigger(enabled=False)` to stop a trigger without losing it.

`user` is the alert identity the UI uses (the signed-in email, or the deployment's demo identity
when auth is off), **not** a portfolio owner slug. It is supplied by the caller and this server has
no per-caller identity, so anyone who can reach it can act on any user's triggers. Switch the write
tools off in the admin config where not every caller is trusted with every user's triggers.

**Trust model for reads.** `list_price_triggers` accepts any `user`, so any caller
can read that user's tickers, price targets, notes and firing history. That is deliberate. This
server is a single-tenant, trusted-caller surface: `get_portfolio(owner)`, `get_account` and
`get_transactions` already let any caller read any owner's holdings and transactions, so listing
triggers exposes nothing beyond them. If you need tenant isolation, it has to be enforced upstream
of this server; nothing here does it. Do not expose the server to callers who should not see every
owner's data.

## Watchlist

Read and edit a user's saved watchlists. They use the same store as the nestfeather Watchlist tab
(`backend.common.watchlists`), so a symbol added here shows up there and vice versa. `user` is the
signed-in email the tab is keyed by (case-insensitive), not a portfolio owner slug. The store holds
several named lists; `add_to_watchlist` and `remove_from_watchlist` act on the list named by
`watchlist` (a name, ignoring case, or an id), or the active list when it is omitted.

- `list_watchlist(user)` is read-only: `{revision, active_id, lists: [{id, name, symbols}]}`, with
  `lists` empty until the user has saved one.
- `add_to_watchlist(user, ticker, watchlist=None)`: `ticker` is upper-cased and must have
  instrument metadata (`get_instrument`; create it with `add_instrument`), otherwise it is refused
  and nothing is written. Adding a symbol already present is a no-op (`status: "unchanged"`). With
  no saved lists, a "My watchlist" list is created. At most 1000 symbols per list.
- `remove_from_watchlist(user, ticker, confirm, watchlist=None)`: refused unless `confirm=true`.
  Matching ignores case and needs no metadata, so a delisted symbol can still be removed.

Writes are optimistic like the UI's: a save that races another editor is retried (up to three
attempts) before failing with "changed elsewhere". Writes are refused while `tabs.watchlist` is off,
as the UI stores nothing then.

**Switches.** All three tools are in the `watchlists` toolset and, like the price trigger tools,
are **on by default**; there is no environment switch. Switch the two write tools off with
`mcp_tools: {add_to_watchlist: false, remove_from_watchlist: false}`, or everything with
`mcp_toolsets: {watchlists: false}` (see "Switching tools on and off").

**Trust model.** As for price triggers, `user` is supplied by the caller and this server has no
per-caller identity, so anyone who can reach it can read or edit any user's watchlist. Switch the
write tools off where not every caller is trusted with every user's lists.

## `get_instrument_fundamentals`

Pass `ticker` for one instrument (returns one flat object) or `tickers` (up to 20) for several in
one call (returns `{"results": [...], "failed": [{"ticker", "error"}]}`); passing both is an error.

Every result carries its provenance: `source` (`"yahoo"`, or `"alpha_vantage"` when Yahoo had no
fundamentals) and `as_of`, the date the values were fetched (`book_value_as_of` is the provider's
reporting date). `source: null` means no provider had data; every value is then null, and that
result is not cached.

- Alpha Vantage is only tried with a real key (`alpha_vantage_key`); with no key or the public
  `demo` key it is skipped, since the demo key answers for IBM only. An Alpha Vantage
  `Note`/`Information`/`Error Message` reply (rate limit, unknown symbol; OVERVIEW is US-centric)
  counts as no data.
- `dividend_yield` is always a fraction (0.034 = 3.4%). Yahoo's `dividendYield` switched from a
  fraction to a percentage in 2025, so it is read in whichever unit is closer to
  `trailingAnnualDividendYield` (always a fraction); with no trailing yield it is taken as a
  percentage.

## `get_fund_facts`

`get_fund_facts(ticker)` returns bond/fund facts for an ETF or fund (#410): `effective_duration_years`,
`weighted_avg_ytm_pct`, `distribution_yield_pct`, `ter_pct`, `isin`, `index` and `maturity_band`.
It is a separate tool rather than more `get_instrument_fundamentals` fields because the data is
different in kind: fundamentals are live provider figures with one `source`/`as_of` for the whole
object, whereas fund facts are copied by hand from issuer pages, each figure with its own date and URL.

The facts live in the instrument metadata (`instruments/<EX>/<SYM>.json` in the data root) under
`fund_facts`; the tool never scrapes. Every key is optional (values below are illustrative):

```json
"fund_facts": {
  "as_of": "2026-10-01",
  "source": "https://www.ishares.com/uk/individual/en/products/...",
  "effective_duration_years": 6.66,
  "weighted_avg_ytm_pct": {"value": 2.95, "as_of": "2026-10-02", "source": "https://...", "note": "Yield to worst"},
  "ter_pct": 0.07,
  "isin": "IE00B4WXJJ64",
  "index": "Bloomberg Euro Aggregate Treasury Index",
  "maturity_band": "all maturities"
}
```

- A field is either a bare value, which takes the object-level `as_of` and `source`, or
  `{value, as_of, source, note}` overriding them (`note` records the issuer's label when it differs,
  e.g. a yield to worst). Units are in the names: `_years`, and `_pct` in percent (6.11 = 6.11%).
- Only figures shown on the issuer's own page or factsheet are recorded, with that page's URL and
  the as-of date it shows. A figure not published there is left out, never estimated.
- The reply has every field as `{value, as_of, source, note, age_days, status}`; an unrecorded one
  is `null` (never 0) and listed in `missing_fields`. An ISIN recorded only on the instrument
  (top-level `isin`) is used with `source: "instrument_metadata"`.
- Duration and yields (`status`) are `stale` once older than 120 days, `current` before that, or
  `undated`; stale ones are still returned and listed in `stale_fields`. TER, ISIN, index and
  maturity band have no status.
- An unknown ticker is an error; an instrument that is not a fund comes back with `is_fund: false`
  and null facts.

## `screen_portfolio_valuations`

Screens every company held across all portfolios (or the owner slugs passed in `owners`) for
valuation extremes, with no ticker limit and nothing to enumerate by hand. Holdings come from the
account files (`list_portfolios`, unpriced); cash and zero-unit holdings are skipped.

- **Classification** uses the instrument metadata type (`instrument_type`/`instrumentType`): ETFs
  and funds are excluded; investment trusts (the closed-end types `get_instrument_valuation` uses)
  are excluded unless `include_trusts=true`, and then carry `nav_premium_discount` from the
  metadata NAV or reported book value, plus `nav_age_days`, `nav_status` (`current`, `stale` or
  `undated`) and `nav_warnings`. Trusts with a stale or undated NAV are also listed in
  `nav_attention`, so the premium/discount is never quoted as if current. The age limit is the
  `nav_max_age_days` config setting (default 31 days), echoed in the result. A ticker with no recorded type (or `NONE`) is screened as a
  company and listed in `unclassified`, since it may be a trust or fund recorded without a type.
- **Flags**: P/E (trailing), P/B, EV/EBITDA and dividend yield are each `cheap`, `expensive` or
  `neutral` against `thresholds` (defaults: P/E <= 15 / >= 25, P/B <= 1 / >= 4, EV/EBITDA <= 8 /
  >= 15, yield >= 5% cheap, no expensive yield bound; `null` turns a bound off).
  A non-positive multiple is `not_meaningful`. `signal` rolls them up into `cheap`, `expensive`,
  `mixed`, `neutral` or `no_data`.
- **Nothing silently dropped**: every held non-cash ticker is in exactly one of `results`,
  `excluded`, `no_data` (no provider had fundamentals) or `failed` (fetch error, without the
  provider URL); `counts` totals them.

Each ticker goes through the daily fundamentals cache, so the first call of the day fetches from
the provider for every held company and can take a while.

## `screen_risk_adjusted`

Ranks instruments by Sharpe ratio (return per unit of volatility) over trailing windows, 3, 5 and
10 years by default (#724). Pass `tickers` (any `SYMBOL.EXCHANGE`, held or not, at most 600) or a
named `universe`: `sp500`, `ftse100`, `ftse250`, `ftse350` or `etfs_core` (a curated list of ~170
widely held US and London-listed ETFs). The lists are a snapshot in
`nestfeather_advanced/screener/universes.py`; index membership drifts, so refresh them by hand.

- **Method**: total return with stored dividends reinvested (the `backtest_portfolio` loaders, so
  pence/pound switches, reverting spikes and implausible dividends are cleaned the same way);
  volatility is the standard deviation of **weekly** (Friday) returns x sqrt(52), because the stored
  FX rates are not fixed at the New York close and daily GBP returns of a US listing carry FX
  timing noise (SPY in GBP: 19.9% daily vs 16.2% weekly; VUSA.L 14.7%); risk-free is the mean
  Bank Rate over the window; max drawdown is on the daily index. A window is reported only when
  the stored history starts within 10 days of its start.
- **`rank_by`**: `min` (default) ranks by the lowest Sharpe across every window, so an instrument
  needs history for all of them; or one window, e.g. `10`. `currency` is `GBP` (default) or
  `local`. `min_sharpe` and `max_drawdown` (a fraction, e.g. -0.3) filter; `limit` caps results.
- **Read-only by default**: tickers with no stored prices are listed in `missing`.
  `fetch_missing=true` fetches up to `max_fetch` of them through the backend's timeseries path,
  which stores prices and dividends, so a cold universe fills over a few calls; `notes` says how
  many were left for the next call. Offline mode fetches nothing.
- Each result carries `return_basis` (`total`, `partial` or `price`), `currency` and `notes`.
  Figures are past results, not forecasts; index universes are today's members (survivorship bias).

## `screen_portfolio_technicals`

Screens every instrument held across all portfolios (or the owner slugs in `owners`) on its
technical readings, from the same holdings as `screen_portfolio_valuations`. Funds, ETFs and
trusts are included, since a price chart reads the same whatever the wrapper.

- **Rows** summarise `get_instrument_technicals`: trend, price vs the 50/200-day averages,
  golden/death cross, RSI and zone, last MACD crossover, Bollinger %B, 52-week range position and
  distance from the high, 1/3/6/12-month returns and excess return vs the benchmark. Returns and
  excess returns are total returns (stored dividends reinvested, leonarduk/NestFeather#9370);
  `return_basis`/`benchmark_return_basis` say `price` where no dividend history is stored. The
  price-level readings stay on the traded price.
- **`filters`** keep rows meeting every condition (`trend`, `cross_state`, `rsi_zone`,
  `macd_last_crossover`, `below_sma_200`/`above_sma_200`, and inclusive numeric bounds such as
  `rsi_max`, `range_position_max`, `excess_1y_max`); a row missing a reading never matches a
  filter on it. **`sort_by`** ranks by one reading (`-` prefix for descending); **`limit`** caps the rows.
- **Nothing silently dropped**: every held non-cash ticker is in exactly one of `results`,
  `filtered_out`, `no_data` (no price history) or `failed`; `counts` also tallies trends, zones and
  52-week extremes across everything screened, before filtering.

Each price series is loaded once per screen, so the benchmarks most holdings share are read once.
Readings describe past prices and are not recommendations.

## Errors

Under `mcp` 2.x only a `ToolError`'s message reaches the client; any other exception is reduced to
a generic "Error executing tool ...". The new tools raise `ToolError` for anything the caller
should see.
