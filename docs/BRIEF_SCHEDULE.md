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

## Retries

A failed attempt (render or primary write) is retried up to `retries` times.
The wait before attempt `n + 1` is `backoff_seconds * 2 ** (n - 1)`, so two
retries at `1.0` wait one second and then two. The wait goes through an injected
`sleep` callable, which is how the tests assert the exact sequence without
waiting; `backoff_seconds = 0` performs no call at all.

A failed attempt writes no output file and leaves no `<name>.tmp` sibling: the
primary artefact is only ever visible complete. With `retries = 0` (the
default) the run is one attempt and behaves exactly as before, including the
`BriefRunError("brief run failed: <error>")` message; with retries configured
the message names the bound (`brief run failed after N attempt(s): <error>`).

## Output and run log

One run writes one JSON document at
`<output_dir>/brief-<YYYYMMDDTHHMMSSZ>.json` with the `as_of`, the schedule
summary, and one `{entity_id, brief}` entry per entity. The file is written to a
temporary path and renamed, so a partial document is never visible.

Every attempt appends exactly one JSONL line to `log`:

```json
{"at": "2026-02-10T12:30:00Z", "status": "ok", "output": ".janus/briefs/brief-20260210T123000Z.json"}
{"at": "2026-02-11T12:30:00Z", "attempt": 1, "status": "failed", "error": "store is locked"}
{"at": "2026-02-11T12:30:00Z", "attempt": 2, "status": "ok", "output": ".janus/briefs/brief-20260211T123000Z.json"}
```

The timestamp is always UTC and is the run instant, not the attempt time, so the
lines of one run correlate. `attempt` appears only when the run can make more
than one attempt, and `targets` only when targets are configured; a run with
neither writes the same line bytes it wrote before retries existed. A renderer
or write failure logs a `failed` line with the error text and exits non-zero. The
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
