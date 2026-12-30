# CLI

`janus` is the local surface: it runs against the SQLite store on disk, needs no
network, and never imports `dsh`. Every group below has a help page
(`janus <group> --help`) and the exit codes are the same for all of them.

Shell completion comes from Typer, so there is nothing to install beyond the
package:

```bash
janus --install-completion    # bash, zsh or fish
janus --show-completion
```

## Core loop command groups

The release exposes a broad command surface; the six below are the core
research loop. Run `janus --help` for the full surface and
`janus <group> --help` for each group's options.

| Group | What it reads or writes | Docs |
| --- | --- | --- |
| `janus thesis` | Lifecycle transitions of a thesis, cited and reversible | `docs/THESIS_LIFECYCLE.md` |
| `janus forecast` | Prediction rows, settlement, calibration-weighted combination | `docs/FORECASTING.md` |
| `janus review` | Debriefs, calibration report and drift alerts, the per-decision audit bundle | `docs/DATA_MODEL.md` |
| `janus persona` | Stored personas, calibration tournaments, and held-out evolution | `docs/CALIBRATION_DRIFT.md` |
| `janus features` | Feature catalog, materialised vectors, drift SLO gates | `docs/DATA_MODEL.md` |
| `janus beliefbench` | The BeliefBench baseline arms and their manifest | `docs/BELIEFBENCH.md` |

`janus beliefbench` is the same command as `janus eval beliefbench`; the
top-level name exists because the evaluation is a first-class loop step, not a
sub-step of `eval`.

## Narrative debriefs

`janus review narrate <prediction-id> [--as-of <ISO>] [--json]` renders a
citation-required offline narrative from a stored debrief (read-only, default
cut now). Each sentence carries its stored fact citation, the output names the
cut, and a prediction or review newer than the cut is refused with the cut
named. JSON emits `prediction_id`, `review_id`, `as_of`, and `sentences`
(`text` + `citations`).

## Calibration drift

`janus review drift --as-of <ISO> [--db PATH] [--window-days N]
[--baseline-days N] [--min-samples N] [--threshold METRIC=VALUE]...
[--regime-map FILE] [--json]` requires a timezone-aware cut. `--threshold`
repeats for `brier`/`log_loss`/`ece`; `--regime-map` reads
`{prediction_id: regime}` for settled rows and refuses unknown ids by name;
`--json` prints `DriftReport.to_dict()`. Exit `2` is malformed input, exit `3`
is `InsufficientHistory`, alerts exit `0`. See `docs/CALIBRATION_DRIFT.md`.

## Portfolio stress replay

`janus portfolio stress-replay --prices FILE --weights FILE --as-of T --start D --end D [--factors FILE] [--json]`
revalues current weights over `start <= date <= end <= as-of` with optional
factor propagation; it reads local files only and writes no store. `--factors`
is JSON `{factor: {"beta": b, "returns": {D: value}}}`. `--json` emits the full
report with `provenance` and `replay_hash`; bad input exits `2`, insufficient
history exits `3`. See `docs/PORTFOLIO.md`.

## Persona evolution

`janus persona evolve` runs the offline promotion gate and optionally writes one
versioned persona:

```bash
janus persona evolve scenarios.json \
  --incumbent base --candidate candidate.json \
  --fitness-cut 2026-01-01T00:00:00+00:00 \
  --as-of 2026-02-01T00:00:00+00:00 --apply
```

- `--fitness-cut` ends the fitting window; the gate scores only rows resolved in
  `(fitness_cut, as_of]`. A row after `as_of` is counted as `ignored_n` and is
  never scored.
- The result is `promote` only on a **strict** held-out improvement. A tie or a
  loss is `no_promotion`, and `--apply` writes nothing in that case. Without
  `--apply` the command is a dry run.
- `--apply` writes one row whose id and version derive from the candidate
  digest (`base@<digest12>`, `0.1.0+<digest12>`), with `rules["parent_id"]` and
  a `rules["evolution"]` record carrying both scores (`incumbent_score`,
  `candidate_score`) plus `heldout_delta`, `fitness_cut`, `as_of` and `seed`.
  Running the same command again is idempotent.
- Promoting an already-promoted persona keeps that shape instead of chaining
  the local segment: a second promotion writes `0.1.0+<new digest12>`, never
  `0.1.0+<a>+<b>` (not a PEP 440 version). The chain is the id
  (`base@<a>@<b>`) plus `rules["parent_id"]` on each row.
- `--json` emits one canonical, byte-identical artifact per run
  (`winner`, `decision`, `incumbent_id`, `candidate_id`, `heldout_delta`,
  `seed`, `persona_digest`, `fitness_cut`, `as_of`, `train_n`, `holdout_n`,
  `ignored_n`, `incumbent_score`, `candidate_score`, `versioned_id`,
  `versioned_version`, `versioned_digest` and `artifact_digest`); the store
  line is text-mode only. On `no_promotion`, `versioned_id`,
  `versioned_version` and `versioned_digest` name the row a promotion *would*
  have written — nothing is stored, so on that decision they are hypothetical.
- `--proposer agentdescent` runs the offline deterministic proposer over rows
  resolved at or before `--fitness-cut` and needs the optional `evolution`
  extra (absent: `error [dependency_missing]`, exit 1, with the install hint).
  `--candidate` is fixture-only and is refused with this proposer. The
  unchanged `(--fitness-cut, --as-of]` gate still decides promotion;
  `agentdescent_failed`, `agentdescent_unmappable` and
  `agentdescent_tasks_invalid` exit 2, while `promotion_conflict` stays exit 1.

## Data commands

Data commands sit outside the core loop groups because they are the write path
into the read models:

| Command | What it writes | Docs |
| --- | --- | --- |
| `janus ingest` | Observations from one shipped adapter via the scheduler | `docs/INGESTION.md` |
| `janus sources poll-run` | One pass over the sources `poll-plan` marks due | `docs/INGESTION.md` |
| `janus features materialize --from-store` | `panel:market`, `panel:sector` or a stock feature vector built from stored prices | `docs/INGESTION.md` |
| `janus options import` | One validated, point-in-time option-chain snapshot from a local fixture-shaped JSON file | `docs/ANALYSIS.md` |
| `janus short-interest import` | One validated, point-in-time short-interest snapshot from a local fixture-shaped JSON file | `docs/ANALYSIS.md` |
| `janus transcript import` | One validated transcript, optionally with its original document stored in the blob store | `docs/TRANSCRIPTS.md` |
| `janus sentiment import` | One validated batch of sentiment observations from a local JSON list | `docs/ANALYSIS.md` |
| `janus sentiment features` | Scores local `--input` or stored `--db`/`--entity` sentiment rows at `--as-of`; writes nothing | `docs/ANALYSIS.md` |

`janus ingest` takes `--source` and `--entities`, plus either an explicit
`--start`/`--end` window (`YYYY-MM-DD` for a whole UTC day, or an ISO timestamp
with an offset) or `--as-of` with optional `--lookback-hours` (default 72).
`--as-of` cannot be mixed with `--start`/`--end`. `--feed` serves RSS and
`--vintage` serves FRED. Unknown sources and missing provider keys are exit `2`;
a licence refusal is exit `3`; a dead letter is reported while the rest of the
batch is stored and the command exits `1`. `--json` emits the run summary.

`janus sources poll-run --as-of T [--source NAME]... [--lookback-hours H]
--entities ... [--feed ...] [--dry-run] [--json]` runs only the due rows of
`sources poll-plan` over `[T-H, T]`. A real run requires `--entities` with at
least one entity id; `--dry-run` may omit it. Every selected adapter is
preflighted before the first run; `--dry-run` constructs no adapter and writes
nothing, and no due source exits `0` with `no sources due` or JSON `[]`.
Invalid input and preflight failures exit `2`, a licence refusal exits `3`
(taking precedence over source/store failures), and source or store failures
exit `1`.

`janus options import --input PATH --db PATH [--source NAME] [--json]` reads
one option-chain document, validates `kind`, `entity_id`, `id`, timestamps,
`value` shape and `raw_hash`, then writes one observation. The same snapshot is
idempotent; a different document with an existing id is refused without a
write. Invalid input exits `2` and names the field; `--source` overrides the
document's source.

`janus options greeks --entity ID --as-of T [--max-age-hours 96] [--rate 0.0]
[--dividend-yield 0.0] [--db PATH] [--json]` selects the newest chain at or
before `T` and, for every contract, solves European Black-Scholes-Merton
implied volatility from the mid. Text output prints delta and vega; `--json`
carries delta, gamma, vega, theta and rho. It never reads the snapshot's
`implied_vol`; text output is one line per contract with snapshot provenance.
Crossed or missing quotes, no-arbitrage violations, solved IV above `3.0`, stale
snapshots and expiries at or before `--as-of` exit `3`; invalid or non-finite
`--rate`, `--dividend-yield` or negative `--max-age-hours` exit `2`;
non-convergence exits `4`. `--json` emits the exact point-in-time payload.

`janus short-interest import --input PATH --db PATH [--source NAME] [--json]`
validates and stores one short-interest snapshot (id `short_interest:<entity>:<settlement_date>`,
canonical `sha256:` raw hash); re-import is idempotent and differing content
for an existing id is refused (exit `2`). Invalid input exits `2` naming the field.

`janus short-interest features --entity ID --as-of T --db PATH [--max-age-days 30] [--json]`
reads the newest stored row at or before `--as-of` (ties by observation id)
from an existing store opened read-only, and emits the documented JSON payload.
Missing data, staleness and bad rows fail closed (exit `3`); a missing `--db` exits `1`.
`--max-age-days` must be a non-negative integer that fits in a `timedelta`; an
out-of-range flag exits `2`.

`janus transcript import SOURCE --db PATH [--document PATH] [--blob-root PATH]
[--json]` stores one parsed transcript; with `--document` it also stores the
original document bytes in the content-addressed blob store at `--blob-root`
(default `<JANUS_HOME>/blobs`) and records the document's SHA-256 as
`blob_hash` while `payload_hash`/`id` stay the payload hash. Without
`--document`, behavior is unchanged and no blob is written. A missing,
unreadable, directory, zero-byte, or empty `--document`, an empty `--blob-root`,
or a re-import of the same transcript id with a different `blob_hash` exits `2`
naming the flag or both digests, with no new row or blob on error; re-importing
the same bytes is idempotent.

`janus sentiment import --entity ID --input PATH --db PATH [--source NAME] [--json]`
validates a JSON list of `(source, published_at, score, credibility)` rows before writing
one `sentiment` observation per row with content-addressed id
`sentiment:<entity>:<sha256 of canonical row JSON>`. `--source` sets only observation
provenance (default `import`), never a row's `source`. Identical re-import keeps
`observed_at`; invalid rows exit `2` naming row and field and write nothing; `--json`
reports counts and ids.

`janus sentiment features --as-of T (--input PATH | --db PATH --entity ID) [--half-life-hours H] [--json]`
scores rows at or before `T`; store mode reads the entity's `sentiment` rows, counts future
rows in `coverage.items_dropped_future`, and matches the equivalent `--input` JSON.
`--db`/`--entity` are exclusive with `--input` and must be paired; malformed stored rows
exit `2` naming the observation id. Store mode opens the store read-only and writes nothing,
so a missing store, a foreign SQLite file or a behind-schema store exits `1` with
`store_unavailable` instead of creating or migrating a database.

`--from-store` reads observations, never the clock: the vector is built from
rows visible at `--as-of`, and too little history is an exit `2` refusal. The
same instant over the same rows is idempotent; a different vector at an
existing instant is a `conflict` (exit `1`) until `--allow-revision` is given.
`--features FILE` remains the path for a vector computed elsewhere.

`janus asof ENTITY WHEN` prints the observations visible at `WHEN`; `--json`
emits `{as_of, mode, snapshot, limit, offset, rows}` with each row's `id`,
`entity_id`, `kind`, `source`, `published_at`, `observed_at` and `value`.

## `--as-of`, and what "now" means

In these groups, every command that selects a point-in-time view takes
`--as-of`. A command that answers at no cut at all is an exception. Listed here,
with each command's reason in the manifest:

```
beliefbench
features promotions
forecast hierarchical predict
forecast hierarchical walk-forward
forecast settle
persona list
persona tournament
review debrief
thesis verify
```

`janus persona list` is the one a reader is most likely to reach for: personas
carry no as-of column, so there is no view to select. `janus review calibration`,
`janus security history`,
`janus model list`, `janus audit verify` and `janus provenance` each name their
cut too (#520–#524): a calibration number cannot move when a later settlement
lands, `security history` answers which row a symbol had at the cut (half-open:
a row starting at the cut is in, one ending at it is out), `model list` answers
which artifacts already existed, `audit verify` reports the prefix's head and
count rather than the global ones, and `provenance` refuses evidence published
after the cut (`published_at <= cut` is visible).

`janus audit verify --as-of` verifies a prefix, so `--checkpoint` and
`--require-complete` are refused together with it: a checkpoint commits a head
and "complete" has no defined meaning on a prefix. The stamp is timezone-aware
and selects the store's point-in-time view at that instant; two spellings of one
instant (`2026-02-09T20:00:00-08:00` and `2026-02-10T04:00:00+00:00`) select the
same rows. A timezone-free stamp is a usage error, never "assume UTC".

`janus persona replay` prints one held-out row for a single stored persona and
writes nothing. It opens the store read-only for the whole command: it reads a
store another Janus process still holds open (rows the writer has not
checkpointed yet are in `-wal`, and the command sees them), it never applies a
migration, and it never checkpoints the file on close. It reads a store that
already exists: a `--db` path (or the configured default) with no store behind
it is refused as `store_unavailable` with exit 1, never created. A path that
exists but does not hold a Janus store — a zero-byte file, or an unrelated
SQLite database — is refused the same way, without being migrated and without a
single byte written. A store whose schema is behind this build is refused with
`store schema version N is behind this build (M): run 'janus schema migrate
--db <path>'` instead of being migrated by the read.

```
janus persona replay --scenarios tests/fixtures/persona/evolution.json --persona p1 --as-of 2026-01-15T00:00:00+00:00
persona_id=p1 as_of=2026-01-15T00:00:00+00:00 n=4 brier=0.210287 log_loss=0.613488 score=0.789713 holdout_n=2 train_n=4 digest=1a5049191bb542b1ba92dd40bc78e846c590b6267d04e69414eeffa532b67edf
```

`score` is the existing `fitness()` on the training side, `holdout_n`/`train_n`
are the split counts at the cut, and the digest covers the fitness row plus the
persona digest, so appending a later resolution cannot move it.

The rule is executable: `docs/asof-manifest.json` lists every command path and
says either `{"as_of": "--as-of"}` or `{"time_free": "<why>"}`, and
`tests/test_asof_manifest.py` fails when the manifest and the real Click tree
disagree in either direction — a new command with no entry, an entry whose
command was renamed away, a claim of `--as-of` on a command that has no such
option, a `time_free` reason that is a placeholder, or a node the checker cannot
read as a command at all. A group whose callback is itself invocable (Typer's
`invoke_without_command`, as with `janus features --json`) is listed under its
own path, so removing `--as-of` from such a callback reddens the check.

The manifest is generated, not typed: `python scripts/gen_asof_manifest.py`
rewrites it from the live tree, and `--check` reports a stale file. Each
`time_free` reason starts with the command's own help line, so a reason cannot
describe a different command than the one it sits under.

Omitting `--as-of` uses `now`, and the output says so:

- JSON objects carry the clock they were read at (`"as_of"`), e.g.
  `janus features --json`;
- list commands (`janus thesis list`, `janus forecast list`) emit an array, so the
  cut is a filter rather than a field — pass `--as-of` when you need a fixed
  view, and the array elements keep their own `as_of`.

## JSON output

`--json` is available on every command listed here. JSON is the integration
surface, so its shape is stable and pinned by tests rather than by memory:

- `janus forecast list --json` — an array of prediction rows;
- `janus thesis list --json` — an array of thesis rows, newest first;
- `janus features --json` — `{"as_of": …, "features": [...], "hidden": n,
  "catalog_hash": …}`;
- `janus review calibration --json` — the calibration report plus a top-level
  `"as_of"` naming the cut (an ISO-8601 UTC stamp ending in `Z`); every other
  key is unchanged from the uncut report;
- `janus review drift --json` — `DriftReport.to_dict()` with `status`,
  `as_of`, windows, thresholds, slices, alerts, counts, and `digest`;
- `janus review narrate --json` — `{"prediction_id", "review_id", "as_of",
  "sentences": [{"text", "citations"}]}`;
- `janus review audit --json` — one bundle with six components and digests
  (`docs/DATA_MODEL.md`).

The key sets of the two list commands live in `tests/golden/`
(`thesis_list.json`, `forecast_list.json`) and are asserted by
`tests/test_cli_commands.py`; adding or renaming a key is an API change and has
to update the golden file in the same pull request.

## First run

`janus quickstart` initialises the store, prints the version, schema and
database path, and shows the shortest path to the console. It is idempotent: it
never overwrites an existing store, so it is safe to run again.

```bash
janus quickstart
janus quickstart --serve          # the same setup, then the local API
```

The console reads materialized feature vectors, not raw observations. To run the
whole bridge with the optional data adapter:

```bash
janus quickstart --serve --real   # ingest, materialize, serve, open the console
janus doctor                      # store counts, data extra, panels at a cut
```

`--real` checks the source before writing anything, ingests `SPY,QQQ,IWM` plus
the 11 SPDR sector ETFs, and materializes `panel:market`, `panel:sector` and one
vector per entity at the newest stored price row. A partial ingest retries the
failed entities once and still materializes from the rows that were stored, so
one flaky symbol does not leave the console empty; the summary keeps the failed
count, the dead-letter entities and the retry command. A sector below the
84-close rotation window is dropped by name and the remaining sectors still
draw; a second run that stores nothing new keeps the existing rows; a local
write failure is reported as `error [store]` and never as a source refusal.
`--skip-ingest` materializes rows already in the store. `janus doctor --json`
emits the same diagnosis for a script, and `janus doctor --as-of <stamp>` names
the panels that exist at that instant.

The same command is the first step in [docs/quickstart.md](quickstart.md).

## A full loop

The store is a file, so every command can share one with `--db` (or `JANUS_DB`).
The ids below are illustrative — the loop starts from a store that already has
a thesis, and `janus thesis list` names the ones yours holds:

```bash
export JANUS_DB=demo.db

# 1. What is believed, and since when.
janus thesis list --as-of 2026-02-01T00:00:00+00:00 --json
janus thesis status th-demo --as-of 2026-02-01T00:00:00+00:00

# 2. A forecast, recorded before its outcome exists.
janus forecast create --thesis-id th-demo --probability 0.62 \
  --model-version baseline-0.1 --features-hash fh-1 \
  --as-of 2026-02-01T00:00:00+00:00
janus forecast list --json

# 3. The outcome, then what the model should have known.
janus forecast settle pr-demo --start-price 100 --end-price 104 \
  --realized-at 2026-03-01T00:00:00+00:00
janus review debrief pr-demo --features '{"close": 104}' \
  --calibration 0.7 --lessons "trend held"

# 4. Calibration and the offline-auditable artifact.
janus review narrate pr-demo --as-of 2026-03-02T00:00:00+00:00 --json
janus review calibration --json
janus review drift --as-of 2026-03-02T00:00:00+00:00 --json
janus review audit --decision pr-demo --as-of 2026-03-02T00:00:00+00:00 --json

# 5. The feature catalog and the evaluation arm.
janus features --json
janus features catalog --as-of 2026-03-02T00:00:00+00:00
janus beliefbench --manifest /tmp/beliefbench.json --json
```

`janus demo` is the fully offline version of this loop that needs no store on
disk.

## Exit codes

| Code | Meaning | Example |
| --- | --- | --- |
| 0 | success, including an empty result | `janus features --json` on an empty store |
| 1 | a row the command needs is missing | `janus features history --entity-id X --name y --as-of …` |
| 2 | bad input, rejected before anything is written | `--as-of yesterday`, unknown `--status`, `janus review audit --decision nope`, an invalid `--regime-map` |
| 3 | a typed refusal from the data | stale catalog entry under `--require-fresh`, a breached drift policy, `janus review drift` with insufficient history |

Data and state errors are one line on stderr with no traceback. Usage errors
(`--as-of yesterday`, a missing required option) exit 2 through Typer's own
handling and print its usage block and error box instead. `--json` output is
never mixed with an error line.

## `janus share verify` does not consume; `janus share accept` does

`share verify` answers one question and writes nothing, so the same envelope
verifies twice: it prints `valid signature` (exit 0) or `invalid signature`
(exit 1) and records no state. `share accept` is the consuming path — it records
the envelope's nonce in the store, so a second use is refused:

```bash
janus share accept envelope.json --request-id share-123 [--key-id local] [--db JANUS_DB] [--revoked FILE]
```

Both commands accept `--revoked FILE`, where `FILE` is a JSON array of non-empty
key-id strings (an empty array is valid). After the signature and payload hash
check and before the nonce/approval checks, an envelope whose `identity.key_id`
is listed is refused as `revoked` and writes nothing (`share verify` prints
`revoked` and exits 4; `share accept` prints `revoked: ...` and exits 4). A
missing, unreadable or malformed `--revoked` file is a usage error (exit 2)
before the store is opened. Without `--revoked` the output and exit codes are
unchanged.

| Verdict | Exit | Meaning |
| --- | --- | --- |
| `valid` | 0 | signature, request binding and the 24h approval window all hold; the nonce is now recorded |
| `malformed` | 2 | not an envelope this version understands, a field is absent, or `expires_at` is not after `approved_at` |
| `invalid_signature` | 4 | the signature does not cover these bytes, or the envelope names another request |
| `expired` | 4 | `expires_at` is at or before the current instant |
| `revoked` | 4 | the envelope's key id is in `--revoked`; no nonce or audit row is written |
| `replayed` | 4 | this nonce was already accepted; nothing is written |

An envelope issued before the nonce and expiry fields existed is `malformed` and
must be re-issued; `accept` never adopts one silently.

## Version contract

`janus version --json` emits a stable object with `version` and
`schema_version`, so packaging and deployment checks do not parse the text
form. The text form (`janus 0.4.0 (schema 6)`) is unchanged.

## Team workspaces

`janus team` manages the file half of a shared workspace: one caller directory
per person and a read-only `verify`. It creates no account and contacts no
service.

```bash
janus team init --home ~/janus-team --name research
janus team add-caller alice --home ~/janus-team
janus team list --home ~/janus-team [--json]
janus team verify --home ~/janus-team [--json]
```

`init`, `add-caller`, `list` and `verify` are current-state commands with no
point-in-time cut. `add-caller` records the caller and names its store path;
the `janus.db` is created when the store is opened. `verify` refuses a caller
whose store is the shared `<home>/janus.db` or another caller's file, comparing
existing stores by device/inode so a hardlink is caught too. See
[Team collaboration](COLLABORATION.md) for the token registry and the per-caller
store layout.
## Regime labels, evaluation and drift

`janus regime` exposes the probabilistic regime model as research tooling. The
rule-based `regime` label remains the dashboard default.

```bash
janus regime card [--json]
janus regime evaluate --prices prices.csv [--forecasts settled.csv] \
  [--as-of 2026-02-01T00:00:00Z] [--bootstrap 1000] [--min-bin 5] [--json]
janus regime evaluate --prices prices.csv --db JANUS_DB --require-improvement
janus regime drift --prices prices.csv --db JANUS_DB [--as-of ...] [--json]
```

- `card` is time-free: it prints the static model card (features, window,
  version pinning, failure modes, promotion criteria).
- `evaluate` compares the HMM label with the rule-based label as a temporal
  calibration slice. A label's base rate is estimated only from outcomes
  realised before the forecast's own `as_of`; the paired difference carries a
  bootstrap interval. A negative or inconclusive result exits zero and is
  printed as a result; `--require-improvement` makes it a gate.
- `drift` builds the regime-sliced drift report from settled forecasts and
  names `regime_source=gaussian-hmm` and `regime_version=regime-hmm-v1`. A
  report built elsewhere keeps `caller-supplied` / `unversioned` unless the
  caller names its labeller.

`--prices` is a CSV with `date,close[,breadth]`; `--forecasts` is
`prediction_id,as_of,probability,outcome,realized_at[,horizon]`. Without
`--forecasts`, settled binary forecasts are read from the store. See
[Analysis](ANALYSIS.md#out-of-sample-evaluation) for the protocol and its
exchangeability limit.

## Related

- `docs/DATA_MODEL.md` — point-in-time columns, the audit bundle format, the
  feature catalog and materialised vectors.
- `docs/BELIEFBENCH.md` — packs, splits and the reproducibility manifest.
- `docs/CODE-TOUR.md` — where the command layer sits in the tree.
