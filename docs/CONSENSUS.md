# Consensus estimates and guidance

Consensus snapshots enter Janus as point-in-time evidence: each import records
what the street expected at a publish time, so a later query can answer what was
known at that instant instead of what is known now. This page covers storage,
the read path, and revision and surprise arithmetic. Nothing here promises
advice or an execution path.

## Input format

```json
{
  "entity_id": "ACME",
  "source": "manual",
  "published_at": "2026-02-01T12:00:00+00:00",
  "points": [
    {"kind": "estimate", "metric": "eps", "period": "2026Q1", "value": 1.20},
    {"kind": "estimate", "metric": "revenue", "period": "2026Q1", "value": 100.0},
    {"kind": "guidance", "metric": "eps", "period": "2026Q1", "low": 1.15, "high": 1.25}
  ]
}
```

- `entity_id`, `source`, an offset-carrying `published_at` and a non-empty
  `points` list are required; a naive timestamp is rejected.
- `kind` is `estimate` or `guidance`; `metric` is `eps` or `revenue`.
- An estimate needs a finite `value`; guidance needs finite `low`/`high` with
  `low <= high`. A guidance midpoint is `(low + high) / 2`.

## Ids, ordering and the two clocks

Each point id is SHA-256 over its normalized content (entity, source, publish
time, kind, metric, period, value/low/high); the observation clock is not part
of the id. Two consequences are deliberate and pinned by tests:

- Re-importing the same snapshot is idempotent
  (`INSERT ... ON CONFLICT(id) DO NOTHING`), including across processes on one
  file; the first `observed_at` is kept.
- Two identical points inside a single snapshot collapse to one row, because
  they are the same content and therefore the same id.

`blob_hash` and `payload_hash` carry the same value on every row today — both
are the canonical-JSON digest of the snapshot payload. They stay separate
columns because the blob digest is meant to cover the stored bytes once more
than one source format exists; neither is used in a read path yet.

## Point-in-time reads

Reads take `as_of` and a `mode`; `published` is the default.

| Mode | Question | Filter |
| --- | --- | --- |
| `published` (default) | What did the world know at `as_of`? | `published_at <= as_of` |
| `observed` | What had this system actually ingested by `as_of`? | `observed_at <= as_of` |

The distinction is not cosmetic. A snapshot published `2026-02-01T12:00:00Z`
and imported `2026-03-01T00:00:00Z` is returned by
`latest(as_of=2026-02-15)` and excluded by
`latest(as_of=2026-02-15, mode="observed")`, because the second question is
about ingestion, not publication. Both clocks use the same ordering: the mode's
time column, then `published_at`, then id, so ties are stable and repeatable.

- `latest()` keeps the newest point per `(kind, metric, period)` and may return
  an empty list.
- `require()` is `latest()` that raises `ConsensusNotFoundError`; the message
  names the clock that was empty (`published at` or `observed at`), so a caller
  cannot mistake one mode's miss for the other's.
- `history()` returns every point for one key at or before `as_of`, oldest
  first, filtered on the same mode.
- An unknown `mode` is a `ValueError` before any query runs; nothing silently
  falls back to the publish clock.

Sampling the same input twice produces identical ids, ordering and results;
nothing depends on wall-clock time except the default `observed_at`.

## Revision and surprise

`revision()` reads through `history()` with the same `as_of` and `mode`, so a
revision never answers on a different clock than the history it is derived from.
It compares the last two points for one `(kind, metric, period)` key and reports
`direction` (`up`/`down`/`flat`), `previous`, `current`, the absolute `change`,
`change_pct` (null when the previous midpoint is zero) and both point ids. Fewer
than two points is `ConsensusHistoryError`, not a zero change.

`surprise()` reads the single estimate that `latest()` returns at `as_of` and
scores an actual against it: `direction` is `beat`/`miss`/`inline`, `surprise`
is `actual - estimate`, `surprise_pct` is that difference as a percentage of
the estimate (null when the estimate is zero), and `point_id` names the estimate
that was used. A non-finite actual, or no single current estimate, is an error.

Both are deterministic: same rows passed in, same numbers out.

## CLI

```sh
janus consensus import snapshot.json
janus consensus show ACME --as-of 2026-02-02T00:00:00+00:00 --metric eps --json
janus consensus revision ACME --as-of ... --metric eps --period 2026Q1
janus consensus surprise ACME --as-of ... --metric eps --period 2026Q1 --actual 1.32
```

`show`, `revision` and `surprise` take `--mode published|observed`; the default
is `published`. An `--as-of` without a timezone offset is rejected rather than
assumed UTC, an unknown mode is a usage error, and an empty result on the chosen
clock exits 1; the message names the clock when the timestamp is the reason,
and the filters that excluded the data when the data was there.

## MCP read path

`janus_consensus_surprise` exposes the same read as a read-scope MCP tool:
`janus_consensus_surprise(entity_id, metric, period, actual, as_of, kind="estimate", mode="published")`.
It calls `surprise()` directly and serves `Surprise.to_dict()` through the
served-text boundary (`core/janus/mcp/text.py`, see `docs/MCP.md`): format
controls in string fields become `U+FFFD`, long fields are capped and named in
`truncated_fields`, and the response carries `provenance: computed`. Its domain
fields match `janus consensus surprise --json`. `as_of` is required and
timezone-aware, `mode` is `published` or `observed`, and `actual` must be a
finite number: a bool, string, NaN or Infinity is refused before any arithmetic
runs. Failures use stable codes: `consensus_input_invalid` for those inputs,
unknown `mode`/`kind` and empty identifiers; `consensus_not_found` for a key
with no consensus at the cut; and `consensus_ambiguous` when points disagree on
the same clock stamp. The tool is read-only, requires the `read` scope, writes
nothing and takes no path argument.

`janus_consensus_latest(entity_id, as_of, mode="published", metric=None, kind=None, period=None, limit=None, offset=0)`
and
`janus_consensus_revision(entity_id, metric, period, as_of, kind="estimate", mode="published")`
expose the other two reads, calling `ConsensusStore.require()` and
`revision()` directly (the CLI reads the store unchanged). Both MCP reads go
through the served-text boundary: stored strings are scrubbed and capped, cuts
are named in `truncated_fields`, and the response/page carries
`provenance: stored`. `kind` is `estimate` or `guidance`; filters are optional
on `latest` and required on `revision`.

`janus_consensus_latest` returns a bounded page:
`{"entity_id", "requested_as_of", "mode", "rows", "limit", "offset",
"returned", "has_more", "provenance"}`, where `rows` are the served form of the
CLI list sliced to `[offset:offset+limit]`; the CLI rows themselves are
unchanged. The default page is 200 rows; an out-of-range `limit` or negative
`offset` is refused with `limit_out_of_range` / `offset_out_of_range`, never
clamped. `janus_consensus_revision` returns the served `Revision.to_dict()` with
`as_of` normalised to the requested cut and `provenance: stored`.

Failures use the same stable codes as `janus_consensus_surprise`:
`consensus_input_invalid` for a naive `as_of`, unknown `mode`/`kind` or empty
identifiers; `consensus_not_found` when no point matches at the cut;
`consensus_ambiguous` on a contested deciding stamp; and `consensus_history_insufficient`
for `revision` when fewer than two points exist at the cut. Both tools are read-only, require the `read`
scope, write nothing and take no path argument.

## Ties are refused, not decided by a hash

Two snapshots can be published at the same instant and disagree about the same
key. `history()` returns **both** points — a list can show the contradiction —
while `latest()`, `require()` and `revision()` raise `ConsensusAmbiguousError`
naming the key, the clock and the shared stamp. Keeping the row with the larger
content hash would be deterministic and arbitrary: a hash is not a rule, and a
caller cannot tell that the answer they received was one of two.

The refusal is scoped to the stamp that actually decides the read, not to every
stamp in the window:

- `latest()` and `require()` refuse only when the **newest** stamp of the key is
  shared. A contradiction a later revision superseded is history, and it does
  not lock the key out of every later `as_of`.
- `revision()` refuses when the **previous** slot is contested — when more than
  one point in the window shares the stamp of the second-to-last point. The
  message names the key, the contested stamp, how many candidates share it and
  the change each candidate would produce, so the caller sees the size of the
  ambiguity instead of receiving one of its members. A contested stamp older
  than the previous slot cannot change the answer and does not refuse.
- A pair whose **last two** points share a stamp still raises the older message
  about that pair; the two conditions are reported separately.

## Storage and cost

- File-based import only: no vendor API and no scraping, so the free core path
  stays offline.
- One snapshot per publish time; adjustments, splits and currency conversion are
  out of scope here.
- Storage is one row per point. The as-of read paths and the revision history are
  indexed lookups
  (`idx_consensus_lookup` for the keyed query, `idx_consensus_published` and
  `idx_consensus_observed` for the two clocks) plus an in-memory fold over the
  returned rows.
- Schema migration **14** (`consensus_point`); additive, no existing table is
  rewritten.
