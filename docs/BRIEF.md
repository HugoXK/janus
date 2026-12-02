# The daily brief

`janus brief --as-of <ISO date>` **without an entity** prints the four-section
daily brief from data already stored: regime, breadth, watchlist changes, and
thesis alerts. It is a pure read — no network, no writes, no clock in the body.

```sh
uv run janus brief --as-of 2026-11-28 --watchlist ACME,BETA --benchmark SPY
uv run janus brief --as-of 2026-11-28 --json     # same fields, machine readable
```

`janus brief <entity>` (with an entity) is unchanged: it is the interactive
single-entity view described in `docs/BRIEF_SCHEDULE.md`.

## Options

- `--as-of` — point in time. A bare date means midnight in the configured
  timezone (`Settings.timezone`); a timestamp with an offset is used as written.
  Defaults to now.
- `--watchlist` — comma-separated entity ids. Defaults to `[data] watchlist`
  in the config file.
- `--benchmark` — entity whose price history defines the regime. Defaults to
  `[data] benchmark`, then the first watchlist entity, then `SPY`.
- `--db` — SQLite path. `--json` emits the same facts as a document.

## The four sections

| Section | Reads | Fact |
| --- | --- | --- |
| `regime` | benchmark daily closes | `classify_regime` from 20-day volatility, 50/200 trend, and the breadth value |
| `breadth` | each watchlist entity's closes | share of covered entities above their 200-day moving average |
| `watchlist changes` | every observation kind in the trailing 7 days | count per kind, plus the 7-day close change when prices exist |
| `thesis alerts` | stored theses | open theses (`active`, `strengthened`, `weakened`) with entity, id, horizon, statement |

A thesis counts only when both `as_of` and `created_at` are at or before the
brief's `as_of`: a belief written later about an earlier date is lookahead.

## Sources and determinism

Every fact line ends with `[source=<stored id> as_of=<ISO>]`; aggregates list the
observation ids they were computed from. The same store and the same `as_of`
produce byte-identical text, and `--json` parses to the same value each time.

There is deliberately **no render timestamp** in the output. The header prints
`render_time=omitted` and explains why: a wall clock would make two runs of the
same question differ, which the determinism requirement forbids. `as_of` is the
only clock the brief has.

## Insufficient data

A section with nothing usable prints one line instead of an empty heading:

```
## breadth
insufficient data — no watchlist entity has 200 daily closes at or before 2026-11-28T00:00:00+00:00 (2 checked)
```

The text names what is missing and what the section would have needed. On an
empty store every section prints such a line and the command still exits 0 —
an empty store is a valid answer to "what did we know", not an error.

## As-of before coverage

An `as_of` earlier than the store's oldest observation is not a valid question,
so it is an error rather than an empty brief:

```
$ uv run janus brief --as-of 2026-01-01
as-of 2026-01-01T00:00:00+00:00 is earlier than the store's earliest covered date 2026-03-23T21:00:00+00:00; nothing can be rendered before coverage begins
$ echo $?
1
```
