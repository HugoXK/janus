# Scheduled daily brief

The repository ships no daemon. `config/brief.toml` records the local wall-clock
time, the explicit zone, the entities to render, where to write the output and
the run log, and optionally how many times to retry and where to deliver copies.
An outside scheduler (cron, systemd timer, launchd) calls one entry point at that
local time:

```sh
janus briefs run --schedule config/brief.toml
janus briefs status --schedule config/brief.toml
```

`janus brief <entity> --as-of <ISO>` is unchanged and remains the interactive
single-entity view.

## Contract

- `at` must be `HH:MM` in 24-hour local time. `timezone` must be an IANA zone
  (`America/New_York`) or a fixed offset (`+05:30`); a bare local time is
  rejected instead of falling back to the host zone.
- `entities` is a non-empty array without duplicates. Rendering is sorted by
  entity id, so input order never changes the output bytes.
- `output_dir` and `log` are required. Relative paths resolve against the
  invocation directory; the shipped config uses the gitignored `.janus/` tree.
- `retries` is an integer in `0..5` (default `0`) and `backoff_seconds` a finite
  number in `0..60` (default `0.0`). `true` is not read as `1`, and an
  out-of-range or non-numeric value is a `BriefScheduleError` naming the file,
  the field and the range.
- `[[brief.targets]]` entries need exactly `kind = "file"` and a non-empty
  `path`; an unknown kind or an unknown field is refused rather than ignored,
  and two targets that resolve to the same path are refused.
- Each run pins `as_of` to the run instant in UTC (or `--as-of` for a manual
  replay) and calls the same `JanusService.brief(entity, as_of)` function the
  `janus brief` CLI calls. No new renderer, no network.

## Jobs

`[brief] job` selects what one run renders. It is optional and defaults to
`brief`, so a config written before jobs existed is still valid and its output
bytes and run-log lines are unchanged.

| `job` | Renders | Needs `entities` | Output file |
| --- | --- | --- | --- |
| `brief` (default) | one brief per entity | yes | `brief-<stamp>.json` |
| `quality-report` | the per-source data-quality report | no | `quality-<stamp>.json` |
| `drift-check` | calibration drift against the configured knobs | no | `drift-<stamp>.json` |
| `thesis-alert` | the alert engine at the run instant, recorded idempotently | yes | `alerts-<stamp>.json` |

Any other value is refused with exit 2 (CLI `--job`) or a `BriefScheduleError`
naming the file and the four accepted kinds. There is no silent fallback to
`brief`: a typo must not turn a report into a brief.

The file contract is checked against the job the file *declares*:

- `entities` is required for `job = "brief"` and `job = "thesis-alert"`, and
  refused for the other two (`brief.entities is not used by job
  quality-report`), rather than silently ignored.
- The four `drift_*` keys are accepted only by `job = "drift-check"`; any other
  job that carries one is refused by name. The three `alert_*` keys are accepted
  only by `job = "thesis-alert"`, on the same rule.

`janus briefs run --job <kind>` overrides the declared job for one invocation
without editing the file. Because the override is a run-time choice, a config
that declares `job = "brief"` with `entities` can still be run as
`quality-report` or `drift-check` from a second cron entry; the override does
not re-run the file's unused-key check, and `quality-report`/`drift-check`
ignore `entities`. `--json` adds `job` for a non-brief run, and the text
output says `<job> run as_of=<stamp>`.

### `quality-report`

The document has `as_of`, `job`, `sources` and `schedule`. `sources` is sorted by
source id and each entry carries `source`, `checked`, `errors`, `warnings`,
`status` (`ok` or `error`) and `issues` (each with `code`, `severity`, `message`,
`observation_id`, `entity_id`, ordered by code then observation id). When the
store holds no observation at or before `as_of`, `sources` is empty and the
document adds `insufficient` with that cut-off — a result, not a failure.

The boundary is enforced in SQL: the entity list is
`SELECT DISTINCT entity_id ... WHERE published_at <= as_of` and each entity's
rows come from `query_observations_as_of`, so a row published after the run
instant never reaches the checks. The checks are `check_observations`'s; this job
adds no new check and does not gate the brief.

### `drift-check`

The document has `as_of`, `job`, `knobs`, `status`, `by_horizon`, `by_regime` and
`counts`. The statistics are `JanusService.calibration_drift`'s, passed the
configured knobs and copied unchanged; no score, delta or threshold is
recomputed here.

| key | range | default | meaning |
| --- | --- | --- | --- |
| `drift_window_days` | `1..365` | `30` | recent window judged for drift |
| `drift_baseline_days` | `1..730` | `90` | baseline the recent window is compared against; must be `>= drift_window_days` |
| `drift_min_samples` | `1..10000` | `20` | minimum samples per cohort |
| `drift_threshold` | `(0, 1]` | `0.05` | Brier threshold; log-loss and ECE keep the module's defaults |

`knobs.thresholds` echoes the full threshold map in use, and `counts.points` is
the module's own `recent_samples + baseline_samples` — the points the two
windows judged, not a recount by this job — while `counts.skipped` is the rows
the module skipped as non-probabilistic. `status` is `drift` when any cohort is
in drift and `ok` otherwise; a breach exits 0, because a reported breach is a
result. An empty ledger yields empty `by_horizon`/`by_regime` and `status: "ok"`
with `insufficient_sample` cohorts where the module reports them.

### `thesis-alert`

`job = "thesis-alert"` runs the alert engine at the run instant: a thesis that
went non-active, a filing, an earnings marker, a drift flag or a conflict is
written to a document and recorded, instead of waiting for someone to open the
dashboard. The engine is the contract — `ALERT_KINDS`, `evaluate_alerts` and
`record_alerts` are called, not reimplemented — so this job adds no alert kind,
no severity rule and no ordering of its own.

| key | range | default | meaning |
| --- | --- | --- | --- |
| `alert_kinds` | non-empty, distinct values of `ALERT_KINDS` | every kind | one rule per kind, in the order written |
| `alert_cooldown_minutes` | `0..10080` integer | `1440` | how long a fired alert holds its `(kind, entity_id)` down |
| `alert_min_severity` | `[0, 1]` finite float | `0.0` | candidates below this severity do not fire |

The kinds list is validated against the engine's own `ALERT_KINDS` (imported, not
copied), so a kind the engine gains is runnable here without a second list to
edit, and a kind it does not know is refused by name. `entities` is required and
becomes the `entity_ids` of every rule: the job never invents entities from the
store, so a thesis about an entity nobody listed is not alerted on.

The document has exactly `as_of`, `job`, `rules`, `alerts` and `counts`:

- `rules` follows the config order; each entry is
  `{kind, entities, cooldown_seconds, min_severity}`, and `cooldown_seconds` is
  the configured minutes `* 60` — the engine's unit, not a second knob.
- `alerts` is the engine's order, unchanged (`(fired_at desc, kind, entity_id)`);
  re-sorting here would make the document disagree with the batch that was
  recorded. Each entry is `{kind, entity_id, fired_at, citations, explain}`.
- `counts` is `{alerts, skipped_no_citation, suppressed_by_cooldown}`, the
  engine's own counters. An empty batch is a result: `alerts: []`, every count
  zero, exit 0.

After the document is built, `record_alerts(store, batch, recorded_at=as_of)`
appends to `alert_state`. The run instant is the stamp, never the wall clock, so
replaying the same `as_of` inserts `0` rows and leaves the document
byte-identical — inside the cooldown too. The cooldown only counts rows recorded
*strictly before* the instant being rendered: a row whose `recorded_at` equals
this `as_of` is the run's own earlier attempt, so it cannot suppress the batch
that wrote it. A genuinely later instant still sees it and suppresses. The number of inserted rows is `recorded`, and it lives only on
the run-log line (`job`, `alerts`, `suppressed`, `recorded`): it describes what
the store did, which legitimately differs between replays, and the document is
kept a pure function of `(store, as_of, knobs)`.

Delivery is `#418` — this job's output is the file, the log line and the state
row; it adds no transport, no retry of its own and no run history.

All three reports pin `as_of` to the run instant (`--as-of` for a replay) and
never read the wall clock, so the same store at the same `as_of` produces the
same bytes.

## Retries

A failed attempt (render or primary write) is retried up to `retries` times.
The wait before attempt `n + 1` is `backoff_seconds * 2 ** (n - 1)`, so two
retries at `1.0` wait one second and then two. The wait goes through an injected
`sleep` callable, which is how the tests assert the exact sequence without
waiting; `backoff_seconds = 0` performs no call at all.

A failed attempt writes no output file and leaves no `<name>.tmp` sibling: the
primary artefact is only ever visible complete.

It also does not advance the store. `thesis-alert` records the batch it rendered
into `alert_state`, and that record happens **after** the document is on disk,
so a run that never wrote one has recorded nothing: retrying rebuilds the same
batch instead of finding its own first attempt's rows and suppressing them, and
a run whose every attempt failed leaves `alert_state` exactly as it found it.
The `recorded` counter in the run log therefore describes a store effect that
only exists for a run with an output document, and a later healthy run at a new
instant still fires.

With `retries = 0` (the default) the run is one attempt and behaves exactly as
before, including the
`BriefRunError("brief run failed: <error>")` message; with retries configured
the message names the bound (`brief run failed after N attempt(s): <error>`).

## Output and run log

One run writes one JSON document at
`<output_dir>/<job prefix>-<YYYYMMDDTHHMMSSZ>.json` — `brief-` for `brief`,
`quality-` for `quality-report`, `drift-` for `drift-check`. A `brief` document
carries the `as_of`, the schedule summary, and one `{entity_id, brief}` entry per
entity. The file is written to a temporary path and renamed, so a partial
document is never visible.

Every attempt appends exactly one JSONL line to `log`:

```json
{"at": "2026-02-10T12:30:00Z", "status": "ok", "output": ".janus/briefs/brief-20260210T123000Z.json"}
{"at": "2026-02-11T12:30:00Z", "attempt": 1, "status": "failed", "error": "store is locked"}
{"at": "2026-02-11T12:30:00Z", "attempt": 2, "status": "ok", "output": ".janus/briefs/brief-20260211T123000Z.json"}
{"at": "2026-02-11T12:30:00Z", "job": "quality-report", "sources": 3, "status": "ok", "output": ".janus/briefs/quality-20260211T123000Z.json"}
{"at": "2026-02-11T12:30:00Z", "cohorts": 2, "drift": true, "job": "drift-check", "status": "ok", "output": ".janus/briefs/drift-20260211T123000Z.json"}
```

The timestamp is always UTC and is the run instant, not the attempt time, so the
lines of one run correlate. `attempt` appears only when the run can make more
than one attempt, and `targets` only when targets are configured; a run with
neither writes the same line bytes it wrote before retries existed. `job` appears
only for a non-`brief` job, which is also why a brief-only log stays readable by
the same reader: an absent `job` means `brief`. A non-brief line carries its own
counts instead of `entities` — `sources` for `quality-report`, `drift` (whether
any cohort drifted) and `cohorts` (the number of horizon cohorts) for
`drift-check`. A renderer or write failure
logs a `failed` line with the error text and exits non-zero; the message names
the job (`<job> run failed: <error>`, or
`<job> run failed after N attempt(s): <error>` with retries). The
log is bounded: after each append it is trimmed to the last `RUN_LOG_MAX_LINES`
(1000) lines, so a long-lived timer cannot fill the disk. Secrets are not logged;
error text is collapsed to a single line and capped at 500 characters.

## Delivery

Configured targets receive the artefact as produced, after the primary write has
succeeded, so a failed target still leaves the output file as evidence. Each
target is written to a sibling `<path>.tmp` and `os.replace`d, exactly like the
primary document: a pre-existing destination is replaced only after the new
bytes are complete, and a failed write leaves the previous bytes and no `.tmp`
behind. The payload written to `output_dir` is then rewritten once to carry the
per-target result:

```json
"delivery": [{"kind": "file", "path": "/srv/briefs/today.json", "status": "ok"}]
```

The delivered copy keeps the payload as produced and does not contain a record
of its own delivery. If any target fails, the run's line is `failed`, the error
names the target, the CLI exits 1, and the output file stays on disk with the
`failed` entry and its redacted error. With no targets configured there is no
`delivery` key and no second write, so the output bytes are unchanged.

## Status

`janus briefs status` is read-only: it never appends a log line and never writes
an output file. It reports whether the last run happened and whether the next
one is due:

```sh
janus briefs status --schedule config/brief.toml --as-of 2026-02-10T13:00:00Z
janus briefs status --schedule config/brief.toml --json
```

- `last` is the final run-log line as written; `null` (text: `never`) when the
  log is empty, and the command still exits 0 — never having run is a state, not
  a failure.
- `prev_run` and `next_run` are the scheduled instants around `as_of`, computed
  from the schedule's wall clock and zone.
- `overdue` is true when there is no `last`, or when its `at` is earlier than
  `prev_run - grace_seconds`. `--grace-seconds` accepts an integer in `0..3600`;
  the output adds `missed_by_seconds` only when overdue.
- `by_job` groups the same judgement per job kind — one key per kind seen in the
  log plus the kind the schedule declares, so a job that has never run is visible
  instead of absent:

  ```
  brief status as_of=2026-02-10T13:00:00Z
  last: 2026-02-10T12:30:00Z status=ok .janus/briefs/brief-20260210T123000Z.json
  next_run: 2026-02-11T12:30:00Z
  overdue: false
  job brief: last 2026-02-10T12:30:00Z status=ok .janus/briefs/brief-20260210T123000Z.json overdue=false
  job quality-report: last never overdue=true
  ```

  In `--json`, `by_job` is a map from kind to `{last, overdue, missed_by_seconds}`
  with the same shape as the top-level fields, and an absent `job` key on a log
  line reads as `brief`. The top-level `last`/`overdue` stay the newest line
  overall, so a log written before jobs existed reads exactly as it did.
- A naive `--as-of` is a usage error (exit 2), like every other command.
- A log line that is not a run record is an error, not a skip: the message names
  the log path and the 1-based line number, and the command exits 1.
- When the log holds `RUN_LOG_MAX_LINES` lines, `truncated` is true so a reader
  knows earlier attempts were rotated away rather than never written.

## Changing the time

Edit `at` and `timezone` in `config/brief.toml`; no code change is needed. The
job reads the file on every invocation, and `next_run()` is a pure function of
the schedule and the supplied clock, so tests do not sleep or read the wall
clock.

## Scheduling more than one job

Each invocation runs exactly one job, so a second schedule is a second entry
point call — no daemon and no extra config file required:

```sh
# the daily brief, as shipped
janus briefs run --schedule config/brief.toml

# a weekly quality report against the same store, job overridden for this run
janus briefs run --schedule config/brief.toml --job quality-report

# a daily drift check with its own log line, before the brief
janus briefs run --schedule config/brief.toml --job drift-check
```

All three write one line to the same `log`, so `janus briefs status` answers per
job even when they share one timer file; if the jobs should rotate
independently, give them separate config files and therefore separate `log`
paths. A separate file that declares `job = "quality-report"` or
`job = "drift-check"` must not carry `entities` (and the drift file may carry
the `drift_*` knobs).
