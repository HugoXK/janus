# Scheduled daily brief

The repository ships no daemon. `config/brief.toml` records the local wall-clock
time, the explicit zone, the entities to render, and where to write the output
and the run log. An outside scheduler (cron, systemd timer, launchd) calls one
entry point at that local time:

```sh
janus briefs run --schedule config/brief.toml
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
- Each run pins `as_of` to the run instant in UTC (or `--as-of` for a manual
  replay) and calls the same `JanusService.brief(entity, as_of)` function the
  `janus brief` CLI calls. No new renderer, no network.

## Output and run log

One run writes one JSON document at
`<output_dir>/brief-<YYYYMMDDTHHMMSSZ>.json` with the `as_of`, the schedule
summary, and one `{entity_id, brief}` entry per entity. The file is written to a
temporary path and renamed, so a partial document is never visible.

Every invocation appends exactly one JSONL line to `log`:

```json
{"at": "2026-02-10T12:30:00Z", "output": ".janus/briefs/brief-20260210T123000Z.json", "status": "ok"}
{"at": "2026-02-11T12:30:00Z", "error": "store is locked", "status": "failed"}
```

The timestamp is always UTC. A renderer or write failure logs a `failed` line
with the error text, exits non-zero, and writes no output path. The log is
bounded: after each append it is trimmed to the last
`RUN_LOG_MAX_LINES` (1000) lines, so a long-lived timer cannot fill the disk.
Secrets are not logged; error text is collapsed to a single line and capped at
500 characters.

## Changing the time

Edit `at` and `timezone` in `config/brief.toml`; no code change is needed. The
job reads the file on every invocation, and `next_run()` is a pure function of
the schedule and the supplied clock, so tests do not sleep or read the wall
clock.
