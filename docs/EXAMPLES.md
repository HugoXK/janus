# Examples: three case studies that show the loop

Each script below is a complete, offline run of one stage of the Janus loop —
observation → features → prediction → settlement → calibration — on the same
small synthetic sample. They exist so a reader can see the loop work, not just
read an API list.

```
uv run python examples/case_study_brief.py
uv run python examples/case_study_forecast.py
uv run python examples/case_study_calibration.py
```

All three share `examples/_fixtures.py`: one entity (`ACME`), a fixed 30-day
window of six prices, and one `as_of` constant (`2026-01-05T00:00:00+00:00`).
They write only inside `tempfile.TemporaryDirectory()`, read no environment
variable, need no API key, and print the same bytes on every run.
`tests/test_examples.py` runs each script as a subprocess, twice, and pins the
lines that carry data — the counts, the brief's line count and its
`post_as_of_row_present=false` flag — so a silent change in what the data says
fails the suite.

## The sample

- **One entity, six observations.** `examples/_fixtures.py` seeds prices from
  30 days before `as_of` to the day before it, plus one row published after
  `as_of` that the point-in-time cut must not show.
- **One thesis, one forecast.** The forecast case records a 0.65 probability for
  "direction over 1M" and settles it thirty days later with the realized
  outcome.
- **Six settled predictions for calibration.** Four probabilities sit at or
  above 0.5 and two below it; the four high ones all resolved up, so the printed
  `directional_coverage` is `1.0000` by construction of this sample — a property
  of the data, not evidence of skill. A constant probability would still make a
  wrong Brier score look plausible.

## What each case shows

### `case_study_brief.py`

Builds the store, asks the service for the brief at `as_of`
(`core/janus/mcp/service.py:1144` `JanusService.brief`), writes `brief-ACME.json`
and prints the observation/thesis/forecast counts. The row published after
`as_of` is absent from the counts — that is the point-in-time rule visible in
one command.

### `case_study_forecast.py`

Records a prediction with `PredictionLedger.record` (`core/janus/forecast/ledger.py:25`)
and settles it with `PredictionLedger.settle` (`core/janus/forecast/ledger.py:71`),
then reads the settled row back from the ledger. The score printed is the
realized outcome recorded at settlement, not a promise about the future.

### `case_study_calibration.py`

Scores the settled set with `CalibrationService.from_store`
(`core/janus/forecast/calibration_service.py:187`) and prints Brier, expected
calibration error, and how many "up" calls resolved up. The formulas are the
ones in `core/janus/forecast/calibration.py:22`; `docs/CALIBRATION_DRIFT.md`
describes the decay-weighted variant that is not used here.

## What this does not show

- **Not a market sample.** The data is synthetic; no real price, filing or
  transcript is read. Nothing here is a backtest of a strategy.
- **No advice.** It is not investment advice: the numbers only say whether the
  sample's probabilities matched its outcomes. They do not predict returns and
  promise nothing.
- **No costs, fills or execution.** Janus has no broker path, and the examples
  deliberately do not add one.
- **Not a benchmark.** For comparable pack-based numbers, use the technical
  report (#338), which publishes its reproduction script and arrives after this
  PR.
