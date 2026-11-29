# Consensus estimates and guidance

Consensus snapshots enter Janus as point-in-time evidence: each import records
what the street expected at a publish time, so a later query answers "what was
the consensus knowable then?" rather than "what is it now". Estimates and
guidance are stored side by side, revisions are compared against the previous
point, and an actual result can be scored as a surprise.

Research tooling only. No advice, no execution path.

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

## Ids, ordering and as-of semantics

- Each point id is SHA-256 over its normalized content (entity, source, publish
  time, kind, metric, period, value/low/high). Re-importing the same snapshot is
  idempotent (`INSERT ... ON CONFLICT(id) DO NOTHING`), including across
  processes.
- `latest()` keeps the newest point per `(kind, metric, period)` on the chosen
  clock. `mode="published"` (the default) filters `published_at <= as_of` and
  answers "what could the world have known?"; `mode="observed"` filters
  `observed_at <= as_of` and answers "what had this system actually ingested?".
  They differ when a snapshot is imported after its publish time. Ordering is
  the selected time, then `observed_at`, then id, so ties are stable and an
  import-time replay cannot reorder history.
- `history()` returns every point for one key up to `as_of` on the selected
  clock, ordered the same way; `revision()` compares the last two and reports `up`/`down`/`flat` plus
  absolute and percent change.
- A missing consensus is an error, not an empty value: `latest()` may return an
  empty list, but `require()` raises `ConsensusNotFoundError` and the CLI exits 1.
- Sampling the same input twice produces identical ids, ordering and report
  values; nothing depends on wall-clock time except the default `observed_at`.

## CLI

```sh
janus consensus import snapshot.json
janus consensus show ACME --as-of 2026-02-02T00:00:00+00:00 --metric eps --json
janus consensus show ACME --as-of ... --mode observed   # what had been ingested
janus consensus revision ACME --as-of ... --metric eps --period 2026Q1
janus consensus surprise ACME --as-of ... --metric eps --period 2026Q1 --actual 1.32
```

`show`, `revision` and `surprise` all accept `--mode published|observed`.

`surprise` returns `beat`/`miss`/`inline`, the estimate used, the actual, the
absolute surprise and the percent surprise (null when the estimate is zero).

## Limits and cost

- File-based import only: no vendor API and no scraping, so the free core path
  stays offline.
- One snapshot per publish time; adjustments, splits and currency conversion are
  out of scope here.
- Storage is one row per point, with two indexes on the as-of query path; all
  reads are indexed lookups plus an in-memory fold over the returned rows.
- Schema migration **14** (`consensus_point`); additive, no existing table is
  rewritten.
