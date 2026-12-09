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

## 0. Check the store

```bash
janus quickstart
```

This creates the SQLite store if it does not exist, prints the version, schema,
database path and row counts, and ends with the next commands to run. Running
it twice is safe: it never overwrites an existing store. Add `--serve` to start
the local API straight after setup.

Sample watchlists for US, Hong Kong and A-share ids live in
`examples/watchlists/`. Only the US list is ingestible today; the HK and
A-share lists are the fixtures the adapters in #729 will target.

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
