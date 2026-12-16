# Productization roadmap (0.3.0)

**Status:** planning document for the 0.3.0 line. It describes what is shipped
at `v0.2.0`, what "industrial-grade" means for this product, and the order in
which the remaining work should land. It is not a promise of returns and it
does not add an execution path.

The positioning is unchanged: Janus is a local-first, point-in-time research
record with a calibration ledger. It is not a data terminal, a backtester, or a
trade-recommendation agent. The existing positioning memos are
[`2026-12-01-market-agent-memory.md`](competitive/2026-12-01-market-agent-memory.md)
and [`2026-12-07-research-console-ui.md`](competitive/2026-12-07-research-console-ui.md).

## What is shipped at 0.2.0

| Area | Shipped evidence |
| --- | --- |
| Data | Tiingo, yfinance, SEC EDGAR, FRED/ALFRED, GDELT, RSS; HTTP cache, scheduler, dead letters, quality checks, licence gate |
| Memory | Bitemporal store, published/observed modes, snapshots, entity graph, provenance, audit chain, retention, encrypted blobs |
| Analysis | Indicators, breadth, regime, sector RRG, fundamentals, factors, events, liquidity, options, sentiment, transcripts, feature store |
| Forecast | Prediction ledger, logistic and GBDT-quantile models, scenarios, conformal intervals, calibration (Platt/isotonic), online drift, settlement, model registry |
| Review | Debrief, attribution, counterfactual replay, persona tournaments |
| Portfolio | Paper ledger, Kelly sizing, drawdown risk budget, limits, rebalance plan; no broker and no execution |
| Interface | CLI command groups (see `janus --help`), 38 MCP tools, DSH plugin panels/commands/cron, no-build web console, approvals, signed sharing |
| Evaluation | BeliefBench runner, external benchmark adapters, leakage fuzz, metrics, baselines, leaderboard |
| Security/release | Threat model, MCP scopes/approvals/audit, encryption at rest, gitleaks, SBOM, manifest, HMAC signature |

## Readiness scorecard

Scores are judgements against the product definition, not vendor metrics. They
are intentionally conservative: a capability counts only when the code, tests,
and docs agree.

| Area | Score | Why not higher |
| --- | ---: | --- |
| Point-in-time memory | 4.5 | Near-duplicate detection is optional; single-writer SQLite; audit chain is not signed |
| Forecast and calibration | 4.0 | No real-market walk-forward result is published; calibration numbers are synthetic |
| Analysis | 4.0 | Regime is still a rule-based placeholder; fundamentals stop at SEC filings |
| Data ingestion | 3.0 | No China/HK adapters; options/sentiment/transcripts/consensus are import-only |
| Review and persona | 4.0 | Offline evolution has a held-out gate and versioned artifacts; the AgentDescent numeric proposer is a follow-up and debrief is metric-first, not narrative |
| Portfolio | 3.5 | No optimizer, costs, or tax lots; paper only by design |
| Interface | 4.0 | Console is read-only; one-command real first run (`janus quickstart --serve --real`) with an honest empty state and `janus doctor`; no hosted/multi-user UI |
| Evaluation | 3.0 | No public real-data result; holdout is a committed synthetic pack |
| Security and release | 4.0 | No lockfile, reproducible build, asymmetric signing, or required dependency audit |
| Documentation | 3.0 | Large surface, but release claims had drifted from the code before this pass |
| Agent/LLM layer | 1.5 | No runtime LLM integration; this is deliberate for determinism, but it is a UX gap |
| Multi-market/China | 2.1 | Market registry and calendars exist, with UTC session bounds and point-in-time FX exposed to Python; data adapters and entity mapping do not |
| Collaboration | 2.0 | Signed sharing and team auth exist; no sync, hosted identity, or shared workspace |

**Reading the score:** about 4.0/5 as auditable research infrastructure, about
2.7/5 as an AI market-agent product, and about 1.8/5 as a trading platform (a
non-goal). The gap between the first two numbers is the 0.3.0 work.

## 0.3.0 workstreams

### P0 — trust and first value (0–6 weeks)

#### P0-1 Documentation truth gate

- Make README, README.zh, BACKLOG, MCP, SECURITY, PORTFOLIO, CLI, and RELEASE
  restate only facts that the code supports.
- Add `tests/test_docs_consistency.py`: package version, roadmap parity between
  the two READMEs, MCP tool table versus `core/janus/mcp/tools/*.toml`,
  security tool count, portfolio MCP claim, backlog status duplication, and
  release example version.
- **Acceptance:** the consistency test and the existing docs tests pass; no
  release-facing page calls a shipped feature "planned".
- **Status:** implemented in this change.

#### P0-2 China/HK PIT adapters

- Add AkShare, Tushare (optional token), and BaoStock fallback adapters behind
  the existing licence gate.
- Map securities to XSHG/XSHE/XHKG; carry corporate actions, calendars, and FX.
- Fundamentals must carry `announced_at`/`published_at` and handle restatements.
- **Acceptance:** fixtures for one A-share, one HK, and one US symbol; as-of
  tests show no future filing; `janus license` refuses an unlicensed source;
  `docs/DATA_SOURCES.md` names every endpoint and term.
- **Risk:** scraping stability and terms of service. Prefer official or
  authorised endpoints and keep a fallback.

#### P0-3 Real-data BeliefBench

- Build 500–1,000 historical scenarios (US large caps, 2015–2024, 1M/3M
  horizons) with prices, fundamentals, and news cut at `as_of`.
- Run always-up, random, logistic, and GBDT arms with walk-forward windows,
  transaction costs, and confidence intervals.
- **Acceptance:** `janus eval beliefbench` reproduces the report; the holdout is
  untouched; leakage fuzz is green; `docs/TECHNICAL-REPORT.md` carries the real
  numbers and the stated sample limits.
- **Risk:** survivorship bias, restatement leakage, and data licensing. A
  result that loses to always-up is still a valid result and must be published.

#### P0-4 First-run ergonomics

- Add a single entry point that initialises the store, states the version and
  database path, and prints the shortest path to the console.
- Ship a runnable sample watchlist for US, HK, and A-share symbols.
- **Acceptance:** a clean machine reaches a panel in ten minutes by following
  the quickstart; the path is covered by a smoke test.
- **Risk:** scope creep into an installer. Keep the command a thin wrapper over
  existing store, ingest, and serve paths.

#### P0-5 Optional narration layer

- Add an opt-in, provider-agnostic narration command or MCP prompt that turns
  deterministic JSON into prose.
- Every claim must cite a source span; the layer is read-only and has no write
  tools; offline template fallback is the default.
- **Acceptance:** citation coverage on the committed FinanceBench mini set is
  at least 95%; prompt-injection tests pass; the core CLI and forecast paths do
  not import the provider SDK.
- **Risk:** sacrificing reproducibility. The model narrates; it never computes,
  ranks, or writes.

### P1 — depth and collaboration (6–12 weeks)

| Workstream | Scope | Acceptance |
| --- | --- | --- |
| Portfolio optimizer | Risk parity and constrained mean-variance; turnover, costs, tax lots; still paper-only | Reproducible weights; constraint tests; comparison against the current Kelly budget |
| Multi-market end-to-end | HK/A-share prices, fundamentals, actions and calendars; point-in-time FX is shipped (`janus fx`) | A cross-market book replays at `as_of`; entity mapping tests |
| Collaboration | Team tenancy, approval UI, signed share bundles | Two callers with separate approval; audit trail survives export |
| Observability | OpenTelemetry, `/metrics`, freshness SLOs, scheduler dashboard | p95 latency and staleness alerts are visible |
| Release engineering | `uv.lock`, reproducible builds, cosign/Sigstore, SBOM, required dependency audit | Rebuild verifies; signature verifies; audit blocks a merge |
| Model upgrades | HMM/change-point regime, proper cross-validation, regime-sliced calibration | Out-of-sample improvement over baseline with intervals |

### P2 — ecosystem and scale (12–24 weeks)

- Intraday/streaming ingestion, still with no execution path.
- Hosted multi-tenant API and OAuth/OIDC, sharing the same contracts as local.
- AgentDescent numeric persona proposals and memory consolidation.
- Mobile/PWA polish, accessibility, and complete Chinese localisation.
- Public scenario-pack registry and leaderboard.

## Definition of done for 0.3.0

A feature is done only when all five are true:

1. The code path exists behind a documented CLI/MCP surface.
2. The invariant has a test, including a failure case.
3. The docs page states what is shipped, what is not, and the limits.
4. The JSON output is deterministic and `as_of` is explicit where time matters.
5. No advice, no execution, and no unlicensed data path was added.

## Metrics to track

- Time from clean checkout to first panel (target: under 10 minutes).
- Share of docs claims enforced by a test.
- Real-data BeliefBench Brier/log loss/ECE versus baselines, with intervals.
- Adapter success rate and dead-letter rate per source.
- p95 as-of read latency at the documented fixture size.
- Calibration drift alarms per horizon and regime.
- Number of open PRs against the review cap.

## Non-goals

- Broker connectivity, order routing, or real-money execution.
- Price predictions presented as advice.
- A premium-data terminal competing on content breadth.
- A multi-agent debate that cannot be replayed.
