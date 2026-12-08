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

## Narration (opt-in, read-only)

`janus narrate --as-of <ISO timestamp> [--watchlist A,B] [--benchmark SPY] [--json]`
turns the same deterministic payload into prose. The default path is an offline
template: one sentence per fact, each carrying that fact's stored source, and no
network call. It is the same brief, not a second answer.

An OpenAI-compatible endpoint can be enabled explicitly:

```bash
export JANUS_NARRATE_BASE_URL=http://127.0.0.1:8000/v1
export JANUS_NARRATE_MODEL=local-model
export JANUS_NARRATE_API_KEY=...        # optional for a local server
janus narrate --as-of 2026-11-28 --watchlist ACME,BETA --strict
```

The model is asked to rephrase only, and its reply is validated: every sentence
must cite a fact id from the payload, and every number in the sentence must
appear in the cited facts. An invented citation, an uncited number, or an
unsupported sentence is refused and listed with a reason; `--strict` exits 3
when anything was refused or coverage is below `--min-coverage` (default 0.95).
`--input FILE` narrates a saved `janus brief --json` payload without opening the
store.

The boundary is deliberate: the provider narrates, it never computes, ranks, or
writes. There is no store handle in the module, no provider SDK in the default
install, and a prompt-injection string in a stored headline is copied as data
and still has to satisfy the citation validator. `coverage` is the share of
facts cited at least once, so compression is visible rather than silent.

## Citation audit

`janus audit citations --as-of <ISO timestamp> [--watchlist A,B] [--benchmark SPY] [--min-coverage 0.66] [--json]`
reads the same four-section payload as `janus brief` and treats every fact line
as one claim. It does not change the brief or write to the store.

Sources appear in three shapes: one observation id (`regime`), a comma-joined
list of ids (`breadth`, `watchlist changes`), and `thesis:<id>` (`thesis
alerts`). Each token is resolved independently, so a mixed source would be
scored by its weakest part:

| ref resolves to | strength |
| --- | --- |
| an exact span (`janus spans list <id>` is non-empty) | 3 |
| a stored observation, or a stored thesis | 2 |
| unresolved | 0 |

`breadth` cites only the latest close while its moving average reads 200 closes
per entity, so every breadth claim is capped at 2 and carries `window_uncited`.
`watchlist changes` cites the first and last close of its 7-day window and is
not capped.

`coverage = cited / (claims - lookahead)` and
`strength_score = sum(strength) / (3 * (claims - lookahead))`. A lookahead claim
(an observation published after `as_of`, or a thesis created after it) leaves
both numerator and denominator and is listed separately. `insufficient data —`
lines are not claims and never enter either denominator. A zero denominator
gives `status=no_claims` with no score — never `0.0` or `nan`. Floats round to 6
places; `audit_hash` is the sha256 of the canonical JSON without itself.

Exit codes: 0 when coverage clears `--min-coverage` and no claim has an
unresolved ref or lookahead; 3 when the audit fails; 2 for a bad argument; 1
when the store cannot be opened.

Limitations:

- Only structured brief fact lines are claims; free text is not parsed.
- Conflict status uses the existing `conflict_key` semantics, so unkeyed
  headlines are not conflicts.
- Breadth's 200-close window is flagged, not cited line by line.
- The score measures citation traceability, not whether a claim is correct, and
  is not investment advice.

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
