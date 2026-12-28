# Changelog

## [Unreleased]

## [0.3.1]

Release v0.3.1

## [0.3.0]

Release v0.3.0

**Highlights** — the first release since v0.2.0 (2026-12-04): 239 merged pull
requests. Every item below is a read or a write the repository already tests;
nothing here is a performance claim.

- **Console**: the no-build console became a point-in-time research desk —
  entity index, entity record, belief page and ledger, a cited read-out with
  structured values and recorded probabilities, a belief-alert card, belief
  lifecycle history, paged coverage and ledger lists, a data-health line, and
  fixture values labelled as samples at the value (#659, #840, #847, #851,
  #855, #856, #859, #861, #863, #865, #867, #869).
- **Store**: a PostgreSQL backend behind the same store contract, with a dialect
  translator, migrations v1–v24 applied through it, and a required CI job that
  runs the contract suite against both engines (#871, #872, #873).
- **Data**: a rolling `janus ingest --as-of/--lookback-hours` window and
  `janus sources poll-run` for due sources (#924); AkShare, Tushare and BaoStock
  price adapters (#729); intraday yfinance bars (#738); HK ticker currency
  (#775); point-in-time FX (#801); a markets registry with UTC trading-day and
  session bounds (#804, #805); per-source licence entitlement windows (#789); a
  scheduler poll plan (#917).
- **Analysis and portfolio**: accruals and cash conversion (#925); VaR/CVaR,
  component risk, factor betas and stress (#783); a constrained mean-variance
  and risk-parity allocator (#733); covariance shrinkage with a sector roll-up;
  NAV in a chosen currency at as-of FX (#922).
- **Forecast and evaluation**: a regime model card with walk-forward evaluation
  and drift provenance (#737); versioned packs and a multi-pack leaderboard
  (#739); leaderboards signed with detached Ed25519 (#786); a real-data
  walk-forward BeliefBench report (#730); research-agent trace scoring (#791).
- **Persona**: a held-out gate, a deterministic replay row and an AgentDescent
  proposer behind it (#45, #571, #573, #771, #806).
- **Retrieval and MCP**: a point-in-time lexical index with exact citation spans
  (#779) and its read tools (#923); `janus_consensus_surprise` (#935); per-caller
  stores by default (#421); OIDC RS256 bearer tokens (#781). 42 tools are
  registered.
- **Team and security**: named callers with per-caller stores (#735), pending
  approvals decided across caller stores (#816), one deterministic MCP audit
  export (#818), signed approval decisions (#817), Ed25519 audit checkpoints
  (#777), a third reviewer seat (#843), and a server that refuses to start
  without authentication (#880).
- **Operations and release**: backup verification and restore (#811), audit
  verification at a cut (#523, #524), reproducible builds with an SBOM resolved
  from `uv.lock` and asymmetric manifest signing (#734, #763, #764), and a
  weekly version planner (#414).

The full list is the 68 entries below; 239 pull requests merged since v0.2.0 and
not every one carries an entry, so the complete diff is at
`https://github.com/HugoXK/janus/compare/v0.2.0...v0.3.0`.

### Added

- Data: `janus ingest --as-of T [--lookback-hours H]` runs a rolling window
  `[T-H, T]` (default 72 hours) through the existing scheduler path and refuses
  mixing with `--start/--end` with exit 2. No new tables or migrations (#924).
- Data: `janus sources poll-run --as-of T` executes only the due rows of
  `poll-plan` (a real run requires `--entities`; `--dry-run` may omit it) with
  adapter preflight, per-source results, a read-only `--dry-run` that builds
  no adapter, and exit 0 when nothing is due. No new tables, migrations, or
  daemon (#924).
- Console: the coverage table, the belief ledger and the panel value list render
  one page at a time. Coverage shows 50 entities per page and the ledger 25
  beliefs per page, with `Previous`/`Next` and `x–y of N · page i/j`; a long
  panel series starts with 60 points and a `Show all N points` control.
  Filtering, search, a cut change or opening a specific entity resets to the
  first page, and sorting, filtering and the counts are unchanged (#856).
- Store: register a PostgreSQL backend and accept a `postgresql://` `JANUS_DSN`.
  `Settings.dsn` is read and `Settings.database` returns the DSN when set, so
  existing callers keep working; unknown schemes are still refused by name.
  The SQLite default is unchanged and imports no Postgres code. `psycopg` is an
  optional `postgres` extra: without it a Postgres open raises a typed
  `postgres_extra_missing` error, and a failed connect raises a `ConfigError`
  naming only the host, never the DSN or its secret. `JanusStore` propagates
  `read_only` to the backend (`#871`).
- Store: opening a `postgresql://` store applies migrations v1–v24 through the
  dialect translator, and the same store contract suite runs against SQLite and
  PostgreSQL in a required CI `postgres` job. An unset `JANUS_TEST_PG_DSN`
  skips the PostgreSQL half with a named reason; opening a current store a
  second time emits no DDL (`#873`).
- Console: the entity read-out renders the cited brief instead of its raw
  `key=value` text. Known facts carry a structured `values` block, and the page
  draws a regime badge with volatility/trend/breadth/benchmark metrics, a
  breadth meter with its above/covered counts, a watchlist-change row and a
  thesis row, including the predictions recorded against the belief. An empty
  section draws a localized block that names what is
  missing at that cut — no belief, no watchlist, too little history, nothing
  in the window — and a belief empty state links to the ledger. Unknown or
  provider prose falls back to the cited sentence, and every block keeps its
  citation chips (#855).
- Console: the entity page labels and windows a truncated history. When
  `/api/snapshot` hits the read ceiling, the snapshot returns the newest rows
  at the cut in chronological order, so the price change and the window say
  "newest N of M" and the last close is the latest one; the filter buttons
  show fetched/total for a cut slice, the price card and the timeline say how
  many earlier observations are outside the response, and the timeline renders
  the newest 40 items with a "Show older" control instead of a 1,000-row list.
  Switching entity, cut, filter or route starts the window over and clears the
  filter (#851).
- Console: the entity page carries a cited, offline read-out. `GET /api/narrate`
  renders the deterministic brief for one entity and returns the template
  narration, so every sentence on the card is backed by a stored fact and its
  citations; the route is read-only and never calls a provider or reads a
  provider key. A failed read is dropped, and the rest of the page still
  renders (#847).
- Console: the desk carries a Data health line fed by `GET /api/diagnosis`:
  visible observation and entity counts at the cut, the newest visible row, and
  the materialized `as_of`/`features_hash` of each panel. `core/janus/status.py`
  is the one read behind the endpoint, so the desk cannot disagree with another
  reader of the same store. The line names a missing panel, prefers the visible
  cut over the file total, and labels a sample preview as not stored data
  (#840).
- First run: `janus quickstart --real` checks the source, ingests the default
  US universe with the optional data adapter, materializes `panel:market`,
  `panel:sector` and one vector per entity at the newest stored price row
  visible at the clock; `--serve` starts the local API and opens the console
  (`--open` opens the browser on its own and starts the API too). A partial
  ingest retries the failed entities once and still draws the desk from the stored
  rows, keeping the failed count and the exact retry command in the summary.
  A sector ETF with too few visible closes is dropped by name and the rest of
  the rotation still draws; a second run that stores no new row keeps the desk
  already in the store instead of aborting. Each entity's bars are written as
  one transaction and a local write failure is reported as `error [store]`,
  never as a source refusal, so a failed batch cannot leave a truncated price
  history behind. `janus doctor` prints the store
  counts, the adapter, the API token mode, and which panels exist at a cut, in
  text or `--json`; `janus doctor --as-of` answers the same question at a
  chosen instant (#836).
- Persona evolution: `janus persona evolve` runs the offline held-out gate over
  a scenario fixture and writes one versioned persona only on a strict
  improvement. The report carries both cuts, the train/holdout/ignored counts,
  both scores, the candidate and versioned digests, and a canonical artifact
  digest that is byte-identical across runs; a tie or loss writes nothing and
  leaves the incumbent untouched. The `[evolution]` extra is the optional
  AgentDescent seam, and asking for it when absent is a typed
  `dependency_missing` failure with the install hint (#45).
- CI: `nightly.yml` runs the `benchmark` selection (`uv run pytest -m
  benchmark -q`) in its own job under a 30-minute timeout (#680). The marker is
  excluded from `addopts`, so before this the performance budgets in
  `docs/PERFORMANCE.md` were never enforced by a workflow; an empty selection
  exits 5 and fails the job, because the step has no `|| true` and no
  `continue-on-error`. Per-PR cost is unchanged: `ci.yml` still selects no
  benchmark test.
- CI: `release.yml`'s gate refuses a tag unless `tests-ok` is green on the tag
  commit (#689). A missing run, an unfinished run and a completed non-success
  run are three distinct refusals, each naming the state it saw; the gate reads
  the existing check run once instead of running the suite again.
- Data pipeline: `janus ingest` runs a shipped adapter through the existing
  scheduler (retries, dead letters, licence gate) and writes observations, so
  the six adapters are reachable from the CLI instead of tests only.
  `janus features materialize --from-store` builds `panel:market`,
  `panel:sector` or a stock vector out of the price rows visible at `--as-of`
  and stores it with a digest of those rows. Too little history is a typed
  refusal, a repeated instant with the same rows is idempotent, and the console
  banner plus the MCP hints now name the command that actually writes a panel.
  `--end YYYY-MM-DD` includes that whole UTC day, and yfinance's exclusive end
  is translated so a daily ingest does not silently drop the final session.
- Web console: the desk becomes a multi-scene research console. **Entities** is
  a coverage index from the new `/api/entities` route: it unions entities with
  a stored observation and entities with a visible belief at the masthead cut,
  and counts observations, beliefs, probabilities and settled rows with the
  store's as-of predicates. **Entity** is a full record — a sparkline over
  stored closes, a filterable observation/belief timeline, the forecast book,
  and a provenance card naming the cut, kinds, sources, snapshot hash and row
  ceiling. **Thesis** is a page with assumptions, catalysts, risks and
  falsifiers, its recorded probabilities, and older/newer navigation. The
  ledger gained free-text and entity filters and links every row to its own
  page. A global search palette (`/` or `⌘K`) searches sections, panels,
  entities and beliefs; hash routes (`#/desk`, `#/entities`, `#/entity/ACME`,
  `#/thesis/<id>`, `#/ledger`, `#/panels/<id>`, `#/calibration`) carry the
  `as_of` cut and keep old query links working; the masthead has day-step
  buttons and `Now`, and each view sets `document.title`. Dates are formatted
  deterministically in English rather than the browser locale. `[hidden]` now
  wins over layout `display`, so an empty state no longer leaves stale columns
  visible. `/api/brief` accepts `?limit=`, and `/api/forecasts` adds
  `settled_at` only when the settlement is inside the cut.
- Web console: a belief page has a **Status history** card. `janus thesis
  transition` already appended a cited, digest-linked record and kept the
  thesis row's `status` in step, but the console drew only the tag. The new
  read-only `GET /api/thesis-status?thesis_id=…&as_of=…` returns the lifecycle
  report cut at the masthead instant; the card shows `since`, the transition
  count, each `from → to` with its reason and cited observation ids, and the
  chain head. A cut before a transition hides it, a belief with no log says its
  status comes from the row, and an unreadable log leaves the page readable
  instead of blank (#869).
- Web console: the desk has a **Belief alerts** card. `/api/theses` already
  returned every visible belief with its status, but the desk drew only the
  five newest, so a `weakened` belief written last month was buried under four
  `active` ones written yesterday. The card lists only `strengthened` and
  `weakened` beliefs (weakened first, then newest), names the first falsifier,
  counts alerts against the visible beliefs, and distinguishes "no belief is
  stored" from "beliefs are stored, none alerting" (#867).
- Web console: language and theme are first-class preferences. Every chrome
  string ships both readings (`data-en`/`data-zh`); choosing 中文 relabels
  navigation, filters, buttons, empty states, placeholders, aria text, chart
  axes, status words, panel names and date ranges, and persists in
  `janus.locale`. Dates are formatted deterministically for the chosen language
  rather than by the browser locale, while tickers, source ids and belief
  statements stay as recorded. A `theme.js` boot script resolves a stored
  choice or the system preference before the stylesheet paints, and a masthead
  toggle persists `janus.theme`. The palette is defined once as tokens with a
  dark re-reading, so the strict `style-src 'self'` policy still holds with no
  inline styles. `i18n.js` joins the static allowlist. The surface itself is
  redesigned as an instrument — cool graphite field, engineering grid,
  monospace numerals, a hero as-of horizon — instead of the paper-and-serif
  look shared with the Latent/Lares family.
- Web console: a point-in-time desk as the landing view. The new `overview`
  route reads the market panel, the sector cross-section, calibration, theses,
  forecasts and the watchlist at the masthead `as_of`; it renders a five-card
  KPI strip, a situation card (indices, regime probabilities, breadth and
  volatility meters), the reliability diagram, a sector rotation map with a
  quadrant legend and an exact-value table, per-entity counts, and the latest
  beliefs. A panel that is not materialized falls back to its contract fixture
  behind a persistent sample-data banner, never silently. The navigation is now
  a sticky top bar (`The desk`, `Entities`, `Ledger`, `Panels`, `Calibration`), and
  the sector panel draws the rotation map instead of an eleven-label bar lane.
  `rotationChart` joins `panelChart` and `reliabilityChart` in
  `core/janus/web/chart.js`; the fixture sector cross-section now carries eleven
  GICS-shaped rows, and the market fixture carries regime probabilities. The
  strict `style-src 'self'` policy is preserved: progress values use attributes,
  not inline styles. The web API now serves the materialized market and sector
  vectors through `market_panel`/`sector_panel` instead of always answering
  `not_materialized`; a live payload echoes the vector's own `as_of` and puts
  the caller's instant in `requested_as_of`, and
  `/api/panels/sector?sector=` selects one row. `docs/competitive/2026-12-07-research-console-ui.md` records the design
  read behind the layout.
- Memory: the store names its backend seam (#577). `core/janus/memory/backends/`
  holds `BackendError`, `resolve_backend(dsn)` and `available_backends()`, with
  the moved `sqlite3.connect` in `backends/sqlite.py`; `JanusStore` opens its
  connection through the registry, keeps `check_same_thread=False`,
  `sqlite3.Row`, foreign keys and WAL on file databases, and refuses an unknown
  scheme by name (`backend_unsupported`, listing `["sqlite"]`) instead of
  degrading into a `sqlite3` traceback. SQLite is the only registered engine.
- MCP: every tool declares its temporal contract, and a read tool that cannot
  honour `as_of` fails the build (#511). Each `core/janus/mcp/tools/*.toml`
  carries `as_of` — one of `required`, `optional`, or `none` with an
  `as_of_note` saying why — and `registry.py` refuses a file that omits it
  (`missing field(s) as_of`), names an unknown value (`got 'sometimes'`), or
  says `none` with no reason, always naming the TOML file. A new
  `tests/test_mcp_temporal_contract.py` compares every read tool that declares a
  cut with the `server.py` wrapper that must accept it, so a planted mismatch
  fails naming the tool instead of reaching a reviewer. The generated
  `docs/MCP.md` table gains an `as_of` column and `--check` fails on a
  hand-edited cell. No tool's runtime behaviour, scope or description changes.
- Briefs: a scheduled run can render one of three jobs. `[brief] job` is
  `brief` (the default), `quality-report` or `drift-check`; an unknown value is
  refused by name instead of falling back to `brief`, `entities` is required by
  `brief` and refused by the other two, and `janus briefs run --job <kind>`
  overrides the declared job for one invocation. `quality-report` writes
  `<output_dir>/quality-<stamp>.json` — one entry per source with its check
  counts and issues, with the `as_of` cut applied in SQL — and `drift-check`
  writes `drift-<stamp>.json`. Both are deterministic functions of the store at
  the run instant, `[[brief.targets]]` delivers all three kinds, and
  `janus briefs status` gains `by_job` (one group per kind seen in the log plus
  the declared kind) while a log line without `job` still reads as `brief`
  (#433).
- Briefs: `drift-check` reports calibration drift on the schedule: it passes
  `drift_window_days` (1..365, default 30), `drift_baseline_days` (1..730,
  default 90, must be `>=` the window), `drift_min_samples` (1..10000, default
  20) and `drift_threshold` ((0, 1], Brier) to `JanusService.calibration_drift`,
  echoes the applied knobs, and reports `status: drift` when any cohort drifted
  (the run still exits 0). `counts.points` is the module's own
  `recent_samples + baseline_samples` and `counts.skipped` its non-probabilistic
  rows, so the job never recounts a statistic (#434).
- Briefs: `janus briefs run` retries a failed attempt up to `[brief]
  retries` (0..5) with `backoff_seconds * 2**(attempt-1)` between attempts, and
  each attempt appends one typed run-log line that shares the run instant, so a
  multi-attempt run is readable. The wait goes through an injected `sleep`, a
  failed attempt leaves no output and no `.tmp` sibling, and exhaustion raises
  `BriefRunError("brief run failed after N attempt(s): <error>")`. Defaults keep
  the single-attempt behaviour and its line bytes unchanged (#417).
- Briefs: `[[brief.targets]]` copies the finished artefact to other file paths
  after the primary write, each through its own sibling-temp + `os.replace`, and
  records a per-target `delivery` result in the output document. `kind` accepts
  only `file`; unknown kinds and fields, duplicate resolved paths and a target
  equal to the run's own output are refused. A failed target fails the run,
  names the target, and keeps the output file as evidence (#418).
- Briefs: `janus briefs status` answers whether the last run happened and
  whether the next one is due: `last`, `prev_run`, `next_run`, `overdue` with
  `--grace-seconds` (0..3600) and `missed_by_seconds`, a `truncated` flag at the
  rotation bound, exit 0 for a never-run log, exit 1 for a log line that is not
  a run record (naming the path and the 1-based line), and no writes at all
  (#419).
- Data: a GDELT GKG 2.1 adapter (`GDELTKGSource`) reads the surface that carries
  actors, themes, locations and tone (`data.gdeltproject.org/gdeltv2/<stamp>.gkg.csv.zip`)
  and rides the typed keys on the existing news observation id. Names resolve
  through `EntityGraph`; unresolved names keep `entity_id: null`; absent,
  truncated or non-numeric fields degrade one record at a time and are counted
  in `skipped_reasons()` rather than aborting the batch (#70).
- Data: RSS fetches revalidate with conditional GET. `HttpCache` stores
  `ETag`/`Last-Modified` beside the body past the TTL, `RSSSource` sends
  `If-None-Match`/`If-Modified-Since`, a `304` reuses the cached bytes and
  refreshes only the timestamp, and `404`/`410` drop the entry (#72).
- Data: `janus calendar session|sessions` answers venue-days from as-of
  exception tables (`<MIC>/<retrieved-at>.json`): ordered resolution, holidays,
  half-days, breaks, `--exchange` aliases, exit codes 0/2/3 and `unknown` never
  collapsed into `closed`. Each `default_session.breaks` entry is validated as an
  `[open, close]` pair that opens before it closes inside the session, so a typo
  in an operator's file is a named usage error (exit 2) instead of an `IndexError`
  or a silently continuous session (#116).
- Archive: `janus archive verify` names an `as_of` gap instead of implying
  there is none (`as_of=missing (byte integrity only)`, `as_of_present` in JSON,
  `--require-as-of`), and `eval beliefbench` shares the one point-in-time
  refusal message. A `--json`-without-`--manifest` usage error is decided before
  any archive read and exits 2 (#322).
- Analysis: `janus macro betas` regresses a book's daily returns on published
  macro factors (OLS with intercept, `diff`/`pct` transforms, sector
  equal-weight betas) at one `as_of`: vintage rows are de-duplicated before
  fitting, a stale factor warns, thin history answers
  `insufficient_history` with a null beta instead of a number, and the report
  carries a `beta_hash` so two runs over the same inputs are byte-identical
  (#123).
- Analysis: `run_event_study()` measures mean-adjusted abnormal returns around
  dated events, with an estimation window that must end before the event, an
  event window that must be ordered, per-reason skip counters
  (`skipped_no_citation`, `skipped_incomplete_window`, `skipped_no_session`)
  and citations back to the row that named the event; results are ordered by
  `(event_date, entity_id, event_id)` and carry a `report_hash` (#131).
- MCP dashboard resources (#52): `janus://market`, `janus://sector`,
  `janus://sector/{name}` and `janus://stock/{entity}` now read dashboard
  vectors from the feature store (`panel:market`, `panel:sector`, or the entity
  itself) instead of answering a placeholder. Each payload validates against the
  dashboard contract and echoes the instant its inputs were computed; a missing
  vector, an unknown sector or an unmaterialized entity is an explicit
  `not_materialized` payload naming the entity and the `janus features
  materialize` command, and a blank name, a missing feature or a non-numeric
  grid value raises a named `ValueError` instead of a zeroed dashboard
  (`docs/MCP.md`).
- Static leaderboard artefact (#222): `janus eval leaderboard --pack <pack>
  --manifest <m.json> --out <file.md>` writes one row per baseline, the pack
  sha256 and scenario count, the subset rule, the four #221 contamination
  conditions as caveats and an explicit not-advice / no-return-promise line. The
  manifest is required and must describe the exact pack (sha256, scenario count,
  schema), two runs are byte-identical, and the command writes only `--out` —
  no `docs/` file is added or modified.
- Web console charts: the no-build console draws market, sector and stock
  panels as inline SVG gated on the masthead `as_of`, following the chart
  contract from #150. A row dated after the selector is counted and dropped; a
  payload dated before it is labelled with its own materialization time. Exact
  values are buttons that reveal the
  sources attached to a point, or say that none are attached. Calibration draws
  a reliability diagram from settled forecasts only. `core/janus/web/chart.js`
  and `core/janus/web/chart-reliability.js` are pure: no clock, no random id,
  escaped payload text, byte-identical output for the same payload and instant.
- Panel routes: `/api/panels/{panel}?fixture=1` answers at the requested
  `as_of` instead of a fixed sample instant, and a naive instant is a `400`.
  The OpenAPI document now names `as_of` on all three panel routes, not only
  the stock route.
- Release automation (#58): a `v*` tag publishes `ghcr.io/hugoxk/janus:<tag>`
  for `linux/amd64` and `linux/arm64` (asserted with `docker buildx imagetools
  inspect`), runs the image's `demo` and checks the golden `Janus demo` header,
  publishes the wheel and sdist to PyPI from a distributions-only directory with
  OIDC trusted publishing (no long-lived token), installs the wheel and the DSH
  plugin tarball in clean containers, and records each artifact's sha256 in the release notes. A gate
  job refuses a mismatched tag before anything is pushed, and PyPI runs before
  GHCR so a failed upload leaves no image tag claiming the version
  (`docs/RELEASE.md`).
- CLI: `janus --version` prints the same line as `janus version`, so the release
  install check needs no subcommand.
- dx: `scripts/check_dup_carrier.py` reports a card that two open PRs both claim
  (#515). It reads the open PR list, takes every `Fixes #n` line
  (case-insensitive, including the `Fixes #413, #353` continuation form and the
  serial comma, never `Refs`; a `Fixes` line inside a fenced or indented code
  block or an HTML comment is an example, not a claim), and prints one line per
  collision — `n=480 n=482 fixes=#454` — exiting `1`; a clean set prints nothing
  and exits `0`; an unreadable list — 403, bad JSON, a timeout, a truncated body
  or a body that is not UTF-8 — exits `2` with the reason on stderr, so a failed
  lookup never reads as clean. `--json`
  emits `{"collisions": [{"cards": [...], "fixes": n}], "prs": m}` for a consumer.
  It is an inspection, not a gate: it is not wired into `merge-pr.sh`,
  `merge_gate.py`, `review_gate.py` or CI, because making it one is a gate change
  that needs the Owner's signature.

### Fixed

- Console: the desk marks a contract fixture where the value is, not only in
  the banner above the row. When a panel is not materialized the regime,
  breadth and volatility KPIs, the Situation card and the Sector map carry a
  `sample` chip, and the Situation caption says "contract fixture, not stored
  data" instead of claiming the values are the materialization's own. Stored
  KPIs (calibration, coverage) never carry the chip, so the row shows the
  provenance split; the masthead status prefixes the fixture regime with
  `sample` too (#865).
- Console: the 64-hex `features_hash` on the panels view wraps inside its sheet
  instead of forcing the page to scroll sideways below the ~520px breakpoint.
  The digest is printed in full (`overflow-wrap: anywhere`); only the layout
  changes (#861).
- Console: the desk's coverage KPI leads with the bare count and carries
  `entities · N theses · M probabilities` in its note. It used to render
  `126 entities` as one 25px mono string in a 1/5-width column that clips with
  an ellipsis, so a normal store showed `126 entit…` — the number the card
  exists to show was the part that overflowed (#859).
- Console: the cited read-out's coverage number is computed from the read-out
  it sits beside. `template_narration` counts only the facts that rest on a
  stored row, so a card whose sentences all say "Data is insufficient" reports
  `0.00` instead of the constant `1.00` it used to print, while a fully backed
  read-out still reports `1.00`. The number is a pure function of the brief at
  the requested cut, so the same store and the same cut always give the same
  figure (#847, #848).
- Web console: the desk no longer offers tickers the store does not have. An
  empty watchlist suggests up to three entities that actually have visible rows
  at the cut (never `ACME`/`NVDA`), and an empty store shows
  `janus quickstart --real` instead. The Panels `STOCK` tab now has an entity
  selector sourced from the same visible coverage and refuses to read without
  a chosen entity, so the missing-`entity_id` 400 and its useless Retry button
  are gone; a chosen entity survives view changes and a missing vector still
  reads as `not_materialized` (#845).
- HTTP API: `GET /api/diagnosis` reported `theses`/`forecasts` as file totals
  (`COUNT(*)` over `thesis`/`prediction`) while the module promised an `as_of`
  cut, so a belief recorded for 2027 was counted at a 2026 cut; both now use the
  store's visibility predicates, and `observations` keeps its file total beside
  the cut count `visible_observations` (#840).
- Brief: `thesis alerts` follows the watchlist. The section read every open
  thesis in the store, so a brief for one entity listed beliefs about other
  names — on the entity page's read-out, 60 unrelated beliefs against none for
  the entity. A non-empty watchlist now scopes the section; an unscoped brief
  (no `--watchlist`, no `[data] watchlist`) still reads the whole store, and
  the empty-section line says which of the two it is (#863).
- Web console: a fresh or unmaterialized store no longer auto-renders the
  contract fixture. The desk shows an honest empty state with copyable ingest
  and materialize commands, and the sample payload loads only after an explicit
  "Preview sample payload" click, keeping its banner. The fixture stays a UI
  and contract-test tool, never the default first screen (#836).
- HTTP API: `/api/theses`, `/api/forecasts` and `/api/calibrate` honour the
  `?as_of=` cut they accept instead of answering the uncut view (#593). A
  naive or unparseable stamp is refused with `400 invalid_request` through the
  same strict-time rule the MCP cut readers use, and `openapi.json` now lists
  the parameter on all three paths, so the published contract matches the
  request parser.
- RSS: a `Retry-After` header longer than `RETRY_AFTER_MAX_DIGITS` (8) is
  treated as missing instead of reaching `int()`, so a 4301-digit value no
  longer raises `ValueError` past the retry ladder; zero padding inside the
  bound is still honoured (#477).
- Archive verify: a JSON-valid but non-object `manifest.json` (`[]`, `null`,
  `"x"`) and a non-object entry value are named errors (`invalid manifest:
  ...`) instead of `AttributeError` tracebacks, on both the CLI and the MCP
  service path (#345).
- Release: a symlink cycle is `unsafe path:` (exit `2`) on every supported Python
  (#475). `pathlib` stops raising `RuntimeError` on 3.13+, so a `loop -> loop`
  entry in `dist/` was reported as `missing: loop`, `input_errors == []`, exit
  `1` — a pre-flight check passing on a path it could not verify. The verifier
  now also `stat`s the entry and treats `ELOOP` as bad input, which covers a
  self-loop, two links pointing at each other, and a loop behind a symlinked
  directory. A link to a file inside `dist/` is unchanged: still `missing:`,
  exit `1`. `test (3.14)` joins the CI matrix so the next regression is caught
  per PR instead of only by Nightly.
- Store: an as-of read compares the instant, not the ISO text (#464). An
  `as_of` carrying a non-UTC offset (`2026-01-02T01:00:00+08:00`) is normalized
  to UTC before it is compared with the stored `...+00:00` columns, so the same
  instant spelled `Z`, `+00:00` or `+08:00` returns the same rows instead of
  reading future rows. The cut covers `query_observations_as_of` (both
  `published` and `observed` modes and the validity window),
  `search_observations`, the macro read, and the quality report's entity list,
  which now goes through the store's single as-of entry instead of its own
  `published_at <= ?`. A naive timestamp is still passed through as written: the
  store does not guess a zone. The other readers that compare stored timestamps
  (source health, threads, security master, MCP approvals, transcripts,
  persona evidence, portfolio ledger, review casefile) already normalized to UTC
  and are unchanged.
- Briefs: the scheduled-run dispatcher refuses an unknown job kind (#465). The
  last branch used to be an unconditional drift build, so a fourth kind added to
  `JOB_KINDS` without a matching branch would have emitted a drift document
  labelled with the new kind instead of failing. It is now
  `if schedule.job == "drift-check":`, then `assert_never(schedule.job)` under
  `TYPE_CHECKING`, then `raise ValueError("unknown job kind: ...")`. `job` is a
  `Literal`, so adding a kind without a branch is a `mypy` error
  (`Argument 1 to "assert_never" has incompatible type "Literal[...]"`), and a
  forged runtime value still raises `ValueError` naming the kind. An unknown
  kind writes no document and no successful run-log line.
- Feature history ordering is documented as what it is (#402 N5):
  `docs/DATA_MODEL.md` promised "ties by name", but `feature_value`'s primary
  key `(entity_id, as_of, name, version)` and the query's fixed entity/name/
  version make `as_of` unique inside one history, so a tie cannot occur. The
  dead `name ASC` tie-break is gone and a test pins the total order and the
  primary key that guarantees it.
- CLI: a bare `janus` prints its help and exits 2 again; the eager `--version`
  callback had made a typo'd invocation exit 0 with no output.

### Security

- MCP: `janus_retrieve_search` and `janus_retrieve_cite` payloads now pass
  through the shared `serve` presentation layer (`core/janus/mcp/text.py`), so
  hit `title`/`text` and citation `excerpt` are scrubbed of format controls
  with visible U+FFFD replacements, capped at `MAX_SERVED_FIELD_CHARS` with
  `truncated_fields` naming each cut, and marked `provenance: stored`; a
  citation keeps its original `start`/`end` offsets (#939).
- MCP: one store per caller behind `JANUS_MCP_ISOLATION` (#574, #575). With the
  switch on, `build_server` authenticates the configured `JANUS_MCP_TOKEN` once
  and opens `<JANUS_HOME>/callers/<id>/janus.db` beside a `caller.json` that
  records the id exactly as configured, so two ids that slug alike (`Foo` vs
  `foo`) are a typed `caller_id_collision` rather than one shared database, and
  an escaping, over-long or empty id is refused by name with no directory
  created. Each constructed server appends exactly one `server.start` audit row
  carrying the store digest (`sha256(abspath)[:12]`), never the path or the
  token. A missing or unknown token fails closed with `token_invalid`; with the
  switch unset the shared store is unchanged.
- Security: a blocking SAST job and `make sast` (#474). `ruff check --select S`
  (flake8-bandit shapes) runs over `core/janus` and `scripts`, pinned once as
  `ruff==0.17.6` in both `.github/workflows/security.yml` (job
  `static-analysis`, no `continue-on-error`) and the `Makefile` target, so a
  change to one side alone is a red test (`tests/test_sast_gate.py`). All 42
  findings at the merge base are resolved: eleven `assert`s in production paths
  became explicit `raise`s (an `assert` is stripped under `-O`), RSS parsing
  moved to `defusedxml` so an entity-expansion feed is refused with
  `unsafe RSS/Atom feed`, the dynamic table name in `memory/maintenance.py` is
  double-quoted before it is interpolated, and the remaining thirty carry
  `# noqa: S<code>  # <reason>` on the line with the reason stated (twenty-one
  SQL, four seeded PRNG, two best-effort `except`, one token prefix, two in
  `scripts/check-verdict.py`). The job is red-on-failure but not a required
  context in branch protection yet; that ask is #461.
- MCP: the two row-list resources are bounded pages that say so (#493).
  `janus://theses` and `janus://forecasts` used to serialise the whole table;
  they now return at most `JANUS_MCP_DEFAULT_LIMIT` rows (200 by default) in the
  tool envelope — `{"rows", "limit", "returned", "has_more", "uri"}` — and a body
  that came back full also carries `truncated: true` and a `hint` naming the tool
  that pages further (`janus_thesis_list` / `janus_forecast_list`) with the
  `offset` to pass. On a short page the `truncated` key is absent, so a reader
  tests for the key rather than for a falsy value. The scope check still runs
  before the bound, and two reads of one store are byte-identical.
- MCP: bound tool inputs and outputs (#422). List results default to one page of
  200 rows, a `limit` above 1000 (or a negative one) is refused with
  `limit_out_of_range` naming the ceiling instead of being clamped silently, and
  file tools (`janus_bundle_verify`, both scenario loaders) `stat` before they
  open so an input above 8 MiB is refused with `payload_too_large` without being
  read. `JANUS_MCP_DEFAULT_LIMIT`, `JANUS_MCP_MAX_LIMIT` and
  `JANUS_MCP_MAX_TOOL_FILE_BYTES` raise the bounds; each is validated at load
  and a bad value raises `LimitsConfigError` naming the variable. The bound is
  enforced in `JanusService`, so bypassing the MCP wrapper is not a way around
  it. `janus_as_of_query` now reports the page it applied
  (`{"rows", "limit", "offset", "returned", "has_more"}`).
- MCP: error payloads no longer carry absolute local paths (#423). Every
  non-authorization failure becomes `{"error": {"code", "message",
  "correlation_id"}}` with the configured roots and any remaining absolute path
  token (Unix or Windows) replaced by `<path>`; the full text with the real path
  is logged at `DEBUG` under the same correlation id. Codes are stable per
  exception class (`bundle_input_invalid`, `path_missing`, `path_invalid`,
  `path_denied`, `key_missing`, `internal_error`). A verifier's "not intact"
  answer stays a verdict.
- MCP: successful reads are audited (#424). An allowed read appends one
  `mcp_audit` row with `decision="allowed"`, so the trail can answer "did caller
  X read `janus://theses`" and not only "who was refused". `JANUS_MCP_AUDIT_READS`
  (`on` by default) suppresses allowed rows only — a denial is always recorded —
  and `janus mcp audit --decision allowed|denied|all` filters presentation while
  keeping `--as-of` and `(recorded_at, seq)` ordering.
- Local API: `janus serve` no longer starts open. With no credential it
  generates a token, prints it once, and refuses `/api/*` without it; the
  `/metrics` per-path map is capped and a 400 now carries a stable error code
  and the `request_id`, never the exception text (#319).
- Merge gate: the clearance tier is `max(declared label, floor(changed paths))`,
  so editing the gate, a workflow, the merge scripts, CODEOWNERS, the Makefile or
  a gate test forces T2 and is reported instead of silently accepted; a T2/T3
  label replaced by `risk:T1` after the newest review on the live head is refused
  without a row covering that head (#409).
- Review gate: a PASS is accepted only when its `Seat-token:` hashes to the claim
  comment's `Seat-token-sha256:` for the same seat and head; `Written-by:` is
  attribution, not authorization, and a token is void once the head moves
  (#399).
- Share audit log: every append takes the log lock, and a NUL-spliced or
  non-record line fails closed with a documented, manual recovery path instead of
  being truncated (#398, #406).
- Merge path: `scripts/merge-pr.sh` runs only verified copies of its five gate
  scripts (#413). Each file is read from the contents API at `main`, compared
  with the local blob, written to a private `mktemp -d` and executed from there
  with `env -u PYTHONPATH python3 -s`, so a drifted rollup, verdict checker or
  `merge_gate.py` closure refuses with `refusing to gate with a stale copy`
  instead of printing a green merge. The run also calls `scripts/check-verdict.py`
  before merging, re-reads the head after gating, and prints one
  `gate script <path> blob <api-blob> sha256 <64-hex>` line per copy for the
  merge record.
- Share envelopes: the HMAC path now carries a signed `nonce` and a 24h
  `expires_at` (strictly after `approved_at`), and `janus share accept` records
  the nonce in `share_nonce` exactly once, returning `replayed` on a second use
  — including across processes, since the nonce is the table's primary key
  (#460). `share verify` still consumes nothing, and prints the same two lines.
  An envelope issued before this change has no nonce and is `malformed`: it has
  to be re-issued, not accepted once more.

## [0.2.0]

Release v0.2.0

### Added

- Observability: spans and structured logs (#57). `JANUS_TRACES=file:///path`
  writes one JSON span per stage (`demo` → `ingest`, `forecast`, `review`) with
  `run_id`, `entity_id`, `as_of`, parent/child nesting and a duration;
  `JANUS_TRACES=otel` hands the same spans to a host-configured OpenTelemetry
  SDK (optional extra `[otel]`). Off by default: no file, no socket,
  byte-identical demo output. The demo also emits a structured `demo.completed`
  record carrying the run's correlation fields. `docs/OBSERVABILITY.md` states
  the span shape and the failure path.
- Observability: opt-in local metrics (#57). `JANUS_METRICS=1` keeps
  `janus_latency_ms_total` (cumulative milliseconds per span `stage`),
  `janus_errors_total` (a failed stage, by `stage` and `kind`) and
  `janus_data_freshness_seconds` (the age of the newest visible row at the cut) in
  the process. Every key carries the scope's `run_id`, `entity_id` and `as_of`, so
  provenance is answerable from the key alone; label values are backslash-escaped
  when rendered. Nothing is pushed anywhere, and with the switch unset every
  helper returns immediately. `docs/OBSERVABILITY.md` lists the counters.
- CLI UX v2 (#53): the six command groups (`thesis`, `forecast`, `review`,
  `persona`, `features`, `beliefbench`) each have a help page; `janus thesis
  list` filters by `--status` and `--as-of`, bare `janus features --json`
  returns `{"as_of": ..., "features": [...], "hidden": n, "catalog_hash":
  ...}` (an empty store is `[]`, exit 0), and `janus beliefbench` is the same
  command as `janus eval beliefbench`. The JSON key sets of `thesis list` and
  `forecast list` are pinned in `tests/golden/`, `--json` output is
  byte-stable, and running the CLI with every `DSH_*` variable removed never
  imports `dsh`. `docs/CLI.md` documents the groups, the `--as-of` rule and
  the exit codes (0 success, 1 missing row, 2 bad input, 3 refusal).
- Research case files (#146): `core/janus/review/casefile.py` freezes one
  `as_of` view of several entities straight from the store — their stored
  reports, the debriefs behind their forecasts, the source-span citation of
  every evidence row, and one snapshot reference each — into `casefile.json`,
  `casefile.md` and `entities/<id>.md`. One clock (`as_of`), dropped rows counted
  in `excluded_after_as_of`, an entity with no visible evidence marked
  `INSUFFICIENT` instead of faked, and a `bundle_hash` over the canonical JSON.
  `docs/CASEFILE.md` states the contract and the split from `janus bundle`.
- Sentiment features (#33): `janus sentiment features` scores local `(source, published_at, score, credibility)` rows with an exponential half-life (default 24h) and a closed credibility tier set. Only rows at or before `--as-of` count, future rows are reported in `coverage`, a naive timestamp is rejected by name, no usable row is `null` rather than `0.0`, and identical inputs produce byte-identical output. No paid feed, no live source, no scraping; `short_interest` stays a documented open item.
- BeliefBench dev/holdout splits: packs carry a required `version` and an
  optional `split`, a `split: "holdout"` pack loads only with `--allow-holdout`
  after its bytes match `HOLDOUT.sha256`, and a question present in both packs is
  reported as the fifth contamination condition `holdout-overlap`. The manifest
  records `pack_id`, `pack_version`, `split` and `holdout_digest_verified`, so a
  score names the questions it was measured on (#136).
- DSH panel renderers: a pure `renderPanel(descriptor, payload)` in
  `dsh-plugin/src/panel-render.ts` gives the market, sector and stock panels one
  explicit state each — `ok` (with a distinct empty case), `not_materialized`
  naming `janus://<panel>`, and `error` with the reason — plus a fixture demo
  (`npm run render:fixtures`) that renders all three from committed fixtures with
  no network and no store (#20).
- Quantile forecasts read back end to end: `janus forecast list` prints the
  stored interval, and `janus forecast coverage` scores it against settled
  price returns with a Wilson interval and an explicit verdict (#37).
- A no-build web console in `core/janus/web/`, served at `/` by `janus serve`:
  one ledger read at one `as of` instant, with the watchlist, memory page and
  foresight page sharing that instant. Static assets are served before the
  bearer gate, the page sends a strict same-origin CSP, and unknown
  `/assets/*` paths answer 404 instead of the page (#54).
- Observability residual (#57): `PredictionLedger.record` and
  `debrief_prediction` now fill `run_id`/`entity_id`/`as_of` themselves when no
  correlation scope surrounds them, so a standalone `forecast` or `review` span
  carries all three instead of only `as_of`. The fill is additive: a caller's
  scope (the demo's) keeps its own `run_id`, so existing span and metric keys are
  byte-identical.

### Fixed

- Observability: a misconfigured `JANUS_TRACES` warns once and degrades instead
  of becoming a file in the working directory — `banana` or a bare `spans.jsonl`
  no longer creates a span file, and `otel` without the `[otel]` extra warns
  instead of raising out of the CLI. A failure after a span opened now ends that
  span before the null sink is installed, so a host SDK never sees a start
  without an end. An aware `as_of`, or an ISO-8601 string carrying an offset, is
  stamped in one sortable UTC form; a naive value is refused, never coerced. Docs enumerate the accepted forms and each refusal
  (#400).
- Case file determinism (#394): a settlement *realized* after `as_of` no longer
  rewrites the archive. `forecasts[].outcome_id` and `calibration`
  (`n`/Brier/ECE/log loss) now read the settlement view at the cut
  (`realized_at <= as_of`), the drops are counted in
  `excluded_after_as_of.settlements`, and `excluded_after_as_of` sits outside
  `bundle_hash`, so a later settlement leaves the hash a citation points at
  unchanged. Calibration reads the settlement rows at the cut instead of the
  mutable `prediction.outcome_id`, a late debrief on an unselected entity is
  counted rather than carried, and a settlement of a post-cut prediction is
  counted once, in `predictions`.

### Security

- Team token mode is hardened (#339). Configured secrets must be at least 32
  characters or startup names the token and refuses. Tokens that never resolve
  share one process-wide bucket (100 burst, 10/s refill) and answer `429` with
  `Retry-After` once it is empty, so guessing costs time. The denial audit keeps
  the newest 1000 lines in memory, rotates its JSONL to `<name>.1` at 1 MiB, is
  owner-only (`0600`), and names a known caller by `token_id` rather than a hash
  of its secret; an unknown token gets only a salted HMAC prefix. CORS now
  echoes loopback origins instead of sending `*` on every reply, and an
  authorized response carries `X-Janus-Principal` (`docs/MCP.md`).

## [0.1.0]

Initial local-first research agent scaffold: bitemporal memory, analysis,
forecast ledger, calibration, review, personas, MCP/CLI, BeliefBench, and the
DSH descriptors.
