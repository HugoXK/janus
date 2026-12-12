# Quickstart

Janus runs offline. This page is the shortest path from a clean checkout to the
demo, one point-in-time query and one brief — and every command is executed in
CI (`tests/test_quickstart.py`), so the page cannot drift from the code.

## Install

Requires Python 3.11+ and [uv](https://docs.astral.sh/uv/). From the repository
root:

```text
uv sync --locked --extra dev
```

`uv run` puts the `janus` entry point on `PATH` for the rest of the page. From
`core/`, `PYTHONPATH=core python3 -m janus` is the same command line.

The offline demo needs only the dev extra. The real-data path also needs the
optional adapter:

```text
uv sync --locked --extra dev --extra data
```

## 0. Check the store

```bash
janus quickstart
```

This creates the SQLite store if it does not exist, prints the version, schema,
database path and row counts, and ends with the next commands to run. Running
it twice is safe: it never overwrites an existing store. Add `--serve` to start
the local API straight after setup.

### Real data first run

The console reads materialized feature vectors, not raw observations. One
command runs the whole bridge and then serves the console:

```text
janus quickstart --serve --real
```

It checks the source before writing anything, ingests `SPY,QQQ,IWM` plus the 11
SPDR sector ETFs, materializes `panel:market`, `panel:sector` and one stock
vector per entity, starts the API, and opens the console in the default
browser. The materialization instant is the newest stored price row that is
already visible at the clock, so a second run over the same rows is idempotent
and the console's default `as_of=now` read still sees the vector.

A flaky source does not cost the whole first run. If some entities exhaust their
retries, the command retries just those entities once, then materializes the
panels from the rows that were stored. The summary keeps the failed count, the
dead-letter entities and the exact `janus ingest` retry command, and the panel
only includes symbols the store can see at the cut. A sector ETF with fewer than
84 visible closes is dropped by name while the other sectors still draw; if the
market panel itself cannot be built, the command exits 2 because there is no
desk to draw. A second run whose fetches all fail keeps the rows already in the
store and notes that nothing new was stored instead of aborting. A local write
failure is not counted as a source refusal: each entity's bars are one
transaction, so a failed batch leaves no partial history, and the command stops
with `error [store]` instead of blaming the source.

Use `--skip-ingest` to materialize rows that are already in the store, or
`--entities`, `--start`, `--end`, `--source` and `--benchmark` to choose the
inputs. `janus doctor` prints the store counts, the optional adapter, and which
panels exist at a cut; it is the first command to run when the desk looks
empty. The contract fixture is never the default: the desk shows an empty state
with the command that writes the missing vector, and the fixture loads only
after an explicit "Preview sample" click.

Sample watchlists for US, Hong Kong and A-share ids live in
`examples/watchlists/`. `quickstart --real` is the US index path; the Hong Kong
and A-share ids ingest through the `akshare`, `tushare` or `baostock` adapter
(`janus ingest --source akshare --entities 600519.SH ...`), and the console
panels stay US-index based until the cross-market panel work lands.

## 1. The offline demo

```bash
janus demo
```

The header fixes the cut before any number is printed: `as_of:
2026-01-15T00:00:00+00:00`. The demo seeds 20 observations and keeps one row
published after that instant out of the view — that exclusion is the as-of rule
in one line.

## 2. One as-of query

```bash
janus asof ACME 2026-01-15T00:00:00+00:00 --kind price
```

A clean checkout has an empty store, so this answers `0 observation(s)` — and
still names the instant it was asked about. There is no default cut: the
timestamp you pass is the only clock the query uses, and `--mode observed`
answers the same question on the ingest clock instead.

## 3. One brief

```bash
janus brief ACME --as-of 2026-01-15T00:00:00+00:00 --json
```

The brief is JSON keyed by the same `as_of`; an empty store returns empty
sections rather than an error, so a pipeline can tell "nothing was known yet"
from "the read failed".

For a brief over seeded data, run the offline case study — its own cut is on the
first line: `uv run python examples/case_study_brief.py`.

## Next

- [CLI](CLI.md) — every command and its `--json` shape.
- [Examples](EXAMPLES.md) — the three offline case studies.
- [MCP](MCP.md) — the same reads over MCP.
