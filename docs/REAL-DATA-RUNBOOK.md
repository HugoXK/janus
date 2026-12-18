# Real-data walk-forward runbook

This runbook describes how to produce a walk-forward BeliefBench report from a
prices-only panel with `scripts/real_report.py` and the harness in
`core/janus/eval/real_report.py` (issue #730). It is an evaluation report, not
investment advice: no orders are placed, there is no broker or execution path,
and no number here is a claim about future returns.

## What is committed and what is not

- The repository ships one **synthetic fixture** under
  `tests/fixtures/real_report/` (`prices.csv`, `holdout_prices.csv`,
  `sectors.csv`) and its canonical report `expected.json`. The fixture's
  provenance is `synthetic-fixture`; its detail label says `NOT market data`.
  It exists only to prove that a clean checkout can run the harness and get
  byte-identical output.
- **No real market data is committed.** An operator panel is supplied at run
  time, its content is hashed into the report (`panel_sha256`), and the panel
  itself is not redistributed.
- There are no new runtime dependencies: the harness uses the repository's
  existing `numpy` and `pandas` and the standard library.
- The committed BeliefBench holdout pack
  `core/janus/eval/packs/beliefbench_holdout.json` is pinned by
  `core/janus/eval/packs/HOLDOUT.sha256`. It is never used for training, arm
  selection or tuning by this harness.

## One-command fixture run

Run from a clean checkout:

```sh
uv run python scripts/real_report.py --fixture --json
uv run python scripts/real_report.py --fixture --check
```

- `--fixture --json` prints one canonical JSON object to stdout. It is
  byte-for-byte equal to `tests/fixtures/real_report/expected.json` (sorted
  keys, six-decimal floats, trailing newline). `--json PATH` writes the same
  bytes to a file; `--out PATH` writes the deterministic markdown report.
- `--fixture --check` rebuilds the fixture report and compares it with the
  committed expectation. Exit code `0` means it matches; exit code `1` with
  `error [drift]: ...` on stderr means the code or the fixture changed and the
  expectation was not refreshed deliberately.

The fixture report includes a `holdout` section produced from
`holdout_prices.csv`; the holdout is evaluated separately and its training rows
come only from the dev pack (`training_rows_source: "dev-pack"`).

## Operator run

Input panel schema (long CSV, no duplicate `(date, symbol)` and no missing or
non-finite closes):

```csv
date,symbol,close
2024-01-02,AAA,100.25
2024-01-02,BBB,88.10
```

Optional sectors file (`symbol,sector`); symbols without a sector tag use
`equity` in the pack. Dates are ISO dates; they are interpreted as UTC
sessions. The pack builder needs more than
`max(50 sessions, longest horizon)` sessions per symbol (a `1Y` horizon needs
more than 252 sessions).

The repository's existing pack builder can mint the same prices-only pack
without the report wrapper:

```sh
janus eval beliefbench-build \
  --prices /path/to/prices.csv \
  --sectors /path/to/sectors.csv \
  --pack-id my-panel-v1 \
  --out /path/to/packs/my-panel-v1.json
```

`uv run janus eval beliefbench-build ...` is equivalent in a checkout. The
builder's full coverage rule (100 scenarios, five horizons, six tags, all three
regimes) applies unless `--allow-small` is passed; `--allow-small` output is
inspection-only and is not publishable, and this runbook treats such a pack as
not publishable. The generated pack is operator-supplied
(`provenance.authored: "operator-supplied"`), carries
`provenance.panel_sha256`, and must not be committed. To run the report over an
already-built pack, pass `--pack /path/to/packs/my-panel-v1.json` together with
`--prices` and `--allow-external`; the report re-checks `panel_sha256` and
refuses the pack without that explicit flag.

Minimal dev-only report (it mints the pack, verifies `panel_sha256`, and writes
both reports to operator-chosen paths):

```sh
uv run python scripts/real_report.py \
  --prices /path/to/prices.csv \
  --sectors /path/to/sectors.csv \
  --pack-id my-panel-v1 \
  --out /path/to/report.md \
  --json /path/to/report.json
```

Add an explicit one-shot holdout panel:

```sh
uv run python scripts/real_report.py \
  --prices /path/to/prices.csv \
  --sectors /path/to/sectors.csv \
  --holdout-prices /path/to/holdout.csv \
  --pack-id my-panel-v1 \
  --out /path/to/report.md \
  --json /path/to/report.json
```

The operator panel, the generated pack, the reports and any real-data numbers
stay uncommitted in the operator's own storage; only the synthetic fixture under
`tests/fixtures/real_report/` and the synthetic report in
`docs/TECHNICAL-REPORT.md` are committed. Do not add licensed third-party data
or an operator pack to the repository.

Useful options:

| option | default | meaning |
| --- | --- | --- |
| `--horizon` | all (`1D,1W,1M,3M,1Y`) | horizon label to mint; repeatable |
| `--fold-every` | `21` | sessions between fold cuts |
| `--min-train-rows` | `10` | minimum resolved training rows per fold (the learned arms also need at least 4 rows) |
| `--costs-bps` | `10.0` | turnover cost in basis points |
| `--bootstrap` | `500` | seeded bootstrap resamples per arm |
| `--seed` | `7` | seed for the random arm and bootstrap |
| `--require-clean` | off | refuse to write the report when contamination checks find a hit |
| `--pack PATH` | none | evaluate an existing pack JSON instead of minting one |
| `--allow-external` | off | allow a pack whose provenance is not `in-repo` |
| `--allow-holdout` | off | allow loading a holdout-split pack (in-repo packs also verify `HOLDOUT.sha256` beside the pack) |

`--pack` verifies `provenance.panel_sha256` against the supplied panel before
evaluating. An operator-supplied pack is refused unless `--allow-external` is
passed; a holdout-split pack is refused unless `--allow-holdout` is passed, and
an in-repo holdout pack additionally requires its matching
`HOLDOUT.sha256` line. A holdout pack cannot be evaluated as the dev pack; use
`--holdout-prices` (or the harness holdout isolation path) so holdout rows never
enter training or selection.

## What the report contains

- **Provenance** (`provenance`, `provenance_detail`): `synthetic-fixture` for
  the fixture or `operator-panel` for an operator run; the detail records the
  label, `not_market_data`, pack id/version, pack SHA-256, panel SHA-256 and
  split.
- **Config**: arms, bootstrap, costs, fold interval, horizons, minimum training
  rows and seed.
- **Arms**: `always_up`, `always_down`, seeded `random`, `logistic` and `gbdt`.
  The learned arms only read trailing prices at or before the test fold's
  `as_of`; features are `rsi_14`, `return_21d` and breadth.
- **Metrics**: Brier score, log loss, expected calibration error (ECE),
  directional accuracy and citation coverage, per arm and per evaluated fold.
  Aggregate arm metrics carry seeded 95% percentile bootstrap confidence
  intervals (`*_ci`).
- **Costs**: positions are `+1` when probability `>= 0.5` else `-1`; gross
  return is the mean position times the realized close-to-close return;
  turnover is the mean absolute position change; net return is
  `gross - turnover * costs_bps / 10000`.
- **Sample limits**: symbols, date range, session/scenario counts,
  per-horizon/per-regime/per-tag counts, panel SHA-256, bootstrap/seed/CI
  method, costs, skipped folds, leakage-fuzz digest and contamination hits.
- **Folds**: each fold lists `as_of`, `train_rows`, `test_rows`, scenario ids,
  per-arm metrics and forecasts. A fold is skipped when it has fewer resolved
  training rows than the effective minimum; skipped folds are listed with
  `reason: "insufficient_training_rows"` and excluded from aggregates.
- **Holdout** (`holdout`, or `null` when no holdout panel was supplied): the
  same structure with `training_rows_source: "dev-pack"`. Holdout rows never
  enter training, dev features, arm selection or tuning. Evaluate it once and
  do not use its result to revise the dev configuration.

## Walk-forward and leakage guarantees

- Training rows at a test fold's `as_of` are strictly those scenarios whose
  `resolved_at < as_of`. Appending or truncating prices after a fold does not
  change earlier folds.
- Features are computed from trailing closes up to the scenario's `as_of` only.
- The temporal guard (`published_guard`) and `fuzz_temporal_guard` run over the
  panel's observation rows at the last session; the report records `ok`, the
  attack outcomes (`future-row`, `restatement`, `restatement-forward`,
  `duplicate-identical`, `duplicate-conflict`, `shuffled-time`) and the digest.
  A failed guard is a hard error.
- `--require-clean` refuses a pack whose `contamination_report` finds a
  condition such as `post-as-of-import`, `answer-in-evidence`,
  `answer-in-question`, `overlapping-conflict` or `holdout-overlap`, naming the
  scenario, condition and field. Without the flag the hits are still recorded
  in `sample_limits.contamination_hits`.

## Citing an operator-approved real run in docs/TECHNICAL-REPORT.md

A real-market report is published only when the operator approves publication
of the numbers. When it is cited in `docs/TECHNICAL-REPORT.md`, include every
item below beside the number so a reader can tell it apart from the committed
synthetic samples:

- `provenance` (`operator-panel`) and `provenance_detail.panel_sha256` /
  `pack_sha256`, plus pack id and version;
- the report `config` (arms, bootstrap, seed, costs_bps, horizons, fold_every,
  min_train_rows);
- the `sample_limits` block: symbols, date range, sessions/scenarios,
  per-horizon and per-regime counts, skipped folds (with reasons), CI method
  (seeded 95% percentile bootstrap, bootstrap count and seed), costs_bps and
  contamination hits;
- the holdout disclosure (`training_rows_source: "dev-pack"`, that the holdout
  was evaluated once and never trained or selected on), or an explicit statement
  that no holdout was evaluated;
- the no-execution / not-advice line: no orders are executed and the report is
  not investment advice.

The synthetic fixture may be cited in `docs/TECHNICAL-REPORT.md` only when it is
labelled synthetic (`synthetic-fixture`, `NOT market data`); it makes no
real-market claim. Real-data numbers are not committed by this repository, and
no operator panel or pack is redistributed.

## Errors and exit codes

Input and pack errors print one line to stderr, never a traceback, and exit `2`:

```
error [<code>]: <detail>
```

Named codes include `invalid_panel`, `invalid_sectors`, `invalid_pack`,
`invalid_arguments`, `short_history`, `unknown_horizon`, `invalid_fold_every`,
`invalid_costs_bps`, `invalid_bootstrap`, `invalid_min_train_rows`,
`external_pack_refused`, `holdout_refused`, `panel_sha256_mismatch`,
`contamination`, `leakage`, `no_evaluable_folds` and `io_error`. Fixture
`--check` drift is the one exit-`1` case (`error [drift]`).

## Why a real-data number still has limits

Every report carries its own sample limits. A prices-only panel gives a small,
short-horizon, single-modality sample; regimes, tags and horizon counts are
recorded so a reader can see what the aggregate is averaging over. The
repository has no order execution or fill model, costs are a fixed turnover
assumption, and the report makes no claim about future performance. Report the
`sample_limits` block and the disclaimer alongside any headline number.

## Checks

```sh
uv run python scripts/real_report.py --fixture --check
uv run pytest tests/test_real_report.py -q
```

The fixture check is also exercised by the test suite; the committed expectation
should only be refreshed from a clean checkout of the same synthetic inputs.
