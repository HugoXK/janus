# Quickstart

This page is executable: `tests/test_quickstart.py` extracts every `bash` block
below and runs it, in order, in a temporary `JANUS_HOME`. A command that stops
exiting 0, or a number printed without the `as_of` it was true at, fails CI.

## Install

Python 3.12 with the dev extra is enough; everything below is offline.

```console
$ uv sync --extra dev
$ uv run janus --version
```

`janus` reads `$JANUS_HOME` (default `~/.janus`), so create it once on a clean
machine. The test uses a throwaway directory instead.
```console
$ mkdir -p "${JANUS_HOME:-$HOME/.janus}"
```

## The demo

The demo seeds an in-memory store, excludes one observation published after the
cut, and prints the whole loop. Its first lines are a fixed header, pinned by
the test, so a changed header is a failing test rather than a stale page.

```bash
janus demo
```

## One as-of query

`asof` answers what was published at or before an instant. On a clean checkout
the store is empty, so the answer is zero observations — that is the point, not
an error: the cut is stated on the output line.

```bash
janus asof ACME 2026-01-15T00:00:00+00:00
```

## One brief

The brief repeats the cut it was computed at; run it at the same instant. A
populated, fully offline brief is the seeded case study, which prints the same
`as_of=` header before its counts.

```bash
janus brief ACME --as-of 2026-01-15T00:00:00+00:00
```

```console
$ uv run python examples/case_study_brief.py
```

Next: [Architecture](ARCHITECTURE.md), [Examples](EXAMPLES.md), [CLI](CLI.md).
