<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/janus-wordmark-dark.svg">
    <img src="docs/images/janus-wordmark.svg" alt="Janus" width="420">
  </picture>
</p>

<p align="center">
  <b>Look back to reason forward.</b><br>
  A market agent with memory and foresight: it remembers what you believed, and
  turns that memory into calibrated probabilities about what comes next.
</p>

<p align="center">
  <a href="https://github.com/HugoXK/janus/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/HugoXK/janus/actions/workflows/ci.yml/badge.svg?branch=main"></a>
  <img alt="Python" src="https://img.shields.io/badge/python-%E2%89%A53.11-3776AB?logo=python&logoColor=white">
  <img alt="DSH" src="https://img.shields.io/badge/DSH-plugin-3B5BFD">
  <img alt="MCP" src="https://img.shields.io/badge/MCP-server-6366f1">
  <a href="LICENSE"><img alt="License" src="https://img.shields.io/badge/license-Apache_2.0-green"></a>
  <img alt="Status" src="https://img.shields.io/badge/status-0.4.0%20research-blue">
</p>

<p align="center">English | <a href="README.zh.md">中文</a></p>

---

> **Status:** `v0.4.0` research release. The point-in-time store (SQLite and
> PostgreSQL), indicator engine, prediction ledger, calibration service,
> scenario and quantile forecasts, review/counterfactual loop, paper portfolio,
> DSH plugin, web console, 48-tool MCP server, point-in-time retrieval index,
> and 9 source adapters are in place. Not in place: a published real-market
> result, hosted tenancy, and a public leaderboard. This is research tooling:
> not investment advice, and it does not execute trades.

Janus is a market agent with two faces. **Memory** records what you believed,
what you knew, and how it turned out. **Foresight** turns that record into
calibrated probabilities about what comes next.

Most market tools either drown you in data or sell you a prediction. Janus keeps
the evidence, remembers the reasoning, and tells you when you were wrong. It is
local-first, point-in-time, and built to be audited.

## Table of contents

- [Why Janus](#why-janus)
- [What it is](#what-it-is)
- [What it is not](#what-it-is-not)
- [What is shipped today](#what-is-shipped-today)
- [Feature status](#feature-status)
- [How it works](#how-it-works)
- [Architecture](#architecture)
- [Quick start](#quick-start)
- [Environment variables](#environment-variables)
- [The web console](#the-web-console)
- [Demo](#demo)
- [Command-line quickstart](#command-line-quickstart)
- [Data sources](#data-sources)
- [Repository layout](#repository-layout)
- [Roadmap](#roadmap)
- [Evaluation](#evaluation)
- [Security and privacy](#security-and-privacy)
- [FAQ](#faq)
- [Releases](#releases)
- [Contributing](#contributing)
- [License](#license)
- [Built with](#built-with)

## Why Janus

The market is noisy, adversarial, and non-stationary. That makes it a good place
to test a memory-and-foresight system:

- every claim has a timestamp;
- every forecast has an outcome;
- every outcome can be scored;
- every regime change punishes a stale memory.

Most open finance agents optimize for a trading decision. Janus optimizes for the
loop that makes decisions better over time:

```
Observe → Analyze → Predict → Decide (paper) → Review → Calibrate → Improve
   ↑                                                                    │
   └──────────────────── memory / provenance ──────────────────────────┘
```

The name comes from the Roman god of gates, transitions, beginnings, and
endings. **January** is named after him. Markets are full of thresholds. Janus
stands at the threshold with two faces: one remembers, one reasons forward.

The two faces are not duplicity. They are the two disciplines of the product:
**Memory** and **Foresight**. The name is an instrument, not an oracle.

See [docs/adr/0001-name.md](docs/adr/0001-name.md) for the full naming decision
and [docs/BRAND.md](docs/BRAND.md) for the copy and visual system.

## What it is

- A **personal, point-in-time market memory**: observations, theses, forecasts,
  and outcomes with provenance.
- A **probabilistic forecast ledger** with calibration, not a price oracle.
- An **analysis engine** for market, sector, and stock features.
- A **DSH plugin** and an **MCP server** over a Python core.
- **Local-first, free-data by default, model-agnostic.**

## What it is not

- Not a stock picker or a trading bot.
- Not a broker integration; it does not execute trades.
- Not a promise of returns.
- Not a full Bloomberg terminal.
- Not a hindsight machine: every forecast is written before its outcome.
- Not investment advice.

## What is shipped today

No performance claims yet. The release proves the invariants:

| Invariant | Where |
| --- | --- |
| Domain contracts and JSON Schema are frozen | `schemas/janus.schema.json`, `tests/test_contracts.py` |
| Schema migrations are deterministic and idempotent | `tests/test_migrations.py`, `janus migrate` |
| Audit chain detects rewritten rows and deduplicates appends; pre-migration rows are backfilled | `tests/test_audit_chain.py`, `tests/test_audit_backfill.py`, `janus audit verify`, `janus audit backfill` |
| Config precedence and doctor are tested | `tests/test_config.py`, `janus config doctor` |
| Future observations never enter an as-of view | `tests/test_asof.py` |
| Published and observed query modes, snapshots, pagination | `tests/test_asof.py` |
| As-of properties hold under generated inputs | `tests/test_asof_hypothesis.py` |
| Tiingo maps adjusted prices and re-ingestion is idempotent | `tests/test_tiingo.py` |
| Every shipped adapter is reachable through `janus ingest` and the scheduler | `tests/test_ingest_cli.py` |
| Stored prices materialise the market, sector and stock panels point-in-time | `tests/test_features_from_store.py` |
| Entity graph resolves ticker/CIK/names and is exposed via CLI + MCP | `tests/test_entities.py` |
| Security master and universe membership are point-in-time | `tests/test_security_master.py` |
| Corporate actions drive an explicit, replayable price adjustment | `tests/test_corporate_actions.py` |
| Citations resolve to exact source spans, not summaries | `tests/test_source_spans.py` |
| Provenance trace and as-of search | `tests/test_provenance.py` |
| yfinance maps adjusted close | `tests/test_yfinance.py` |
| FRED latest and ALFRED vintage | `tests/test_fred.py` |
| SEC restatement keeps the as-filed fact | `tests/test_sec_edgar.py` |
| Public copy has no return promises | `tests/test_copy.py` |
| Breadth, regime, and sector rotation are deterministic | `tests/test_breadth.py`, `tests/test_regime.py`, `tests/test_sector.py` |
| Features are point-in-time and hash-addressed | `tests/test_features.py` |
| Factor exposures are deterministic, as-of bounded, and hash-addressed | `tests/test_factors.py` |
| Earnings quality selects the vintage visible at `as_of` and flags restatements | `tests/test_earnings.py` |
| Source health scores observed runs and never fabricates a zero-run source | `tests/test_sources_health.py` |
| Liquidity/ADV, spread, impact and capacity are explicit as-of numbers | `tests/test_liquidity.py`, `janus liquidity` |
| Feature drift, coverage, and freshness gate a promotion verdict | `tests/test_drift.py` |
| Dashboard contracts validate | `tests/test_dashboards.py` |
| Baseline logistic model and model card | `tests/test_baseline_model.py` |
| Calibration service (Platt / isotonic) | `tests/test_calibration_service.py` |
| Conformal direction sets and intervals keep finite-sample coverage | `tests/test_conformal.py`, `janus conformal` |
| Time-decayed recalibration reports effective size and a drift alarm | `tests/test_online_calibration.py`, `janus calibration` |
| Forecast combination weights settled members and caps concentration | `tests/test_combination.py`, `janus forecast combine` |
| Settlement resolves direction and prevents double settlement | `tests/test_settlement.py` |
| Debrief attribution sums to one | `tests/test_debrief.py` |
| Thesis lifecycle transitions are cited, reversible, and tamper-evident | `tests/test_thesis_lifecycle.py` |
| Persona weighting changes evidence ranking | `tests/test_persona_weighting.py` |
| MCP service round-trip | `tests/test_mcp_service.py` |
| BeliefBench runner and baselines | `tests/test_beliefbench.py` |
| Temporal leakage suite catches future, restated, duplicate, and shuffled rows | `tests/test_leakage.py`, `janus eval leakage` |
| GDELT and RSS map to observations | `tests/test_gdelt.py`, `tests/test_rss.py` |
| Review/persona tools are exposed via CLI and MCP | `tests/test_review_interface.py` |
| Forecast/review CLI workflows are scriptable and tested | `tests/test_cli_forecast_review.py` |
| Counterfactual replay and persona tournaments are deterministic | `tests/test_counterfactual.py`, `tests/test_persona_tournament.py` |
| Blobs are content-addressed and GC keeps referenced payloads | `tests/test_blob.py` |
| Quantile/scenario tools are exposed through the MCP service | `tests/test_forecast_interface.py` |
| Quantiles, scenarios, and walk-forward costs/leaks are tested | `tests/test_quantiles.py`, `tests/test_scenarios.py`, `tests/test_backtest.py` |
| Brief/snapshot CLI commands are scriptable | `tests/test_cli_brief_snapshot.py` |
| Local API exposes request metrics and X-Request-ID | `tests/test_server.py` |
| Local JSON API publishes an OpenAPI contract | `tests/test_server.py` |
| DSH panels render one API payload with no build step | `dsh-plugin/src/panel-render.ts`, `dsh-plugin/test/panel-render.test.js` |
| Shared SQLite access is serialized across worker threads | `tests/test_store_threading.py` |
| Conflicting facts keep both sides and resolve by an audited policy | `tests/test_conflicts.py` |
| Fundamentals are as-filed, provenance-linked, and event flags cite ids | `tests/test_fundamentals.py` |
| Snapshot archives are tamper-evident and replay identical features | `tests/test_snapshot_archive.py` |
| Research bundles hash the snapshot, model, forecasts, and report | `tests/test_bundle.py`, `janus bundle verify` |
| Transcripts are point-in-time, speaker/section-queryable, and error on missing calls | `tests/test_transcripts.py` |
| Retention deletes only expired rows; redaction is deep and non-mutating | `tests/test_retention.py` |
| Research reports are deterministic, as-of bounded, and cite sources | `tests/test_report.py` |
| Retries, dead letters, replay, and contained store failures | `tests/test_scheduler.py` |
| Store integrity, backup verification, restore, stats, and vacuum are tested | `tests/test_maintenance.py` |
| Quality checks catch duplicate/future/stale data and are exposed via CLI + MCP | `tests/test_quality.py` |
| Predictions are immutable and settle once | `tests/test_ledger.py` |
| RSI stays bounded; MACD / Bollinger / OBV behave | `tests/test_indicators.py` |
| The offline loop runs without a paid API and matches a golden file | `tests/test_demo_golden.py` |
| The store contract runs on SQLite and PostgreSQL; an unconfigured DSN is a named skip | `tests/test_store_contract.py`, `tests/test_store_dialect.py`, `tests/test_postgres_ddl.py` |
| Rolling-window ingest and due-source polling are pinned at the CLI | `tests/test_ingest_window.py`, `tests/test_poll_run.py`, `janus sources poll-run` |
| A first run reports what the store holds instead of drawing a fixture | `tests/test_quickstart.py`, `tests/test_cli_doctor.py`, `tests/test_web_first_run.py` |
| Point-in-time FX resolves at or after publication; a missing pair is a typed refusal | `tests/test_fx_rates.py`, `janus fx` |
| Trading calendars answer venue days from as-of exception tables | `tests/test_calendar.py`, `janus calendar` |
| Vendor entitlement windows gate ingest and egress | `tests/test_entitlements.py`, `janus license` |
| Accruals and cash conversion are computed from as-filed fundamentals | `tests/test_fundamentals.py`, `core/janus/analysis/earnings.py` |
| Retrieval answers from a point-in-time index and cites exact spans | `tests/test_retrieval.py`, `janus retrieve` |
| The regime model is a point-in-time Gaussian HMM with a walk-forward card | `tests/test_regime_model.py`, `tests/test_regime_eval.py`, `janus regime` |
| NAV is reported in a chosen currency at as-of FX | `tests/test_portfolio_fx.py` |
| Every MCP tool declares its temporal contract; a read tool that cannot honour `as_of` fails the build | `tests/test_mcp_temporal_contract.py` |
| MCP callers get their own store; an unauthenticated call is a named, path-free refusal | `tests/test_mcp_tenancy.py`, `tests/test_mcp_unauthenticated.py` |
| Served MCP text is scrubbed and capped, and names the fields it truncated | `tests/test_mcp_text.py` |
| The MCP consensus-surprise tool returns the same document as the CLI | `tests/test_mcp_consensus_surprise.py` |
| Approvals are listed across caller stores and decided back into the owning store | `tests/test_team_approvals.py`, `tests/test_team_export.py` |
| Audit checkpoints are signed with Ed25519 and verify with a public key alone | `tests/test_audit_sign.py` |
| A published leaderboard carries a detached Ed25519 signature | `tests/test_leaderboard_sign.py` |
| The walk-forward real-data report is byte-reproducible over its committed fixture | `tests/test_real_report.py`, `scripts/real_report.py` |
| Persona evolution writes a new version only on a strict held-out improvement | `tests/test_persona_evolution.py`, `janus persona evolve` |
| Bounded read-only research plans verify and replay | `tests/test_agent_plan.py`, `janus agent plan` |
| The console pages its read views and states the visible range | `tests/test_web_pagination.py` |
| A belief alert is a status the ledger recorded, not a price move | `tests/test_web_desk_alerts.py` |
| The belief page shows the cited lifecycle log the store already keeps | `tests/test_web_lifecycle.py` |
| The weekly release planner allocates the next version offline | `tests/test_weekly_release.py`, `scripts/weekly_release.py` |
| The release manifest is deterministic, signed, and resolved from `uv.lock` | `tests/test_release_manifest.py`, `tests/test_release_asym.py`, `tests/test_sbom_lock.py` |
| Thesis, prediction and outcome fields are sealed at rest; rotation and retirement resume after an interruption | `tests/test_encryption_at_rest.py`, `janus keys` |

The demo shows 20 visible observations, excludes a future row, computes RSI,
records a prediction, settles it, computes Brier / ECE on a toy sample, and
matches a taste profile. The numbers are a smoke test, not a benchmark.

## Feature status

| Area | Now | Next |
| --- | --- | --- |
| **Memory** | Bitemporal store on SQLite or PostgreSQL, published/observed modes, snapshots, entity graph, provenance, audit chain with signed checkpoints, retention, field-level encryption with key rotation, point-in-time retrieval index, optional read-only near-duplicate detection | distributed/multi-writer store |
| **Foresight** | Prediction ledger, baseline logistic and GBDT quantile models, scenario trees, conformal intervals, calibration service, online drift, settlement, model registry, regime model card | Real-market validation, richer model zoo |
| **Analysis** | RSI/MACD/ATR/Bollinger/OBV, breadth, rule-based and HMM regime, sector RRG, fundamentals with accruals and cash conversion, factors, events, liquidity/capacity, VaR/CVaR and stress, covariance shrinkage, options, sentiment, transcripts, feature store, dashboard contracts | Change-point regime, deeper fundamental models |
| **Review** | Debrief, attribution, counterfactual replay, persona tournaments, held-out persona evolution, offline citation-required narrative debriefs | — |
| **Taste** | 10-question profile, master priors, persona-conditioned evidence ranking, AgentDescent proposer behind the held-out gate | — |
| **Interface** | CLI command surface (see `janus --help`), MCP server (48 tools), DSH plugin panels/commands/cron and installable PWA, no-build web console, team workspace with approvals, signed sharing, bounded read-only agent plans | Hosted/multi-user surface, deeper mobile polish |
| **Evaluation** | BeliefBench runner, FinanceBench/FinBen/StockBench/InvestorBench adapters, leakage fuzz, metrics, baselines, versioned packs, signed leaderboard, prices-only walk-forward report harness | Operator-published real-data report, public leaderboard |
| **Data** | Tiingo, yfinance (daily and intraday), AkShare, Tushare, BaoStock, SEC EDGAR, FRED / ALFRED, GDELT and GKG, RSS, scheduler with a poll plan, data quality, cache, blob store, trading calendars, point-in-time FX, per-source licence entitlements | Options/sentiment/transcript collectors |

## How it works

### Three timestamps

Every observation carries three times:

- `published_at` — when the world could have known it;
- `observed_at` — when Janus actually ingested it;
- `valid_from` / `valid_to` — the fact's own validity window.

An as-of query uses `published_at` and the validity window. Future rows may sit
in the same database; they are simply invisible to a historical view. This is
the difference between a backtest and a fantasy.

### The prediction ledger

A forecast is written before the outcome, with its probability, horizon, model
version, and a hash of the features used. There is no edit path for the forecast
itself. The only allowed mutation is attaching an outcome later. A prediction
that cannot be wrong cannot be calibrated.

### The calibration loop

After the outcome, Janus scores the forecast, attributes the result, and writes a
review. Over time the ledger answers questions a single backtest cannot:

- Is the model overconfident in high-volatility regimes?
- Does RSI help in ranges but hurt in trends?
- Which persona is well calibrated, and on what horizon?
- What did we believe before the evidence changed?

## Architecture

```
┌─────────────────────────────────────────────────────────┐
│                      DSH (TypeScript)                    │
│  UI: Market / Sector / Stock / Thesis / Calibration      │
│  Agent loop · cron · skill · installable PWA panels      │
└───────────────────────────┬─────────────────────────────┘
                            │ MCP
┌───────────────────────────▼─────────────────────────────┐
│                    Janus Core (Python)                   │
│  data → memory → analysis → forecast → review → persona  │
│  bitemporal store · entity graph · feature store         │
│  calibration · BeliefBench · CLI                         │
└───────────────────────────┬─────────────────────────────┘
                            │
        ┌───────────────────┼───────────────────┐
        ▼                   ▼                   ▼
   Shipped adapters    Offline by default   Optional narration
   Tiingo/yfinance     template narration   OpenAI-compatible
   SEC/FRED/GDELT      + local models       --provider-url
   China/HK sources    (no key needed)      (your own key)
```

**Why DSH as the shell.** The plugin model gives us panels, commands and cron
without rebuilding a UI. Approvals, sharing and scheduling live in the Python
core, so the shell can be replaced without losing them.

**Why Python as the core.** Data ingestion, indicators, filings, backtests, and
calibration live in the Python ecosystem. The core is usable without DSH: CLI
and MCP first.

**Why MCP as the contract.** The core should be reachable from Claude, ChatGPT,
OpenCode, Cursor, or a local script. DSH is the first shell, not the only one.

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) and
[docs/adr/0002-architecture.md](docs/adr/0002-architecture.md).

## Quick start

Requires Python 3.11+ and [uv](https://docs.astral.sh/uv/).

```bash
uv sync --locked --extra dev
uv run janus quickstart
uv run janus demo
uv run pytest
```

For the console with real stored data, add the optional data adapter and use
the one-command first run:

```bash
uv sync --locked --extra dev --extra data
uv run janus quickstart --serve --real
```

`--real` checks the source before writing anything, ingests the default US
universe, materializes `panel:market`, `panel:sector` and one vector per entity
from the rows it just stored. `--serve` starts the local API; with `--real` it
also opens the console, and `--open` opens the browser on its own and starts the
API too. `--skip-ingest` materializes rows that are already in the store;
`janus doctor` prints the store counts and which panels exist at a cut.

Or with make:

```bash
make install
make demo
make test
```

`make install` also installs the pre-push hook that refuses a direct push to
`main`; outside a git checkout it prints one line and continues.

To see the loop end to end — brief, forecast and settlement, calibration — run
the three case studies in [docs/EXAMPLES.md](docs/EXAMPLES.md).

Every number in [docs/TECHNICAL-REPORT.md](docs/TECHNICAL-REPORT.md) is
regenerated from the committed pack; `uv run python scripts/reproduce_report.py
--check` fails when the page and the code drift apart.

A plain `pip` fallback:

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -e ".[dev]"
janus demo
```

The demo is fully offline. It uses no API key and no network.

## Environment variables

The loader reads these variables; a CLI flag wins over the environment, which
wins over `config.toml`, and the default applies only when none is set.

| Variable | Setting | Default | Accepted shape |
| --- | --- | --- | --- |
| `JANUS_HOME` | data directory (`home`) | `~/.janus` | filesystem path; `~` is expanded |
| `JANUS_DB` | SQLite store (`db_path`) | `<home>/janus.db` | filesystem path; `~` is expanded |
| `JANUS_CONFIG` | config file | `<home>/config.toml` | filesystem path; `~` is expanded |
| `JANUS_TIMEZONE` | rendered timestamp zone (`timezone`) | `UTC` | IANA name such as `Asia/Shanghai`; an unknown name is refused |
| `JANUS_LOG_LEVEL` | log threshold (`log_level`) | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR` or `CRITICAL`; upper-cased |
| `JANUS_DSN` | Postgres DSN (`dsn`) | unset | `postgresql://…`, needs the `postgres` extra; unknown schemes are refused by name |

Other switches are read by the surface that owns them rather than by the
loader: `JANUS_API_TOKEN` and `--team-tokens` for the local API,
`JANUS_MCP_ISOLATION` and `JANUS_MCP_TOKEN(S)` for MCP callers,
`JANUS_MASTER_KEY` (or `JANUS_MASTER_KEY_FILE`) for encryption at rest, and
`JANUS_TRACES` / `JANUS_METRICS` for observability. Provider credentials are in
[Data sources](#data-sources); each switch is documented next to its surface in
[docs/MCP.md](docs/MCP.md), [docs/AUDIT-CHAIN.md](docs/AUDIT-CHAIN.md),
[docs/COLLABORATION.md](docs/COLLABORATION.md) and
[docs/OBSERVABILITY.md](docs/OBSERVABILITY.md).

## The web console

`core/janus/web/` ships a no-build console: plain HTML, CSS and JavaScript, no
CDN and no bundler. The server serves it next to the API:

```bash
uv run janus serve --port 8801
# open http://127.0.0.1:8801/
```

`janus serve` never starts the API open. With no credential configured it
generates a random token, prints it once on the startup line, and every `/api/*`
request without `Authorization: Bearer <token>` answers `401`. To choose the
token yourself, export `JANUS_API_TOKEN`; for scoped reviewer/team seats use
`--team-tokens <file>` and see [docs/COLLABORATION.md](docs/COLLABORATION.md)
for the workspace and the per-caller store layout. `/health`, `/metrics`,
`/openapi.json` and the static console stay reachable without the token, and the
`/metrics` per-path counter is
capped (extra paths fold into one overflow bucket) so it cannot be grown without
bound. Binding stays loopback-only: none of this makes the server safe to expose.

The design is one ledger read at one instant. The default **desk** answers the
scanning question: a KPI strip for regime, breadth, volatility, calibration and
coverage (each KPI opens the panel or page that explains it); a situation card
with index levels and regime probabilities; a sector rotation map (RS ratio
against RS momentum, bubbles sized by breadth) with a leader/laggard line and a
table of exact values; the reliability diagram; the watchlist; the latest stored
rows per entity; a data-health line that names the newest row and any stale
source; a **Belief alerts** card that lists the beliefs whose recorded status is
`weakened` or `strengthened` at this cut (weakened first, capped at eight, and it
says which slice of the list it drew); and the latest beliefs. The masthead
carries the `as of` time with day-step buttons and `Now`, and every card obeys
it. A shareable hash route pins what you were reading:
`#/desk`, `#/entities`, `#/entity/ACME`, `#/thesis/<id>`, `#/ledger`,
`#/panels/market`, `#/calibration`, with `?as_of=` attached to the hash. Old
`?view=&entity=` links still resolve. `Search` (`/` or `⌘K`) searches sections,
panels, entities and beliefs in one list, and per-view `document.title` keeps
tabs distinguishable.

The drill-downs are pages, not sidebars: **Entities** is a filterable coverage
index that unions every entity with an observation and every entity with a
visible belief; **Entity** is one record with a cited read-out rendered as market
state, a stored price path, a filterable timeline of observations and beliefs
that says which slice of the history it drew, the forecast book and a provenance
card; **Thesis** is one belief with its assumptions, catalysts, risks and
falsifiers, its recorded probabilities, a **Status history** card that reads the
cited, digest-linked transitions the store already keeps, and older/newer
navigation. **Ledger** adds a free-text filter and an entity filter over every
belief and opens each row in place. A list that can outgrow a screen pages
instead of scrolling: the coverage index draws 50 rows, the ledger 25, and a
panel's value list 60 points behind a `Show all N points` control, each with a
pager that states `x–y of N · page i/j` and restarts at page one when a filter,
search, entity or cut changes. Every chrome string carries both an English and a
Chinese reading:
choosing 中文 relabels the navigation, filters, buttons, empty states, aria
text, chart axes and dates, and the choice is remembered in `janus.locale`.
Dates are formatted deterministically for the chosen language (`7 Dec 2026`,
`2026年12月7日`), never by the browser's locale; tickers, source ids and belief
statements stay exactly as recorded. A masthead toggle switches between a light
and a dark reading of the same instrument; the choice persists in
`janus.theme`, and a boot script applies it before the first paint so a dark
reader never sees a light flash.

Panels draw from the same instant. A chart is gated on the masthead `as_of`; a
row dated after it is counted and dropped, never drawn, and a payload dated
before it is labelled with its own materialization time. Every point is also a
button: selecting one shows the source lines attached to it, or says plainly
that the payload carries no per-point evidence. A sector panel is a
cross-section, so it draws the rotation map and its exact-value table instead of
forcing eleven names into one bar lane. Calibration draws the reliability
diagram from settled forecasts only, so an empty bucket is absent rather than a
dot at zero. When a panel is not materialized, the desk shows an honest empty
state with the exact ingest and materialize commands, and offers the contract
fixture only behind an explicit "Preview sample" action; the fixture is always
labelled — in the banner and at the value it stands in for — and never presented
as stored data. The drawing code is pure
(`core/janus/web/chart.js` and `core/janus/web/chart-reliability.js`): no
clock, no random id, escaped payload text, and byte-identical output for the
same payload and instant.

It calls only the documented `/api/*` routes and is read-only. With the token
generated at startup, a same-origin deployment can inject the bearer token at
its proxy and the browser never sees it; a local instance instead asks for the
token once and keeps it in the tab, with an opt-in "remember on this device". The page sends a strict `default-src 'self'` policy, needs no network
beyond its own origin, is keyboard-navigable, respects `prefers-reduced-motion`,
and restacks for narrow viewports (its narrowest breakpoint is 520 px).

### Real data

The console never fetches on its own. The fastest path to a real desk is
`janus quickstart --serve --real`; the commands below are the same two steps
when you want to choose the source, window and symbols yourself:

```bash
# 1. Write observations. Tiingo needs TIINGO_API_KEY; omit --vintage for FRED.
janus ingest --source tiingo --entities SPY,QQQ,IWM,XLK,XLF \
  --start 2025-01-01 --end 2026-12-07

# 2. Materialise what the desk reads from those rows.
janus features materialize --from-store --entity-id panel:market \
  --as-of 2026-12-08T00:00:00+00:00 --universe SPY,QQQ,IWM
janus features materialize --from-store --entity-id panel:sector \
  --as-of 2026-12-08T00:00:00+00:00 --benchmark SPY \
  --sector XLK=Technology --sector XLF=Financials
janus features materialize --from-store --entity-id ACME \
  --as-of 2026-12-08T00:00:00+00:00 --benchmark SPY
```

`--from-store` sees only rows with `published_at <= --as-of`, so materialising
an earlier instant cannot borrow a later print. The same instant over the same
rows is idempotent (same hashes); a different vector at an existing instant is
a `conflict` until `--allow-revision`. Too little history is a typed refusal,
never a zeroed panel: the market vector needs 200 visible closes and each
sector symbol needs 84. With no `--sector`, the sector vector expects the 11
SPDR ETFs. `--index SYMBOL=LABEL` adds another ingested symbol's level under
the label you give it. Without a materialised vector the desk shows an empty
state with the command that writes it; the fixture is available only as an
explicit, labelled preview.

## Demo

```text
Janus demo
============================================================
as_of:                 2026-01-15T00:00:00+00:00
observations visible:  20 (future row excluded)
current RSI(14):       85.5
thesis:                ACME remains constructive while RSI stays above 50 and price...
prediction:            P(up over 1M) = 0.65
prediction settled:    True
brier score:           0.1175
expected calib. error: 0.3333
taste match:           Lynch (0.96)
============================================================
This demo is research tooling, not investment advice.
```

The numbers come from a toy sample. They demonstrate the mechanics, not skill.

## Command-line quickstart

```bash
janus brief AAPL --json
janus snapshot AAPL --as-of 2026-01-02T00:00:00+00:00 --out snap.json
janus consensus import snapshot.json
janus consensus show ACME --as-of 2026-02-02T00:00:00+00:00 --metric eps --json
```

`consensus` reads take `--mode published|observed` (`published` is the default).
See [docs/CONSENSUS.md](docs/CONSENSUS.md).

The six core loop groups (`thesis`, `forecast`, `review`, `persona`, `features`,
`beliefbench`), their `--json` shapes and their exit codes are in
[docs/CLI.md](docs/CLI.md). Run `janus --help` for the full surface: 47 command
groups and 20 top-level commands.

## Data sources

9 adapters ship and are reachable through `janus ingest --source`; 3 need
a credential and 6 need none. Free by default — respect every provider's
terms of service and do not redistribute licensed data.

| Need | Shipped sources | Credential | Notes |
| --- | --- | --- | --- |
| Prices, US | `tiingo`, `yfinance` | `TIINGO_API_KEY` for Tiingo | yfinance is unofficial and can break; `--interval` reads intraday bars |
| Prices, China / HK | `akshare`, `tushare`, `baostock` | `TUSHARE_TOKEN` for Tushare | AkShare and BaoStock need none; an HK ticker resolves its own market and currency |
| Fundamentals / filings | `sec_edgar` | `SEC_USER_AGENT` (optional) | SEC is authoritative; a restatement keeps the as-filed fact; an unset agent falls back to a default User-Agent |
| Macro | `fred` | `FRED_API_KEY` | `--vintage` reads the ALFRED point-in-time series |
| News / events | `gdelt`, `rss` | none | GDELT is noisy and ships a GKG adapter; RSS needs `--feed` and revalidates with conditional GET |

Paid providers are optional enhancements and are not adapters in this
repository. The loader also reads `NEWSAPI_API_KEY` and `MARKETAUX_API_KEY` so an
operator's key is recognised, but no shipped adapter consumes them.

Known traps: delayed or unofficial prices, restated fundamentals, survivorship
bias, corporate actions, publisher vs ingest time, duplicate news, ticker
changes. The store keeps enough metadata to handle them explicitly.

## Repository layout

```
core/janus/
  data/          adapter contracts, the 9 source adapters, scheduler, calendars, FX, licences
  memory/        models, SQLite and PostgreSQL backends, migrations, as-of helpers, audit chain
  retrieval/     point-in-time lexical index with exact citation spans
  analysis/      indicators, breadth, regime (rule-based and HMM), sector, fundamentals, liquidity
  forecast/      prediction ledger, calibration, baseline and quantile engines
  thesis/        thesis tracker and cited lifecycle transitions
  review/        debrief, attribution, counterfactual replay, case files
  persona/       profile vector, master priors, held-out evolution
  portfolio/     paper portfolio, allocator, VaR/CVaR, risk budget
  eval/          BeliefBench, packs, leaderboards, leakage, walk-forward report
  mcp/           MCP server, per-caller stores, tool registry, authorizer
  agent/         bounded read-only research plans
  share/         approval-first signed sharing
  brief/         scheduled brief, drift and quality jobs, narration
  dx/            checks that keep the documented contracts executable
  web/           no-build console served by `janus serve`
  cli.py         local CLI
  server.py      read-only local JSON API
  markets.py     venue registry: MIC, timezone, currency, ticker suffix
  demo.py        offline end-to-end demo
  (top level)    config, contracts, api schema, logging, metrics, status, team, release, telemetry

dsh-plugin/      DSH plugin (TypeScript): panels, commands, cron, installable PWA
docs/            architecture, data model, forecasting, brand, ADRs, backlog records
mkdocs.yml       documentation site: strict build, generated API reference
tests/           point-in-time, store-contract, console and ledger tests
examples/        offline demo entry point, case studies, calendar fixtures
schemas/         the frozen domain JSON Schema
config/          example brief and schedule configuration
deploy/          cron example for the weekly release
scripts/         release, SBOM, docs and check scripts
.github/         CI, review and merge gates, nightly, security and release workflows
uv.lock          the resolved dependency set every job installs
```

## Roadmap

The historical 50-issue plan lives in [docs/BACKLOG.md](docs/BACKLOG.md). The v0.4.0 release notes are in [CHANGELOG.md](CHANGELOG.md); the v0.1.0 plan remains in [docs/RELEASE_0.1.0.md](docs/RELEASE_0.1.0.md).

- [x] Repository scaffold
- [x] Domain contracts and JSON Schema
- [x] Schema migrations
- [x] Config loader and `janus config doctor`
- [x] Golden demo and property-based as-of tests
- [x] Point-in-time store and as-of queries
- [x] Published/observed query modes, snapshots, and pagination
- [x] Tiingo EOD adapter
- [x] yfinance fallback adapter
- [x] SEC EDGAR submissions and XBRL adapter
- [x] FRED / ALFRED vintage adapter
- [x] Entity graph and alias resolution
- [x] Provenance traversal API
- [x] Review gate, merge gate, and PR workflow
- [x] Secret scan and release workflows
- [x] GDELT event ingestion
- [x] RSS / IR ingestion
- [x] Ingestion scheduler and dead-letter queue
- [x] Data quality checks
- [x] Technical indicator engine
- [x] Breadth, regime, and sector rotation features
- [x] Point-in-time feature store
- [x] Market / sector / stock dashboard contracts
- [x] Prediction ledger and calibration primitives
- [x] Baseline direction model
- [x] Calibration service (Platt / isotonic)
- [x] Forecast settlement and outcome resolver
- [x] Debrief and attribution baseline
- [x] Persona-conditioned evidence weighting
- [x] Persona profile and master priors
- [x] Offline demo and tests
- [x] DSH UI wiring for market / sector / stock dashboards
- [x] Forecast engine and scenario trees
- [x] Thesis tracker and debrief baseline
- [x] Counterfactual replay
- [x] MCP server v1
- [x] DSH plugin panel and command descriptors
- [x] DSH UI wiring and cron
- [x] BeliefBench: lookahead-free evaluation
- [x] Evaluation metrics and baselines
- [x] V1.1: options / sentiment features
- [x] V1.1: AgentDescent persona evolution
- [x] V1.2: multi-market and China/HK adapters
- [x] V1.2: paper portfolio construction
- [x] V1.2: collaboration workspace and approvals
- [ ] V1.2: hosted tenancy
- [ ] Public leaderboard
- [ ] Operator-published real-data report

## Evaluation

Janus does not claim alpha. It claims that its forecasts can be checked.

**BeliefBench** is a lookahead-free harness:

- historical as-of scenarios with a resolution date;
- evidence grounding: every claim must cite a source span;
- point-in-time correctness: no future data, no restated facts;
- calibration: Brier, log loss, reliability, ECE;
- robustness: horizon and tag splits, with pack coverage counted per regime.

Baselines include random, always-up, and always-down; RSI-only and buy-and-hold
are planned. Packs are versioned, a holdout pack is pinned by digest and loads
only behind `--allow-holdout`, and a published leaderboard carries a detached
Ed25519 signature.

`scripts/real_report.py` runs a prices-only walk-forward report over five
deterministic arms (`always_up`, `always_down`, seeded `random`, `logistic`,
`gbdt`) with a holdout panel evaluated separately. The repository ships the
harness and a synthetic fixture; the operator supplies the panel, and its digest
travels with the report. See
[docs/REAL-DATA-RUNBOOK.md](docs/REAL-DATA-RUNBOOK.md). No performance number is
published without a walk-forward run, transaction costs, and a stated sample.

## Security and privacy

- Local-first by default; SQLite at `~/.janus/janus.db`, or the PostgreSQL DSN
  you name in `JANUS_DSN`.
- The local API refuses to serve without a credential: `janus serve` generates
  one (or takes `JANUS_API_TOKEN` / `--team-tokens`); the only unauthenticated
  path is the in-process `allow_unauthenticated=True` option, which is refused
  for non-loopback hosts and exists for loopback-only tests.
- An MCP caller without a valid token is refused with `token_invalid`; each
  caller writes to its own store, and every allowed read is audited.
- The audit chain is tamper-evident, its checkpoints can be signed with Ed25519,
  and `janus team audit` projects every caller store's trail into one export.
- No broker credentials, no order execution, no real money.
- No secrets in the repository; `.env`, keys, and local data are ignored.
- Data stays on your machine unless you explicitly export it.
- Janus is not investment advice. In China, securities investment advisory
  requires a license; Janus is positioned as personal research tooling, not a
  recommendation service.

## FAQ

**Is this financial advice?**
No. It is research tooling. It does not recommend buys or sells.

**Does it predict prices?**
No. It produces probabilities, scenarios, and regime estimates, and it scores
them afterward.

**Do I need paid APIs?**
No. The core loop is designed to run on free data and local models. Paid
providers are optional.

**Does it trade?**
No. There is no broker integration and no order path. `janus exec simulate`
replays fills, costs and capacity against recorded liquidity; it places nothing.

**Why the name Janus?**
Janus is the Roman god of gates and transitions; January is named after him. The
two faces are memory and foresight, not duplicity. See
[docs/adr/0001-name.md](docs/adr/0001-name.md).

**Why DSH?**
The plugin model gives us a UI, cron, and approvals without rebuilding a
platform. The Python core stays independent, so the shell can change.

**Can I use it with Claude, ChatGPT, or OpenCode?**
Yes, through the MCP server. DSH is the first shell, not the only one.

**How is this different from other open finance agents?**
Most optimize for a trading decision. Janus optimizes for a memory-and-calibration
loop: point-in-time evidence, an immutable forecast ledger, and a review that
changes the next forecast.

**What is the hardest technical part?**
Point-in-time correctness and calibration. The LLM is not the hard part.

**Is it production-ready?**
It is a `v0.4.0` research release: the invariants and gates are tested, the
walk-forward harness ships with a synthetic fixture, and no real-market
performance has been published. Use it to explore and to keep an auditable
research record, not to manage money.

## Releases

Version strings are checked across `pyproject.toml`, `core/janus/__init__.py`,
`dsh-plugin/package.json`, and `dsh-plugin/package-lock.json`.

```bash
python3 scripts/release.py --root .          # check
python3 scripts/release.py --bump 0.4.0      # dry-run
python3 scripts/release.py --bump 0.4.0 --write --message "..."  # apply
make release                                  # check + wheel/sdist + DSH tarball + SBOM + manifest
make release-image                            # local Docker image
```

The tag workflow rebuilds the Python distributions and the DSH plugin tarball,
resolves an SBOM from `uv.lock`, signs the manifest in a separate job that holds
the key, publishes to PyPI by trusted publishing, pushes a `linux/amd64` and
`linux/arm64` image to GHCR, and writes each artifact's sha256 into the release
notes.

`scripts/weekly_release.py` plans the next version from the published tags and
the cadence in [docs/releases/README.md](docs/releases/README.md): Friday 12:00
UTC with a 13:00 UTC catch-up, one release per ISO week, and a tag with no
release recorded in `docs/releases/abandoned.json` still consumes its number. It
is pure standard library and runs offline. `janus release manifest`,
`janus release sign-asym` and `janus release verify` build, sign and re-check a
`dist/` byte for byte; [docs/RELEASE.md](docs/RELEASE.md) documents the signature
an installer can verify.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). The short version:

- point-in-time or it didn't happen;
- LLMs reason, software computes;
- no advice, no execution, no return promises;
- free by default;
- small surfaces, tested invariants.

## License

Apache-2.0. See [LICENSE](LICENSE).

## Built with

- [DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness) for the
  plugin shell and agent loop.
- [MCP](https://modelcontextprotocol.io/) for the tool contract.
- Python, pandas, NumPy, SQLite.
- Ideas and patterns from the author's other work: FlyBot, bot-social,
  AgentDescent, and Fledge. Janus is an independent project and does not claim
  affiliation with them.
