# Execution and capacity simulation

`janus exec simulate` answers one question for a batch of orders: **if these
orders were worked at a participation cap against the recorded liquidity, how
much would fill, how much would be left unfilled, and what would the modelled
cost be?**

It is a simulator over recorded data. It is not a broker, not an order router,
not an order-book model, and it makes no statement about whether a trade will
be profitable. Janus is research software; there is no execution path here.

## Inputs

### Orders

`--orders` takes a JSON array. Each element is one order:

```json
[
  {"entity_id": "ACME", "side": "buy", "notional_usd": 50000.0},
  {"entity_id": "ACME", "side": "sell", "notional_usd": 2000000.0}
]
```

`entity_id` must be a non-empty string, `side` is `buy` or `sell`, and
`notional_usd` must be positive and finite. A malformed file, an unknown field
shape or a missing key is a usage error (exit 2) that names the file; an order
that cannot be simulated is never silently coerced to zero.

### Liquidity profiles

Every entity in the order file is resolved through
`JanusService.liquidity_profile` at the same `--as-of`, which is the same
calculation behind `janus liquidity`. The simulator consumes only three of the
report's fields:

- `adv_usd` — average daily dollar volume over the liquidity window;
- `spread_roll` — the Roll spread proxy, as a fraction (`0.002` = 20 bps);
- `capacity_bands` — one band per participation rate, each carrying
  `max_notional_usd` and `impact_bps`.

The simulator never reads the store itself. The CLI does the as-of read; the
pure module takes the profiles as arguments (see `EntityLiquidity`).

### Configuration

`ExecutionConfig`:

| field | default | meaning |
| --- | --- | --- |
| `participation_rate` | `0.10` | per-order participation cap, in `(0, 1]` |
| `borrow_bps_annual` | `None` | annual borrow rate in bps, or `None` for an explicit 0 assumption |
| `cost_model` | `"linear"` | the only model implemented by this card |
| `holding_days` | **required** | holding period used by the borrow cost; no default |

`holding_days` is required on purpose: a default would silently change the
borrow cost of every caller that forgot it. It is passed as
`--holding-days N` on the CLI and as a keyword to `ExecutionConfig` in Python.

## Formulas

For one order with `notional_usd` and a profile with `adv_usd`, `spread_roll`
and `capacity_bands`:

```text
participation      = notional_usd / adv_usd
participation      = min(participation, participation_rate)
filled_notional    = min(notional_usd, participation_rate * adv_usd)
unfilled_notional  = notional_usd - filled_notional
truncated          = notional_usd > participation_rate * adv_usd
half_spread_bps    = 0.5 * spread_roll * 10_000
impact_bps         = impact_bps of the smallest band with
                     band.participation_rate >= participation
                     (largest band's value, band_capped=true, when none is large enough)
borrow_cost_usd    = filled_notional * borrow_bps_annual / 10_000 * holding_days / 365
total_cost_usd     = filled_notional * (half_spread_bps + impact_bps) / 10_000 + borrow_cost_usd
```

The card's stated fixture: `adv_usd = 1_000_000`, `spread_roll = 0.002`, bands
`(0.01, 10_000, 5.0)` and `(0.10, 100_000, 20.0)`, a `buy 50_000` order gives
`participation = 0.05`, `half_spread_bps = 10.0`, `impact_bps = 20.0` (the 10%
band is the smallest band at or above 5%), and `total_cost_usd = 150.0`. A
`buy 200_000` order fills `100_000`, is `truncated`, and leaves `100_000`
unfilled.

Notes:

- The band's `impact_bps` already encodes the participation rate, so the
  simulator does **not** add a second square-root impact model. Two models
  would disagree and neither would be reproducible.
- All reported floats are rounded to six decimal places. Rounding happens once,
  on the row values, and the summaries are sums of the rounded rows, so
  `costed.total_cost_usd` equals `sum(row.total_cost_usd)` exactly.

## The `no_cost` / `costed` pair

Every report carries both aggregates, side by side:

- `no_cost` — the same fills with `total_cost_usd = 0.0`: what the batch would
  turn over if trading were free;
- `costed` — the same fills with the modelled `total_cost_usd`;
- `net_filled_notional_usd = costed.filled_notional_usd - costed.total_cost_usd`.

Cost does not change the fill: `no_cost.filled_notional_usd` and
`costed.filled_notional_usd` are always equal, and likewise for the unfilled
notional. Costing only moves the net number.

## Assumptions

Borrow rates and delisting have no data source in this repository, so they are
explicit input assumptions, never silent zeros. They are recorded in
`ExecutionReport.assumptions`:

- when `borrow_bps_annual` is `None`:
  `borrow: 0.0 (no borrow data source; input assumption, not measured)`;
- when any order carries `delist_flag`:
  `delisting: flagged by input, no delisting model` (and the row carries
  `delisting_flagged: true`).

The remaining lines name the cost model, the participation cap, the band-impact
choice, and the fact that this is a simulation with no broker or venue.

## CLI

```bash
janus exec simulate \
  --as-of 2026-01-20T23:59:59+00:00 \
  --orders orders.json \
  --holding-days 10 \
  --participation 0.10 \
  --db janus.db \
  --json
```

Exit codes:

- `0` — report produced;
- `2` — usage error: a naive or unparsable `--as-of` (rejected before the store
  is opened), a missing or malformed `--orders` file, an invalid
  `--holding-days` / `--participation`, each naming the offending option or
  file;
- `1` — a data failure from the liquidity layer (for example an entity with no
  price bars at that `as_of`), or an execution-input failure. The command does
  not fall back to a zero-cost row.

## Determinism

Identical inputs produce byte-identical `--json` output:

- every data read takes `as_of`; profiles stamped at a different `as_of` raise
  `StaleLiquidityInput`, and a naive timestamp raises `TypeError`;
- rows are sorted by `(entity_id, side)`; JSON is emitted with `sort_keys=True`;
- there is no wall clock, no randomness and no network in the computation.

## Limitations

- **The cost is a model, not measured fills.** `half_spread_bps` and
  `impact_bps` are estimates derived from daily OHLCV; realised slippage will
  differ.
- **No venue and no order book.** There is no L2 data, no queue position, no
  intraday matching and no partial-fill schedule. The model is daily
  granularity, one participation cap per order.
- **Borrow is an input assumption, not measured.** With no borrow data source,
  `borrow_bps_annual` is whatever the caller states; `None` is recorded as an
  explicit 0.0 assumption, not as "free borrow".
- **Delisting is a flag, not a model.** `delist_flag` marks a row and an
  assumption; it does not model a delisting event or a haircut.
- **Capacity bands come from `janus liquidity`** and inherit its window,
  staleness rules and volatility inputs. Changing those changes the simulated
  cost.
- **Not investment advice, and no broker execution path.** The tool reports
  what a trade could cost under stated assumptions; it does not predict
  returns, place orders, or connect to a broker.
