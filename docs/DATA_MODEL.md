# Data model

The central rule: **an observation is only visible if it was published and valid
at the requested `as_of` time.**

## Schema version and migrations

- `SCHEMA_VERSION` lives in `core/janus/contracts.py`; currently `6`.
- v6 adds `MarketDashboard.market`: the panel's venue as a registry code
  (`XNYS` by default, `XSHG`, `XHKG`). A v5 payload without the field still
  deserialises with the `XNYS` default.
- `schemas/janus.schema.json` is the checked-in contract. `janus schema check`
  fails if it drifts from the Pydantic models.
- Migrations live in `core/janus/memory/migrations.py`. The `schema_migrations`
  table records applied versions; `janus migrate --dry-run` lists what would run.
- Compatibility policy: additive fields are allowed within a version; renames
  and removals require a new version and a migration. No silent data loss.
- All timestamps are timezone-aware and normalized to UTC by `UtcModel`; naive
  timestamps are rejected at validation time.

### Postgres bootstrap

`scripts/postgres_bootstrap.py` makes the v1 DDL runnable on Postgres as a
standalone artifact: `MIGRATIONS[0]` plus `schema_migrations`. The store's own
migrations now cover Postgres too: opening `JanusStore("postgresql://…")` runs
`apply_migrations`, which translates every pending migration (v1–v25) through
`janus.memory.postgres_ddl.translate` and records it in `schema_migrations`.
A second open of a current store issues no DDL. The same store contract suite
(`tests/test_store_contract.py`) runs on SQLite and PostgreSQL; without
`JANUS_TEST_PG_DSN` the PostgreSQL half skips with the named reason
`JANUS_TEST_PG_DSN not set: postgres half not run`, and CI's required
`postgres` job runs it against a `postgres:16` service.

```bash
python scripts/postgres_bootstrap.py --emit > janus-v1.sql
python scripts/postgres_bootstrap.py --dsn postgresql://user:pass@localhost/janus --apply
```

`--emit` needs no driver or network and writes the statements to stdout.
`--emit --manifest` prints one deterministic JSON object instead of SQL: an
artifact schema version (independent of `SCHEMA_VERSION`), one entry per
statement with index, SHA-256 and a 60-character newline-free `head`, and
`manifest_sha256` over the canonical first two keys. `--verify` defaults to the
checked-in `scripts/postgres_v1.manifest.json` and names the first drifted
statement by index and head (exit `1`; `2` for an unreadable manifest), reading
static DDL only with no database and no driver.

```bash
python scripts/postgres_bootstrap.py --emit --manifest > scripts/postgres_v1.manifest.json
python scripts/postgres_bootstrap.py --verify [MANIFEST]
```

`--apply` imports `psycopg` on demand and runs every statement in one
transaction; a missing driver is exit `2` with an install hint, never a
traceback. A failed apply masks the DSN itself, quoted tokens and URI-shaped
driver text, so the DSN and a quoted password stay out of output. The SQLite
store stays the default. A `postgresql://` DSN now resolves to the registered
Postgres backend (`#871`): `JANUS_DSN` is accepted when its scheme has a
backend, unknown schemes are refused by name, and a missing `psycopg` driver
(installed by the `postgres` extra) is a typed `postgres_extra_missing` error.
A failed connection is a `ConfigError` naming only the host, never the DSN
value.

pgvector is opt-in and never enters the runtime dependencies:
`uv sync --extra postgres` installs `psycopg` and `pgvector`, and
`--emit --with-vector` (or `--apply … --with-vector`) prepends
`CREATE EXTENSION IF NOT EXISTS vector;` as the first statement. The first use on
a server needs a superuser: `CREATE EXTENSION vector;`. Without the extension the
apply exits `2` with `error: extension_missing: vector; run CREATE EXTENSION
vector as a superuser`.

## Tables

### `observation`

| Column | Meaning |
| --- | --- |
| `published_at` | When the world could have known it |
| `observed_at` | When Janus ingested it |
| `valid_from` / `valid_to` | The fact's own validity window |
| `source` | Provider or document |
| `raw_hash` | Content hash for provenance |
| `value` | JSON payload (close, EPS, headline, ...) |
| `confidence` | Optional extraction confidence |

An `option_chain` observation stores one atomic chain snapshot in `value`. The
row id is `options:<entity>:<capture ISO>`, `source` names the capture path,
and `raw_hash` is the SHA-256 of the canonical `value`:

```json
{
  "underlying_price": 100.0,
  "currency": "USD",
  "expiries": [
    {
      "expiry": "2026-03-20",
      "contracts": [
        {
          "right": "call",
          "strike": 95.0,
          "bid": 6.10,
          "ask": 6.30,
          "last": 6.20,
          "volume": 120,
          "open_interest": 1400,
          "implied_vol": 0.34
        }
      ]
    }
  ]
}
```

`right` is `call` or `put`; `implied_vol` is a decimal (`0.34` is 34%) and is
read, not solved. The offline importer validates this shape, the canonical
`options:<entity>:<capture ISO>` id, and the `sha256:` raw hash before writing;
the same snapshot is idempotent and differing content for an existing id is
refused without a write. `docs/ANALYSIS.md` defines how the snapshot is
selected and which metrics are read from it.

A `short_interest` observation stores one offline short-interest snapshot in
`value`. The row id is `short_interest:<entity>:<settlement_date>`, `source`
names the import path, and `raw_hash` is the SHA-256 of the canonical `value`:

```json
{
  "settlement_date": "2026-02-13",
  "short_interest_shares": 1250000,
  "float_shares": 5000000,
  "days_to_cover": 2.5
}
```

`settlement_date` is an ISO date on or before the UTC date of `published_at`;
`short_interest_shares` and `float_shares` are positive integers no greater
than `9223372036854775807` (`2**63 - 1`, keeping the ratio finite) and
`days_to_cover` is a finite positive number. The offline importer validates
this shape, the id, and the `sha256:` raw hash before writing; malformed JSON
(including an over-long integer literal) is refused with exit 2. The same
snapshot is idempotent and differing content for an existing id is refused
without a write. `docs/ANALYSIS.md` defines the as-of read.

A `sentiment` observation stores one imported row in `value` (`source`, `published_at`,
`score`, `credibility`, and extra fields). Its id is `sentiment:<entity>:<sha256 hex of
canonical row JSON>`, `source` is import provenance (default `import`), `published_at`
is the row timestamp, `observed_at` is import time, and `raw_hash` is `sha256:` plus that
digest. Identical content re-imports unchanged; different content gets a new id.
`docs/ANALYSIS.md` defines import and read.

### `thesis`

A belief with explicit assumptions, catalysts, risks, and falsifiers. A thesis
is not a prediction; it is the reasoning that predictions test.

### `prediction`

An ex-ante forecast. It is immutable once written. The only allowed mutation is
attaching an `outcome_id` after the outcome is known.

### `outcome`

The ex-post realization, with its source and optional score.

### `persona`

A structured taste profile: dimension vector, feature weights, rules, and
version. Personas are priors, not prompt role-play.

### `review`

A debrief: attribution weights, calibration, and lessons.

### `feature_value`

Point-in-time materialized features. The primary key is
`(entity_id, as_of, name, version)`. Reads return the latest materialization at
or before the requested time, so a later restatement cannot leak into an earlier
view. `features_hash` identifies the vector; `source_hash` points at the input
snapshot.

Read, write and trace a vector from the terminal (no feature math is computed
here; `--features` is a declared JSON object of `name -> value`, while
`--from-store` computes the vector from observations visible at `--as-of`):

- `janus features materialize --entity-id ID --as-of ISO --features FILE
  [--version v1] [--source-hash H] [--allow-revision] [--json]` stores the
  vector and prints `features_hash`, `source_hash` and the normalized as-of
  stamp. The same call twice with the same `--source-hash` is idempotent: same
  `features_hash`, no new rows and no rewritten provenance. Different values —
  or the same values under a different `--source-hash`, because a vector's
  provenance is part of what it stores — for the same
  `(entity_id, as_of, version)` exit `1` with the `FeatureConflict` line naming
  the entity, as-of, version and both hashes, and leave the stored vector
  untouched: a vector must not end up naming an input snapshot it was not
  computed from. A vector rewritten before this rule existed has already lost
  its old `source_hash`; nothing invents one back. `--allow-revision` is the only way to overwrite, and
  it is an explicit rewrite, never a silent one: a name the new payload does
  not carry is deleted, so the stored rows always match the `features_hash`
  and `source_hash` the vector reports.
- `janus features show --entity-id ID --as-of ISO [--version v1]
  [--names a,b] [--json]` prints the latest vector at or before the stamp with
  `features_hash`, `source_hash` and `as_of`. An unknown entity, or a name in
  `--names` that the vector does not carry, exits `1` with `not found: ...`;
  an empty object is never printed as a success. The MCP tool
  `janus_feature_values` (required `as_of`, optional `names` list) returns the
  same payload, trimming/deduplicating names and ignoring blanks; no vector at
  the cut or a requested name absent from the selected vector is refused as
  `feature_not_materialized`.
- `janus features history --entity-id ID --name NAME --as-of ISO
  [--version v1] [--limit 100] [--json]` returns rows at or before the cut,
  newest first, each with its `features_hash` and `source_hash`. The order is
  total, not "ties by name": `feature_value`'s primary key is
  `(entity_id, as_of, name, version)` and this query pins entity, name and
  version, so one `as_of` cannot appear twice and there is no tie to break.
  Two runs with the same flags print identical JSON. An empty cut exits `1`
  with `not found: ...`. The MCP tool `janus_feature_history` (required
  `as_of`, optional `limit`/`offset`) returns the same newest-first row objects
  in a paginated envelope with `has_more`; an offset past the tail is a legal
  empty page, while no rows at the cut is refused as
  `feature_history_not_found`, and `limit`/`offset` outside their bounds are
  refused as `limit_out_of_range`/`offset_out_of_range` without clamping.

Exit codes: `0` success; `1` conflict, not found, or unknown version; `2` an
argument error — a naive `--as-of` without an offset, a missing or non-JSON
`--features` file, and the like.

### `feature_catalog`

Metadata about a feature set, one row per `(name, version)`: `description`,
`owner`, `lineage`, `freshness_slo_s`, `deprecated_at`, `recorded_at` and
`record_digest`. Values are not duplicated here — the numbers stay in
`feature_value` — so a catalog row never restates a payload. Migration `20`
(`feature_catalog`) adds the table and an index on `recorded_at`.

`lineage` is canonical JSON, a non-empty array of source objects such as
`[{"source": "tiingo:prices", "as_of": "…", "source_hash": "…"}]`.
`record_digest` is the sha256 of the other fields as canonical JSON
(`sort_keys=True`, `separators=(",", ":")`), so it changes whenever any field
does, `recorded_at` included. The row is not an append-only ledger: a field may
be revised when the caller passes the current digest as `expect_digest`, and a
change without it is a `CatalogConflict` naming the changed fields rather than a
silent overwrite. Three rules constrain the revision:

- `recorded_at` is monotonic — an update whose stamp is earlier than the stored
  one is a `CatalogInputError`, because visibility is read off that field and a
  backwards move would leak a later registration into an earlier view. An
  unchanged row is the one exception: it is a no-op and returns before this
  check, so a replay with any stamp writes nothing.
- `deprecated_at` is final at the value it was first set to; changing it to a
  different stamp is a `CatalogInputError`, and so is clearing it.
- The two clocks must not cross. A row is visible only where
  `recorded_at <= as_of < deprecated_at`, so a stamp at or after the row's own
  deprecation stamp would hide an already published row at every clock — and the
  two rules above would then refuse both ways back. An explicit `recorded_at`
  at or after `deprecated_at` is a `CatalogInputError`; an edit that repeats the
  final `deprecated_at` with the default `recorded_at=utcnow()` keeps the stored
  read clock instead of moving it forward, which is what makes the documented
  edit path ("pass the current digest and the same stamp") safe. A new row whose
  deprecation stamp is not after its `recorded_at` is refused for the same
  reason.

Re-recording the same content is a no-op whatever stamp the caller supplies: it
returns the stored digest and writes nothing, so a retry with the default
`recorded_at=utcnow()` does not conflict. `name` and `version` are trimmed
before they are stored, so a padded key cannot create a second row.

Two clocks, both the caller's `as_of`:

- **Visibility.** A row is visible only once `recorded_at <= as_of`, so a
  registration never leaks backwards into an earlier view. `catalog()` reports
  the number of rows the clock hid as `hidden`, which is how "the catalog is
  empty" and "the clock filtered everything" stay distinguishable.
- **Deprecation.** `deprecated_at` moves from `NULL` to a timestamp exactly
  once; a later `record(deprecated_at=None)` and a change to a different stamp
  are both `CatalogInputError`, because a retired feature must not be revived by
  an edit and moving its stamp later would resurrect it in between. The timestamp takes effect at
  itself: at `deprecated_at` the row is already gone from `catalog()` and
  `entry` refuses it.

Freshness is a policy, not a warning. `last_computed_at` is the maximum
`computed_at` across entities for that `(name, version)` at or before the read
clock, taken in one grouped query rather than one per entry; a materialisation
stamped after the clock is not selected, so `age_seconds` cannot be negative.
`age_seconds` is the distance from it to the clock; `stale` is true when the feature was never
materialized or when the age exceeds `freshness_slo_s`. A plain listing carries
the flag and never fails on it; only `--require-fresh` turns staleness into a
refusal.

From the terminal:

- `janus features catalog --as-of ISO [--json]` lists the entries visible at the
  stamp, ordered by `(name, version)`, with `hidden` and a `catalog_hash` over
  the entries. Two runs on the same store and clock print identical bytes.
- `janus features entry NAME [--version v1] --as-of ISO [--require-fresh]
  [--json]` prints one entry with its lineage and freshness.

Exit codes: `0` success; `2` an input error — a naive `--as-of` without an
offset, an empty `description`/`owner`/`lineage`, a non-positive SLO; `3` a
domain state — unknown name, unknown version, deprecated, or stale under
`--require-fresh`. The MCP tool `janus_feature_catalog` (required `as_of`) and
the `janus://features` resource return the same payload as `janus features
catalog --as-of ISO --json`; `janus features entry` is exposed as
`janus_feature_entry` (required `as_of`) with the same payload, `janus features
show` is exposed as `janus_feature_values` with the same payload, and `janus
features history` is exposed as `janus_feature_history` with the same
newest-first rows in a paginated envelope.

### `audit_entry` / `audit_meta`

`audit_entry` is the append-only hash chain over recorded events. `seq` is the
monotonic position, `kind` is one of `prediction`/`outcome`/`share`/`override`/
`portfolio_event`/`comment`/`thread`,
`ref_id` points at the source row, `recorded_at` is the event time, `payload` is
the canonical JSON that was audited, and `prev_hash`/`entry_hash` are the
SHA-256 links. UPDATE and DELETE are rejected by the `audit_entry_no_update` and
`audit_entry_no_delete` triggers; the chain only grows. Migration v9 adds the
table and triggers.

`audit_meta` stores chain-format metadata; `chain_format_version` records the
hash framing (length-prefixed parts) used by the rows. The framing is part of
the on-disk format: changing it requires a new version marker and a migration,
and `AuditChain` raises `UnsupportedChainVersionError` rather than reporting a
hash mismatch. Migration v15 adds the table and seeds version `1`.

### `watchlists` / `alert_state`

`watchlists` stores a named list of entity ids as a JSON array; saving the same
name replaces that list. `alert_state` is the append-only record of emitted
alerts: `kind`, `entity_id`, `fired_at`, the citation ids that justified the
alert, the explanation, and `recorded_at`. A unique
`(kind, entity_id, fired_at)` key makes replay idempotent, and triggers reject
UPDATE and DELETE. `evaluate_alerts` is a pure read at `as_of`: it derives
candidates from observations, conflict groups and thesis lifecycle transitions
visible at that boundary, drops any candidate whose citations do not resolve at
that boundary, and applies the rule's cooldown against the newest recorded
alert. A `thesis_change` alert is the latest visible transition, stamped at the
transition's own time and citing its evidence observations; a thesis with no
recorded transition contributes no alert, and a later row-status write cannot
rewrite an earlier answer. `record_alerts` is the only
write and defaults `recorded_at` to the newest alert time, never to the wall
clock, so the same batch records identically twice. Migration v18 adds both
tables.

### `threads` / `comments`

A review thread attaches to a `thesis`, a `forecast` (prediction) or a `claim`;
because there is no standalone claim table, a `claim` reference resolves against
either a thesis or a prediction. `comments` stores the immutable body, author,
time and reference, and triggers reject UPDATE and DELETE. Resolving a thread
sets `resolved_at`/`resolved_by`/`decision` once; a second resolution raises
`ThreadAlreadyResolvedError`, and later comments do not move the resolution.
Threads and comments are also written to the audit chain as `thread` and
`comment` entries. A comment or resolution may not predate its thread's
`created_at`. `threads_as_of` requires a non-empty `ref_id`, hides comments
newer than `as_of`, and reports a thread resolved after `as_of` as still open.
Migration v18 adds both tables.

### `share_request` / `share_audit`

`share_request` stores a pending, approved, or rejected share payload with its
`as_of`, snapshot hash, requester, approver, and signed envelope. The envelope
is bound to the request id and records the approver and approval time inside the
signature. `share_audit` is append-only: database triggers reject UPDATE and
DELETE, and every request, approval, and rejection records an actor and
timestamp. Migration v12 adds both tables.

### `calibration_version`

One pinned calibrator version per manual recalibration run (`janus calibration
recalibrate`, #42). A row stores `digest` (SHA-256 over the window, the settled
evidence rows, and the fitted Platt map), `as_of`, `window_start`, `window_days`,
`half_life_days`, `min_effective`, `samples`, `effective_samples`, the fitted
`a`/`b`, and the evidence `prediction_ids` as JSON. The table is append-only and
keyed by `digest`, so re-running the same window adds nothing (`status:
unchanged`), changed samples add a new row, and database triggers reject UPDATE
and DELETE. A failed run writes no row, so the previous calibrator stays current.
Migration v19 adds the table.

### `ingestion_run` / `ingestion_dead_letter`

`ingestion_run` records one scheduler run: source, start/finish, status, counts.
`ingestion_dead_letter` records an entity that exhausted its retries; `replay`
stamps `replayed_at` after a successful retry.

### Source health

`janus sources health --as-of <ISO> [--json]` scores each source from the
`ingestion_run` rows that finished at or before the clock: a run counts only when
`finished_at` is set and no later than `as_of`. A run that started before the
clock and finished after it was still in flight, so its counts are facts that did
not exist at `as_of`; it is skipped exactly like a `running` one. Runs still
`running`, runs with no `finished_at` or one after the clock, and runs with
unparseable `counts`, are never scored: a source with no usable completed run is
reported as `insufficient data`, not `0` or `100`.

`score = 100 × (0.5·recency + 0.3·reliability + 0.2·availability)`, where
`recency` decays linearly from 1 to 0 over 72 hours since the last successful
(`completed`, zero-failure) run, `reliability = 1 − failed/fetched`, and
`availability = 1 − failed_runs/total_runs`. `healthy` is ≥ 80, `degraded` ≥ 50,
`failing` below. The output lists every component so the score is auditable.

A completed run that fetched nothing (`counts.fetched == 0`, `counts.failed == 0`)
is **not** evidence of health: it shows the feed answered, not that it carried a
row. It never counts as a successful run, so it cannot reset
`last_success_age_hours` and cannot improve `recency`; that judgement is reported
as `empty_feed=true` in both the text row and the `--json` record rather than
being folded into the score. A source whose only completed runs are empty is
reported as `insufficient data` with `empty_feed=true` — not `healthy`, and not a
fabricated middle score.

`next_poll_interval(score, consecutive_failures)` is the backoff a caller may
apply: it starts at 300 seconds for a perfect score, grows toward 86 400 seconds
as the score falls, doubles per consecutive failure (capped at 2⁸), is clamped to
300–86 400 seconds, and returns integer seconds.

`consecutive_failures(runs, as_of=...)` is the trailing failure streak over the
same countable runs `sources health` reads. A success is the score's success
rule (`completed`, `failed == 0`, `fetched > 0`); every other countable run — a
`partial`, `failed`, or `refused` run, or an empty `completed` run — is a
failure. A source with no countable run gives `None`, never `0`.

`IngestionScheduler.poll_plan(as_of=...)` is the interval's production call site;
`janus sources poll-plan --as-of <ISO> [--db <path>] [--json]` prints its plan,
read-only (no store writes, no network, no polling loop is wired yet). One row
per known source, sorted by `source`, carries `source`, `status`, `score`,
`consecutive_failures`, `interval_seconds`, `next_poll_at`, and `due`.
`next_poll_at` is the last countable run's `finished_at` plus
`interval_seconds`, as UTC ISO-8601 (`+00:00`); `due` is `as_of >=
next_poll_at` (the boundary counts as due). The plan is recomputed from the
stored runs at every read, never cached. A source `sources health --json`
reports as `insufficient data` (no countable run, only empty completed runs, or
a source `load_runs` marks invalid) has `status=insufficient data` and null
(`n/a` in text) for every other field — never a fabricated `0`, `100`, or
300-second interval.

`janus sources poll-run --as-of <ISO> [--source NAME]... [--lookback-hours H]
--entities ... [--feed ...] [--dry-run] [--json]` is the execution companion
to `poll-plan`: it reads the same plan and runs only `due is True` rows (and
only those matching any `--source` filter) through `IngestionScheduler`, each
over `ingest_window(T, H) = [T-H, T]` (default `72` hours). A real run requires
`--entities` with at least one entity id; omitting it (or passing an empty
list) exits `2`, and `--dry-run` may omit it. It preflights every
selected adapter with `build_source()` before the first run: an unknown source
or missing provider key exits `2` naming the source, with no run or observation
written for any source. Each result reports the source, window, `status`,
`run_id`, fetch/store/failure counts, `refused`, and `refusal_code` on a licence
refusal; a refusal leaves no observation row. Exit codes are `0` when all runs
succeed or nothing is due (`no sources due` / JSON `[]`), `1` on source or
store failures, `2` on invalid input or preflight failure, and `3` on a licence
refusal (taking precedence over `1`). `--dry-run` returns the due rows
(`source`, `start`, `end`, `due`, `dry_run: true`) without constructing
adapters, making requests, or writing any row; it still opens the store to read
the plan. The command runs one pass and exits; it adds no daemon, table, or
migration.

### Macro releases and vintages (#113)

A macro value is stored as an observation whose `kind` is `macro` and whose
`entity_id` is the series id (`fred.py` writes `series_id`, `date` and `value`
into the payload). With an ALFRED vintage, one row exists per vintage: its
`published_at` is the vintage date, so several values for one (series, period)
coexist and are told apart by when the world could know them. `janus macro` is
the read surface over those rows and ingests nothing.

`janus macro calendar --from <date> --to <date> --as-of <ISO> [--series <id>]
[--json]` lists the releases in the range, one row per stored observation:
`series_id`, `release_date` (the vintage's UTC date), `period` (the row's own
date), `value`, `unit` and the `observation_id` it was read from. Rows are ordered
by `(release_date, series_id, observation_id)` and a `--series` that has no
release in the range prints an explicit
`insufficient data — no observation for <series> on <date>` line instead of
disappearing; an empty range prints one `insufficient data — no observations
between <from> and <to>` line and still exits 0.

`janus macro vintages <series_id> --period <date> --as-of <ISO> [--json]` prints
one row per vintage of that `(series, period)` in `published_at` order —
`published_at`, `period`, `value`, `revision` (the delta against the previous
vintage **of the same period**, `—` for the first) and `observation_id` — then
`value_in_force`, the number in force at `as_of`. `--period` is required because
the chain identity is `(series, period)`: one ALFRED pull writes a row per
reference period at a single `published_at`, so a chain keyed on the series alone
would report the month-over-month change as a revision. A vintage published after
`as_of` is absent, not zero, and an `as_of` earlier than every stored vintage
prints the explicit insufficient-data line naming the period and exits 0. An
unknown series exits non-zero naming the series.

Both commands take `--mode published|observed`, defaulting to `published`: the
filtered time column is `published_at` (what the world could have known) or
`observed_at` (what this system had ingested). The two differ for a backfilled
`fred` pull, whose rows carry a past `published_at` and an ingest-time
`observed_at`; the default keeps every existing answer unchanged.

Both commands are pure reads of the store at `as_of`; the same store and the same
boundary render byte-identically on a rerun.

### Model artifacts (files)

Fitted models are not rows. `ModelRegistry` writes one canonical JSON document
per artifact to `$JANUS_HOME/models/<artifact_id>.json`, named by the SHA-256 of
its content (`created_at` excluded). The document records the model card and
parameters, the feature values and hash, the data snapshot, and the code
version. Predictions reference an artifact through the existing `model_version`
column using the `version@<artifact_id[:12]>` convention; no table or migration
is added. See `docs/FORECASTING.md` for replay rules.

## Source tiers and conflicts

`core/janus/memory/conflicts.py` resolves competing observations only when both
carry an explicit `fact`/`metric`/`field` key. The policy is ordered: source
tier, observation confidence, corroborating-value count, then publication time.
Source prefixes are matched case-insensitively and treat `-` and `_` alike.
Both values stay in the report; a tie or a same-tier/same-time disagreement is
explicitly `unresolved`. Human overrides are appended to a JSONL audit with the
actor, reason, selected id, alternatives, and timestamp, never overwriting the
original observations. Override files are single-writer: appends are not locked,
so concurrent writers are unsupported, and readers skip unparseable lines and
report how many were skipped. If the recorded selection no longer belongs to the
rebuilt conflict group (for example after a restatement), the override is
reported as `stale` with `selected_id=None` rather than re-pointing the group at
a dangling observation.
## Security master and universe membership

`security` stores symbol/exchange/share-class rows with `valid_from`/`valid_to`;
the same symbol can belong to different entities in different windows.
`universe_membership` stores point-in-time index membership and joins to the
security row. `SecurityMaster.resolve()` and `members()` filter both windows, so
a universe query cannot include a delisted or not-yet-listed name. Migration v6
adds both tables.

## Corporate actions

`corporate_action` stores splits, stock/cash dividends, mergers, spin-offs, and
symbol changes with `effective_at`, source, raw hash, and payload. The ledger
returns an explicit adjustment basis: split factors and cash dividends are
applied deterministically, while merger/spin-off/symbol-change rows are flagged
as manual actions rather than silently applied. Migration v7 adds the table.

## Source spans

`source_span` stores an exact locator (`page=12;paragraph=3`, table cell, etc.),
excerpt, optional byte offsets, and a blob hash tied to an observation.
`SpanStore.citation()` refuses a missing span and returns a citation containing
source, published time, URI/hash, locator, and excerpt hash. Migration v8 adds
the table.

## Snapshot archives

`core/janus/memory/snapshot_archive.py` exports an as-of freeze as
`manifest.json` plus `observations.json` and `features.json` (and Parquet when
an optional writer is available). The manifest records row counts, per-file
SHA-256 hashes, lineage, and a content hash. `verify_snapshot` detects tampering
or missing files before `import_snapshot` writes into a fresh store. The CLI
exposes `janus archive export/verify/import`.

`janus archive verify` answers **byte integrity**; it does not claim that the
archive is point-in-time usable. A structurally valid archive whose manifest has
no `as_of` prints `ok snapshot=<hash> as_of=missing (byte integrity only)` and
still exits 0 — an archive that already carries one prints `as_of=<value>`.
Point-in-time usability is a second question: `janus archive verify
--require-as-of` (and `janus eval beliefbench --snapshot`) refuses the same
archive with the one shared message `snapshot <path> has no as_of in its
manifest: the bytes are intact, but point-in-time usability needs an as_of (a
published score needs one)` and exits 1. Usage errors (for example `--json`
without `--manifest`) are decided after the pack is loaded but before any
archive is opened, and exit 2: a malformed pack stays a data error (1), while a
corrupt snapshot can never mask the usage error. `snapshot_hash` is never recomputed for an
as_of-less archive and the manifest format is unchanged.

## Retention and redaction

`core/janus/memory/retention.py` applies source/kind retention windows and
deletes only observations whose expiration is at or before `as_of`; a dry run
reports the same counts without writing and sets `dry_run` on the result.
Rules are evaluated in order and the **first match wins**, so a broad rule
(`*:*:365`) placed first shadows every specific rule after it. `redact_value`
masks named fields at any depth — top-level columns as well as nested keys in
`value` — and `export_redacted` writes JSONL without mutating stored facts. The
CLI exposes `janus retention apply` and `janus retention export`; both reject a
naive `--as-of` so a destructive cutoff cannot silently use the host time zone.

Retention deletes observation rows but leaves their content-addressed blobs on
disk. Run `janus blob gc` afterwards when the raw documents were meant to age
out as well. Stop ingestion first: GC skips blobs modified inside
`BLOB_GC_GRACE`, but that window is a guard against the write-then-reference
gap, not a substitute for quiescing the writer. Use `janus blob gc --dry-run`
(dry-run is marked in both text and JSON) to preview `would_delete`/`would_free`
before deleting.

### Running retention on a schedule

This repository ships no daemon. `config/schedule.toml` records the wall-clock
time, an explicit IANA zone, and the rules to apply; an outside scheduler (cron,
systemd timer) calls the single entry point at that local time:

```sh
janus retention run --schedule config/schedule.toml
```

`--default-days` and repeated `--rule SOURCE:KIND:DAYS` override the file for a
one-off run. Every run pins `as_of` to the run instant in UTC, deletes only rows
whose expiration is at or before it, and emits **one** `retention_run` log line
carrying `at`, `schedule`, `timezone`, `scanned`, `deleted`, `kept`,
`by_source`, `skipped`, `skipped_ids` and `dry_run`. `skipped` counts the rows
the policy cannot age at all — no rule matched and no default is set — so a run
that deletes nothing still shows whether the policy covered the rows.

Two refusals keep a mistake out of the data: a schedule whose `at` is not
`HH:MM` or whose `timezone` does not resolve exits 1 before the store is
touched, and a policy with no rules and no default exits 1 instead of treating
"no policy" as "keep everything silently". `--dry-run` reports the same counts
and leaves every row in place. The configured time and zone document when the
external scheduler should fire; they are validated here, not enforced.

The same file may declare an optional `[audit_checkpoint]` table (`at`,
`timezone`, `out`, optional `key_id`) for `janus audit checkpoint --schedule`.
`out` resolves relative to the schedule file; `--dry-run` reports the head and
`as_of` without a key or a write. The signing key path is not stored in the
table (use `--key` or `JANUS_AUDIT_KEY`). A missing table, unknown key, or
invalid `at`/`timezone`/`out`/`key_id` exits 2 before touching the store.

Rule values are typed, not coerced. A rule's `source` and `kind` must be
strings, `kind` must name a known observation kind (`price`, `fundamental`,
`news`, `macro`, `filing`, `sentiment`) or the `*` wildcard, and both `days`
and `default_days` must be non-negative integers. A rule that could never match
is refused at load time with its rule index and the offending value, rather
than silently keeping its rows forever.

## Maintenance

`core/janus/memory/maintenance.py` wraps `PRAGMA integrity_check`,
`PRAGMA foreign_key_check`, the SQLite backup API, `VACUUM`, and per-table row
counts. The CLI exposes `janus db check|backup|verify|restore|vacuum|stats`;
backups are written through SQLite's online backup API so the copy is consistent.

A backup writes to a sibling `<target>.tmp` and `os.replace`s it onto the target
only after the SQLite backup commits and closes. The target path is never opened
or truncated before completion, so an interrupted backup leaves either the
previous complete file (with `--force`) or no target at all — never a readable
partial database at the restore path. The live store is refused as its own
target, because replacing it would discard the connection the copy is reading
from. The temporary is floored to `0600` before the rename, and a replace that
fails removes it along with any `-wal`/`-shm` it left, so a reported failure
does not leave a world-readable copy of the whole store behind. If the process
is killed mid-backup, delete the leftover `.tmp` before retrying.

### Verify and restore

A backup is only a backup once it has been restored. `janus db verify <backup>
[--json]` opens the file **read-only**, runs the integrity and foreign-key
checks, and reports `ok`, `integrity`, `foreign_key_errors`, the backup's
`schema_version`, the running code's `code_schema_version`, `future_schema` and
`bytes`. It never applies a migration: an older schema is still a valid backup,
while a backup newer than this build is reported with `future_schema: true`.
A missing or truncated file is the same named, `ok: false` report rather than a
traceback, and the command exits 1.

`janus db restore <backup> --to <path> [--force]` refuses unless the source
verifies, refuses a source whose schema is newer than this build, refuses when
the source and destination are the same file, and refuses a non-empty
destination without `--force`. It copies through a sibling
`<path>.restore.tmp`, verifies that copy, and only then `os.replace`s it onto the
destination, so a corrupt source or an interrupted copy leaves an existing
destination byte-identical. The report names both paths, the byte count and the
schema version.

Both replace paths move stale `<path>-wal` and `<path>-shm` siblings aside to
`<path><suffix>.replace.held` before the rename, and put them back if the
rename fails. A WAL is replayed by page number, not by database identity, so
leaving an old sidecar next to a new main file would apply the old frames to
the restored pages; the destination is being discarded anyway, so a *successful*
replace drops the held copy with its uncommitted tail. A failed one restores
it, because that held file is the only copy of the destination's committed
tail. A held name left behind by an interrupted replace is refused rather than
overwritten — move it aside by hand before retrying; a replace that reads it
can never be the one that deletes it.

The restore replaces the file on disk; it does not coordinate with a process
that still has the old inode open. Close any `janus serve`, scheduled brief, or
long-running CLI writer before restoring, then reopen the store so it applies
any pending migrations.

## Transcripts

`transcript` and `transcript_turn` store one earnings call per JSON document:
the call's entity, source, publish/observe timestamps, content hash, and ordered
speaker turns with section, role, citation locator, and excerpt hash.
`TranscriptStore.turns()` filters `published_at <= as_of` and orders by publish
time, transcript id, then turn ordinal; a missing call raises
`TranscriptNotFoundError` instead of returning an empty list. The CLI exposes
`janus transcript import` and `janus transcript turns`. Migration v13 adds the
tables. See `docs/TRANSCRIPTS.md`.

`consensus_point` stores one content-addressed row per estimate or guidance
point: entity, source, kind (`estimate`/`guidance`), metric (`eps`/`revenue`),
period, publish and observe timestamps, value or low/high range, and the
blob/payload hashes. `ConsensusStore.latest()`, `require()` and `history()` take
`as_of` plus `mode`, mirroring the as-of table below: `published` (the default)
filters `published_at <= as_of`, `observed` filters `observed_at <= as_of`.
`require()` raises `ConsensusNotFoundError` instead of returning an empty list,
and an unknown mode is rejected before the query runs.
`revision()` compares the last two points on the same clock and
`surprise()` scores an actual against the current estimate. Migration v14 adds the
table with one lookup index and one index per clock. See `docs/CONSENSUS.md`.

## Factor exposures

`janus factors exposure --input <csv> --as-of <ISO>` reads a long panel with the
header `date,symbol,close,volume` and computes a cross-sectional exposure panel
in memory; it writes nothing. The panel holds three families from
`analysis/factors.py`: `momentum_63` (63-session simple return), `low_vol_63`
(negated annualized 63-session realized volatility), and `liquidity_21` (mean
dollar volume over 21 sessions, in millions).

For each name the panel reports the raw value, the winsorized value, and the
cross-sectional z-score. Winsorization clips the raw cross-section at its 5th
and 95th percentiles when there are at least five names; with fewer names it is
skipped and the panel says `winsorized=false`. Standardization uses the
population standard deviation (`ddof=0`), and a zero-variance cross-section is
an error rather than a column of zeros. The `factors_hash` covers the sorted
`(symbol, factor, z)` values, so the panel is addressable by digest.

Only sessions at or before `--as-of` are used. If any name has less history than
the longest factor window plus one session, the whole panel fails with a named
`insufficient data` error; names are never silently dropped from the
cross-section.

## Earnings quality from as-filed fundamentals

`janus fundamentals quality <entity> --as-of <ISO> [--periods N] [--json]` reads
the `kind=fundamental` observations that `data.sec_edgar` stores and computes
net margin per quarter, its stability, and restatement flags. The read path
issues no network request and writes nothing.

**Vintage selection.** For each `(concept, period_end)`, only observations with
`published_at <= as_of` are candidates and the latest filing wins. A restatement
filed after `as_of` is therefore invisible: the same stored rows answer
differently on different clocks. Revenue prefers `Revenues` over
`RevenueFromContractWithCustomerExcludingAssessedTax` when both exist, and net
income is `NetIncomeLoss`.

**Metrics.** `margin = net_income / revenue`, reported with the revenue
observation's id and filing date. `margin_stability` is the population standard
deviation (`ddof=0`) of margin and requires at least three periods. A period
with net income but no revenue is printed as `excluded <period_end> Revenues
missing`, stability reports `on 3 of 4 periods`, and the command exits 3 with
the named period rather than silently dropping it. A zero revenue is `invalid
input`, never `inf` or `NaN`.

**Cash quality.** Operating cash flow uses the same cut-visible vintage rule:
for each margin period, `NetCashProvidedByUsedInOperatingActivities` is
preferred over `NetCashProvidedByUsedInOperatingActivitiesContinuingOperations`,
and the latest visible filing of the chosen concept wins. A zero reported value
is a real value and is used as filed; a period with no visible cash-flow fact
gets `operating_cash_flow: null` rather than a fabricated number. Each
`cash_quality` row aligns with a margin row in `periods` and carries
`period_end`, `operating_cash_flow`, `accruals`, `cash_conversion`, and
`reason`:

- `accruals = net_income - operating_cash_flow` (null when cash flow is null).
- `cash_conversion = operating_cash_flow / net_income` only when
  `net_income > 0`; otherwise it is null with a `reason`
  (`net income non-positive`). A missing cash-flow fact leaves all three fields
  null and sets `reason` to `operating cash flow missing`.
- `cfo_coverage` is `covered/total` over the margin rows in `periods`: periods
  with a non-null `operating_cash_flow` divided by `len(periods)`. A period
  missing cash flow stays in `periods` and does not trigger exit 3; only the
  existing missing revenue/net income or too-few-periods cases do.

**Restatements.** Every `(concept, period_end)` with more than one visible
vintage produces a row with both values, both observation ids, both filing
dates, the delta, and the percentage delta; this includes both operating
cash-flow concepts. Rows are ordered by `(concept, period_end, first_filed)`
and follow the same `published_at <= as_of` cut, so a CFO restatement filed
after `as_of` is invisible. The footer carries the entity, the `as_of` used, and
a `quality_hash` over the margin, restatement, and cash-quality rows plus
`cfo_coverage`, so a snapshot is addressable without re-deriving it.

## Feature drift and the SLO gate

`janus features slo --policy <policy.json> --input <rows.csv> --as-of <ISO>` reads
rows with the `feature_value` shape (`feature,version,entity_id,as_of,value`) and
computes four signals per `(feature, version)`:

- `psi` — Population Stability Index. Bin edges are the reference window's
  quantiles at `k/5` for `k = 1..4`; bins are right-closed (`(-inf, e1]`,
  `(e1, e2]`, …, `(e4, +inf)`). Each window's share is clamped up to `1e-6`
  before `Σ (cur - ref) · ln(cur/ref)`, so an empty bin is a large finite
  number, never `inf`.
- `ks` — the two-sample Kolmogorov–Smirnov statistic on the empirical CDFs. No
  p-value is computed; thresholds come from the policy.
- `coverage` — distinct entities in the current window over the policy's
  declared `universe_size`.
- `age_hours` — hours between the current window and the reporting clock.

A window is the set of rows sharing `(feature, version, as_of)`. The **current**
window is the latest one at or before `--as-of`; the **baseline** is the
earliest window before it. `--as-of` is therefore both the window selector and
the freshness clock, and the same rows produce a different verdict on a
different clock. A baseline with fewer than ten values is refused: quantile
edges over four points are not a distribution.

The policy has exactly `psi_max`, `ks_max`, `coverage_min`, `max_age_hours`, and
`universe_size`; a missing or unknown key is an error. Breaches are reported as
`promotion blocked — <feature> <version> (...)` and the command exits 3. The
footer names the policy path and its SHA-256, the `as_of` used, each pair's
baseline and current stamps with row counts, and a `drift_hash` over the sorted
metrics, so a verdict can be cited without pasting the input.

### `feature_promotion` and `janus features promote`

`feature_promotion` is the append-only promotion ledger added by migration `25`.
Each row records `feature`, `version`, `decision`, `as_of`, `policy_path`,
`policy_sha256`, `drift_hash`, `recorded_at` and `record_hash`, with a surrogate
`id` and `UNIQUE (feature, version, as_of)`. `UPDATE` and `DELETE` are rejected
by the `trg_feature_promotion_no_update` and `trg_feature_promotion_no_delete`
triggers (`RAISE(ABORT, 'feature_promotion is append-only')`), and an index on
`(as_of, feature, version)` serves the listing order. `record_hash` is the
SHA-256 of the canonical JSON (`sort_keys=True`, `separators=(",", ":")`) over
every column above except `record_hash` itself (the surrogate `id` is
included), so a stored row can be verified without trusting the database.

`janus features promote --feature NAME --version VER --policy POLICY --as-of T
[--apply] [--db] [--json]` first resolves the catalog entry at `T` (unknown
name/version and deprecated entries exit `3`). It reads only rows already in
`feature_value` with `name = feature AND version = version AND as_of <= T`,
parses each `value` as a finite JSON number (non-numeric or non-finite values
are a `DriftDataError`, exit `3`), builds `DriftRow`s and calls
`drift.evaluate(..., as_of=T)` unchanged — no CSV import, no re-materialization
and no rows after the cut are read. A naive `--as-of` or a missing/invalid
policy exits `2`; insufficient samples, missing rows and catalog refusals exit
`3`.

- A breach prints the same `blocked_lines` and `decision: blocked`,
  `breached: true`; it exits `3` and writes nothing even with `--apply`.
- A pass without `--apply` prints only `decision: would_promote` (JSON
  `decision: "would_promote"`) and exits `0` without writing.
- A pass with `--apply` appends one `decision="promoted"` row and prints its
  `id` and fields (JSON object); `recorded_at` is the current UTC time and
  `as_of` is stored in full-precision UTC form (`+00:00`, microseconds kept).
  Before appending, `record()` re-derives the gate from `verdict.report.breached`
  and recomputes the report's `drift_hash` instead of trusting the caller-supplied
  `PromotionVerdict` fields; a forged or mismatched verdict is refused with
  `PromotionError` and no row is written. Repeating the same
  `(feature, version, as_of)` with the same `policy_sha256` and `drift_hash`
  returns the existing row without inserting another; a different policy hash or
  drift hash exits `3` with a conflict and leaves the existing row unchanged.
- `janus features promotions [--feature NAME] [--db] [--json]` lists recorded
  rows ordered by `(as_of, feature, version, id)`; the ledger has no update or
  delete command.

The promotion gate is intentionally separate from the drift evaluator:
`janus.analysis.drift` stays pure and store-free, while
`janus.analysis.feature_promotion` owns the catalog check, the cut read and the
append-only record.

## As-of semantics

There are two questions, and two modes:

| Mode | Question | Time column |
| --- | --- | --- |
| `published` | What could the world have known? | `published_at <= as_of` |
| `observed` | What had this system actually ingested? | `observed_at <= as_of` |

Both modes respect the fact's validity window:

```sql
SELECT * FROM observation
WHERE entity_id = ?
  AND <time_column> <= :as_of
  AND (valid_from IS NULL OR valid_from <= :as_of)
  AND (valid_to IS NULL OR valid_to > :as_of)
  AND (:snapshot_id IS NULL OR snapshot_id = :snapshot_id)
ORDER BY <time_column> ASC, id ASC
LIMIT :limit OFFSET :offset;
```

Future rows may exist in the database; they are simply excluded. `test_asof.py`
is the guardrail, and `test_asof_hypothesis.py` generates adversarial windows.

The `observed` mode is intentionally different: it can include a row whose
publication timestamp is in the future if the system ingested it early. That is
a data-quality anomaly, not a license to use future knowledge; the published
mode remains the default.

## Encryption at rest

Free-text columns in `thesis` (`statement`, `assumptions`, `catalysts`,
`risks`, `falsifiers`), `prediction.target` and `outcome.realized_value` are
sealed with AES-256-GCM under the data key named by the row's `key_id`. The data
key is wrapped by the master key (KEK) and stored in `encryption_key`;
`key_id IS NULL` means the row predates migration. Rotation progress lives in
`encryption_rotation(target, last_rowid)`, so an interrupted rotation resumes.
Ids, timestamps, statuses, numbers and hashes stay plaintext, which keeps `as_of`
filtering, ordering and pagination independent of ciphertext. Each ciphertext is
bound to `<table>.<column>:<row id>`, so a value moved to another column or row
fails authentication. Blobs stay content-addressed by the plaintext SHA-256
(`raw_hash`/`raw_uri` unchanged) while their contents are sealed. Full key
hierarchy, migration and recovery: `docs/adr/0005-encryption-at-rest.md`.

## Immutability

- `observation` uses `INSERT OR REPLACE` for safe re-ingestion.
- `thesis` status may change; the original statement and falsifiers stay.
- `prediction` has one mutation path: `attach_outcome`.
- `outcome`, `review`, `alert_state` and `comments` are append-only.
- `threads` has one mutation path: the first resolution; later comments are new rows.

## Why three timestamps

Using only `fetched_at` creates lookahead bias: a backtest would see data that
was ingested later but not available at the simulated decision time. Using only
`published_at` loses ingestion reality. Keeping both lets you answer two
different questions:

- What could have been known at time T? (`published_at <= T`)
- What did this system actually know at time T? (`observed_at <= T`)

## Decision audit bundles (#48)

A decision is only auditable if every component that produced it can be
recovered from one artifact, later, without the originating database.
`janus review audit --decision <prediction id> --as-of <stamp> --json` emits
exactly that artifact (`core/janus/review/audit.py`).

The bundle always carries the same six component keys:

| Key | Row | Timestamp used for the as-of cut |
| --- | --- | --- |
| `thesis` | row named by `prediction.thesis_id` | `thesis.as_of` |
| `evidence` | `observation` rows for `thesis.entity_id` | `published_at` |
| `forecast` | `prediction` row `decision_id` | `prediction.as_of` |
| `outcome` | row named by `prediction.outcome_id` | `outcome.realized_at` |
| `review` | latest `review` for the prediction | `review.created_at` |
| `signature` | none yet | — |

Top level: `as_of`, `decision_id` and `digest`. The schema has no
`knowledge_time` column, so the bundle does not invent one: each component
keeps its own timestamp, and a component the world could not have known at
`as_of` is recorded as `null` (never dropped). Evidence uses `published` mode
with the validity window, i.e. exactly `query_observations_as_of`.

`as_of` is a UTC instant, not a spelling: `+00:00` and `-08:00` forms of the
same moment select the same evidence, because the store query receives the
normalized instant rather than the caller's text.

`digest.components` hashes the canonical JSON of `as_of`, `decision_id` and the
six components (sorted keys, no whitespace, no NaN), so a bundle relabelled to
another decision or backdated cannot verify; `digest.parts` holds the hash per
component. `verify_bundle(bundle)` checks that all six keys are present — an
absent key is refused even when the component was legitimately `null` — then
recomputes both digests and returns `(False, "<key>")` for a tampered
component — a refusal, not an exception — so a stored bundle can be checked
offline by a third party. The bundle is integrity-checked, not signed: no
signing key material lives in the repository, so `signature` stays `null`.

`as_of` must be timezone-aware. A decision whose `prediction.as_of` is later
than `as_of` raises `AuditError("decision not yet known at <as_of>")`, and a
decision that predates its own thesis raises
`AuditError("thesis not yet known at <as_of>")`; a decision with no
`prediction` row, or whose thesis row is gone, raises
`AuditError("missing: <key>")`. When the outcome or the review is not yet
visible at `as_of`, the component is `null` and the forecast payload's
`outcome_id` is masked to `null` too.

### Dialect translation for v2+ (#829)

`#773` can apply `MIGRATIONS[0]` because v1 happens to be dialect-clean. The
later migrations are not: they use `INTEGER PRIMARY KEY AUTOINCREMENT`,
append-only triggers whose body is `SELECT RAISE(ABORT, '<table> is append-only')`,
`INSERT OR IGNORE`, and a bare `DROP TRIGGER IF EXISTS <name>` before v22's
delete guard. `janus.memory.postgres_ddl.translate(sql)` rewrites those shapes —
an identity column; a PL/pgSQL function plus a trigger that calls it, dropping
SQLite's `IF NOT EXISTS` (PostgreSQL has no such `CREATE TRIGGER` clause;
migrations run once under the version table); a `WHEN` guard without a subquery
kept on the trigger, while a guard containing a subquery (v22's prune guard) is
moved into the trigger function body; `INSERT OR IGNORE` as
`ON CONFLICT DO NOTHING`; and `DROP TRIGGER IF EXISTS <name>` gets the table
from the matching `CREATE TRIGGER` in the same input. A trigger whose body is
not a single `RAISE(ABORT, …)` is refused rather than given a default message.
Anything it cannot express (`CREATE VIRTUAL TABLE`, `PRAGMA`, `sqlite_master`,
other `INSERT OR …` forms, an unknown `DROP TRIGGER`) raises `DdlError` with
`code="ddl_unsupported"` and the first 60 characters of the statement, so a
migration fails at the translator instead of halfway through a server. The
output targets PostgreSQL 11+ (`GENERATED … AS IDENTITY` needs 10,
`EXECUTE FUNCTION` needs 11).

It is a pure function over text: `MIGRATIONS` stays the single source of truth
for the schema, and nothing here connects to a database. `apply_migrations`
calls it for format-style connections (Postgres), splitting statements without
treating semicolons inside `--`/`/* */` comments or quoted strings as
separators; the `postgres` CI job exercises migration v1–v25 and the store
contract on both engines.
