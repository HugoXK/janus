# Janus

Janus is a market agent with memory and foresight. **Memory** records what you
believed, what you knew, and how it turned out. **Foresight** turns that record
into calibrated probabilities about what comes next. It is local-first,
point-in-time, and built to be audited.

Look back to reason forward.

## Run the free core loop

From a clean checkout:

```text
uv sync --locked --extra dev
uv run janus demo
```

The demo runs offline against a fixed fixture, so it needs no API key and no
network. Every number below is shown at the instant it was true — the demo's
`as_of` cut — and rows published after that instant are excluded:

```text
as_of:                 2026-01-15T00:00:00+00:00
observations visible:  20 (future row excluded)
current RSI(14):       85.5
thesis:                ACME remains constructive while RSI stays above 50 and price...
prediction:            P(up over 1M) = 0.65
prediction settled:    True
brier score:           0.1175
expected calib. error: 0.3333
taste match:           Lynch (0.96)
```

The point-in-time rule is the product's core contract: a read at `as_of` may
only use facts the world could have known by then. The same rule governs the
[quickstart](quickstart.md), the [architecture](ARCHITECTURE.md), and the
[data model](DATA_MODEL.md).

## What Janus is not

Janus is research tooling, not investment advice. It does not execute orders
and never talks to a broker. It makes no return promise: forecasts are
probabilities with recorded evidence and a calibration record, not a
guarantee.

## Where to go next

- [Quickstart](quickstart.md) — install, run the demo, and read one
  point-in-time brief.
- [Architecture](ARCHITECTURE.md) — the contracts and where each part lives.
- [Data model](DATA_MODEL.md) — the bitemporal tables and their invariants.
- [Code tour](CODE-TOUR.md) — the short map of the repository.
- [Brand](BRAND.md) — the voice and terminology Janus uses.
