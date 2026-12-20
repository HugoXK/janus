# FX rates

An FX rate in Janus is a **published fact with an instant**, not a forecast. The
store answers one question: at `as_of`, how many units of `quote` did one unit
of `base` buy, according to a publication that existed at that instant? A later
rate never fills an earlier cut.

Nothing on this page is advice, a hedge recommendation, or an execution path.
There is no automatic vendor feed, no forward points, and no arbitrage.

## Storage

Migration `24` adds:

| Column | Meaning |
| --- | --- |
| `base`, `quote` | Three-letter uppercase ISO-style codes; `base != quote` |
| `as_of` | The publication instant, normalized to UTC |
| `rate` | Positive finite units of `quote` per one `base` |
| `source` | Where the observation came from, e.g. `manual` or a vendor id |
| `raw_hash` | SHA-256 of the normalized observation, or a caller-supplied digest |
| `recorded_at` | When this process wrote the row |

The primary key is `(base, quote, as_of)`. Re-recording the same pair and
instant with the **same** rate is idempotent and returns the stored row. A
**different** rate for the same pair and instant is refused as
`fx_rate_conflict`; history is evidence, so a corrected publication is recorded
at a new instant instead of rewriting the old one.

## Reads are point in time

`rate(base, quote, as_of)` returns the latest row published **at or before**
`as_of`:

- A direct row wins and reports `derived="direct"`.
- Otherwise the inverse of the opposite pair is returned and reports
  `derived="inverse"`. The inverse is exact arithmetic on one observation and
  writes no second row.
- If neither direction has a row, the read raises `fx_rate_missing`, naming the
  pair and the cut. It never returns a silent `1.0`.

No triangular cross-rate is computed. A cross is a derived number the record
did not publish, so it is out of scope until a source publishes it.

`history(base, quote, before=..., limit=...)` returns rows newest-first, bounded
by the same limit rules as other reads.

## CLI

```text
janus fx add     --base USD --quote HKD --rate 7.80 \
                 --as-of 2026-01-02T00:00:00Z --source manual
janus fx rate    --base USD --quote HKD --as-of 2026-01-05 --amount 1000 [--json]
janus fx history --base USD --quote HKD [--before ...] [--limit 20] [--json]
```

- `fx add` validates the codes, the pair, a positive finite rate and an
  offset-carrying timestamp before any write.
- `fx rate` returns the rate and direction, or, with `--amount`, the converted
  amount, the rate used and the `rate_as_of` instant. The text form always
  states the `as_of` of the number it prints.
- All three take `--db`; text output is deterministic and `--json` is sorted and
  compact.
- A typed failure exits `2` with one `error [code]: detail` line, not a
  traceback.

## Limits

- **Operator-imported.** There is no vendor FX connector in this release; the
  `--source` column records where a rate came from.
- **No forward fill beyond the cut.** A rate is visible from its `as_of`
  forward, but a query before the first row is a typed miss, not zero.
- **Portfolio reporting uses the store, read-only.** `janus portfolio show` and
  `janus portfolio history` accept `--report-currency CODE` to convert NAV and
  cash at the `as_of` cut. Holdings are valued in their `SecurityMaster`
  currency (falling back to the account currency when no master row is visible),
  cash stays in the account currency, and every amount is converted with
  `rate()`/`convert()` using only rows visible at that cut. A direct pair is
  preferred; the inverse direction is supported; cross-rates are not
  synthesized. Missing rates or invalid/unknown currency codes raise the typed
  `FxError` and the CLI exits `3`, naming the pair or symbol. The ledger itself
  and its sizing/rebalance commands remain in the account currency.
- **No advice, no execution.** Rates support research replay; they are not a
  trading or hedging signal.
