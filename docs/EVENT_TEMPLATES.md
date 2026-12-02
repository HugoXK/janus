# Event impact templates

`janus events template` turns an explicit event table plus a price panel into a
recomputable distribution of forward returns, bucketed by event type, market
regime, and surprise. `janus events apply` reads one cell back. Nothing here
predicts: a template records what happened in the sample it was built from, and
refuses to answer when that sample is thin.

This is a research input, not a return promise.

## Inputs

`--events FILE` — CSV with exactly `event_id,entity_id,event_type,event_date,
resolved_at,surprise_pct`. `event_type` is one of `earnings`, `guidance`, `ma`,
`litigation`, `insider`; `event_id` must be unique; `resolved_at` must carry a
timezone and may not precede `event_date`; `surprise_pct` is a percent (`4.0`
means +4%) and must be finite. Every bad row fails the run by line number:
unknown type, duplicate id, reversed timestamps, non-finite surprise, missing
column, empty file. No row is skipped.

`--prices FILE` — long panel `date,symbol,close` (`volume` is accepted and
ignored). Duplicate `(date, symbol)` rows and missing closes are errors. Bars
after `--as-of` are dropped before anything is computed.

## Buckets

- **Regime** — `classify_regime` over that entity's closes strictly before the
  event session (`regime_features`; `high-vol`/`risk-on`/`risk-off`/`range`/
  `unknown`). Breadth defaults to `0.5`, recorded in `provenance.breadth`; with
  that default only `high-vol` and `range` can occur. `unknown` is excluded.
- **Surprise** — `surprise_pct <= -threshold` is `negative`,
  `>= threshold` is `positive`, otherwise `in-line`; default threshold `2.5`.
- **Window** — `close(event_date)` to `close(event_date + N sessions)`, simple
  return. `--benchmark SYMBOL` subtracts the same-window benchmark return. An
  event is excluded as a whole when any requested window lacks a price, so a
  cell never mixes window lengths.

Each cell reports `n`, `mean`, sample `stdev` (`None` for `n < 2`), and
`p10/p25/p50/p75/p90`. Quantiles sort the sample and interpolate linearly at
`index = (n - 1) * q`, written out so numbers do not drift with a library
version. A cell with `n < --min-n` (default 5) is still emitted with
`status: "insufficient_sample"`; it is never dropped and never padded.

## Point-in-time contract

`--as-of` is required and must carry a timezone; a naive value is a usage error
(exit 2), and there is no wall-clock default.

- Only events with `resolved_at <= as_of` are admitted, and prices are truncated
  to `as_of` before any bucket is computed.
- `provenance.events_sha256`/`prices_sha256` are content digests over admitted,
  canonically sorted rows: input row order does not change the output. They are
  not file-byte hashes, which would move when rows are reordered (AC4 forbids
  that).
- Rows after `as_of` are absent from the persisted document; the CLI prints
  their count as `after_as_of=<n>`. Persisting it would let a future event
  change the template bytes, which AC5 forbids.

## Applying a template

`janus events apply --template FILE --event-type ... --regime ... --surprise-pct ...`

- No cell for that `(event_type, regime, bucket)` → exit 3, naming all three.
- Cell exists but `n < min_n` → exit 3, reporting `n` and `min_n`.
- Hit → window cells plus `template_hash`, so a claim can be pinned to one
  template version. `--surprise-pct` selects a bucket; it is never interpolated
  into a continuous curve.
- `load_template` recomputes the digest and refuses a document whose recorded
  `template_hash` no longer matches (exit 3).

Same inputs and flags → byte-identical `--json`, including across runs and
reordered rows; `template_hash` is sha256 over canonical JSON (sorted keys,
floats rounded to 10 decimals) with the hash field removed.

## Limitations

- Event types are human labels; this module does not classify news, and a wrong
  label yields a wrong bucket.
- The sample is historical, one market, one price-adjustment basis.
- No transaction, borrow, or capacity costs are modelled.
- These are empirical conditional distributions, not forecasts and not a return
  promise.
