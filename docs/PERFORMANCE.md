# Performance budget

The as-of query is the hot path: every historical view, every brief and every
MCP read passes through `core/janus/memory/asof.py` into
`JanusStore.query_observations_as_of`. This page states what that path may cost
on a 10M-row store, and `tests/benchmarks/test_asof_bench.py` asserts it — the
test parses the table below, so a number changed here is a number changed in the
check.

## Running it

```
$ python scripts/gen_fixture.py --out build/bench-fixture.db --checksums
$ uv run pytest -m benchmark
```

The fixture is generated from a seed, never committed: `--rows` defaults to 10M,
`--seed` to 20261206, and `--checksums` prints one digest per table over its
sorted primary keys, which is how two runs are compared. Default `pytest` runs
with `-m "not benchmark"`, so ordinary CI wall time does not change; the numbers
below are only claimed for the `-m benchmark` run.

`JANUS_BENCH_ROWS` overrides the row count for a smoke run (`JANUS_BENCH_ROWS=200000
uv run pytest -m benchmark`), but the budgets are stated for 10M and a smoke run
proves the wiring, not the budget.

## Budget

p50 on the 10M-row fixture, one query per line, five repeats, measured inside
the test. A run fails when a query's p50 exceeds **1.5x** its budget: the slack
is for a noisy runner, not for a regression.

| query | budget p50 (ms) |
| --- | --- |
| as-of observations | 1500 |
| feature read | 800 |
| calibration rollup | 15000 |

## What the plan is

- **as-of observations** — `idx_observation_entity_published` on
  `observation(entity_id, published_at)` serves the filter and the sort, so the
  cost is the number of rows in the entity's window, not the table. `as_of`
  arrives as an ISO string, which is what makes the comparison an index range
  rather than a scan.
- **feature read** — `idx_feature_entity_asof` covers `(entity_id, as_of)`; the
  read is bounded by `as_of <=` and `computed_at <=`, both of which are stable
  columns, so no row is re-read between repeats.
- **calibration rollup** — `settled_predictions()` reads
  `prediction WHERE outcome_id IS NOT NULL ORDER BY as_of DESC` and then calls
  `get_outcome` once per row: on this fixture that is 100k point lookups on
  `outcome` (`idx_outcome_prediction` is the index they use) on top of a 10M-row
  scan and sort. It is the slowest of the three at ~11s p50 and the budget says
  so rather than pretending the shape is free. The N+1 shape is left alone here:
  collapsing it into one join changes a production read that calibration and the
  drift dashboard both consume, which is a separate card with its own review, not
  a benchmark PR.

Measured twice on the reference fixture (`--rows 10000000 --seed 20261206`),
p50 after one warm-up call: as-of 590-819ms, feature read 405-595ms, rollup
10036-10976ms. The budgets above sit just above the slower run, and the 1.5x
failure tolerance is on top of the budget, so the check catches a real
regression rather than run-to-run noise. A full `-m benchmark` run takes about
13 minutes, most of it the fixture build.

`test_the_*_is_within_budget` attaches `EXPLAIN QUERY PLAN` to the assertion
message when a budget is blown, and names the query it planned — so a regression
report carries the plan that caused it instead of a bare millisecond number.

## Non-goals

- No 10M-row fixture in the repository: `build/` is ignored, and the generator
  is the artifact.
- No new CI hardware assumption: the benchmark is opt-in, and the budget is
  stated rather than tuned per machine.
- No query API change: the three reads above are called through their existing
  entry points, so a budget that fails is a real path getting slower.

## Reproducibility

Two runs with the same seed must produce the same fixture. The test
`test_two_runs_with_the_same_seed_produce_the_same_checksum` builds two small
stores and compares all four table digests; `python scripts/gen_fixture.py
--checksums` prints the same digests for the 10M store so a number quoted in a
review can be recomputed.
