# Forecasting

Janus forecasts **probabilities and scenarios**, not prices.

## Forecast types

- Direction probability over a horizon (1D, 1W, 1M, 3M).
- Return quantiles.
- Regime probability (risk-on, range, risk-off, high-vol).
- Event probability (earnings beat, drawdown risk, guidance cut).
- Scenario tree with explicit assumptions and falsifiers.

## Feature families

| Family | Examples |
| --- | --- |
| Trend | MA/EMA distance, MACD, ADX |
| Momentum | RSI, ROC, relative strength |
| Volatility | ATR, Bollinger width, realized vol |
| Volume | OBV, VWAP, volume profile |
| Breadth | % above 50/200 DMA, advance/decline, new highs/lows |
| Fundamentals | valuation, growth, margins, revisions |
| Macro | rates, curve, credit spreads, dollar, commodities |
| Sentiment | news, social, put/call, skew, short interest |
| Flows | ETF flows, institutional positioning |

## The right way to use RSI

RSI is a feature, not a signal.

- Condition on the regime: oversold in an uptrend is different from oversold in
  a downtrend.
- Normalize with percentiles or z-scores; do not compare raw RSI across assets.
- Combine with trend, volume, breadth, and fundamentals.
- Test parameter robustness; do not cherry-pick RSI(14).
- Backtest with walk-forward, costs, and multiple-testing corrections.
- Record the RSI value, regime, and forecast together so calibration can tell you
  whether RSI actually helped.

## Calibration

Every prediction is scored after the outcome:

- Brier score for binary events.
- Log loss for probabilistic forecasts.
- Reliability curve and expected calibration error.
- Quantile coverage for interval forecasts.

A forecast that is accurate but overconfident is not a good forecast.

## Quantile coverage

`janus forecast coverage` judges the intervals that were actually recorded, not
a model fitted after the fact. It reads settled ledger rows whose stored
`quantiles` are non-empty and whose outcome carries both prices, and scores the
price return `r = (end_price - start_price) / start_price`, before fees.

- The level pair is the numerically smallest and largest stored level, labelled
  from the parsed levels as `0.100000-0.900000`, with nominal `hi - lo`; two
  spellings of one level (`0.1`, `0.10`) land in one tally, never two.
- A row is a hit when `lo <= r <= hi`. A level is `ok` within `0.05` of nominal,
  `off` outside it, and `insufficient` below `--min-n` rows (default 20,
  matching the `0.75`-`0.85` band `tests/test_quantiles.py` pins).
- Each level reports a Wilson 95% interval at the pinned
  `z = 1.959963984540054`; with zero rows `coverage` and both bounds are `null`.
- Unscorable rows (a missing or non-positive price, an unparseable level key, an
  interval with no width, a boolean value, a duplicate level or a value that
  falls with the level) are listed under `skipped` with a reason; `rows_examined`
  counts candidates and `rows_used` counts scored rows. The last three only
  occur in rows written before the validator landed, and they are refused
  rather than scored on a narrower envelope than they stored.
- `--horizon` narrows to one horizon; `--as-of` keeps only forecasts stamped at
  or before it, each scored by its own final settlement. Without it the whole
  ledger is in scope.
- Output is deterministic: sorted keys, six-place floats, `skipped` ordered by
  `prediction_id`, so one database renders the same bytes every run.

A quantile is only written when it can be judged later: at least two levels in
`(0, 1)` whose keys carry no surrounding whitespace, numeric values that are not
booleans and do not decrease with the level, and a widest pair with `hi > lo`.
The CLI and the MCP tool share that rule and refuse to write a row that breaks
it. Recording happens *before* settlement and scoring after it — coverage
measured on intervals drawn afterwards would be a story, not a test.

## Baseline model

`LogisticDirectionModel` is a dependency-free logistic regression over
`rsi_14`, `trend`, and `breadth`. Features are standardized before fitting, the
model carries a `ModelCard`, and `to_dict` / `from_dict` include the
hyperparameters as well as the coefficients so a run is reproducible. It is a
baseline, not a trading strategy; there are no transaction costs and no claim of
alpha.

## Gradient-boosted quantiles

`janus.forecast.gbdt.GradientBoostedQuantileModel` is the nonlinear baseline: one
additive model of shallow regression trees per requested quantile, fitted on the
pinball-loss gradient. The pinball loss is linear almost everywhere, so its
second derivative is zero and the Newton leaf is the mean gradient. Splits come
from quantile-spaced histogram candidates, not a random search, so two runs with
the same data and `seed` reproduce the same trees; `predict` sorts the per-quantile
outputs so a crossing cannot leave the model. `predict(x, horizon=h)` widens the
interval by `sqrt(h)` around the median; that is a random-walk scaling assumption,
not a fitted term. It needs only numpy, and `to_dict` / `from_dict` round-trip the
trees plus the input width, so a review can recompute any prediction and a restored
model rejects columns it was not fitted on. No transaction costs, no execution, no
claim about future returns.

## Regime-conditioned quantiles

`janus.forecast.regime_quantiles` conditions return quantiles on the regime
labels from `analysis/regime.py`. `forward_state_probabilities` is a single
forward pass: `P(state_t | labels_0..t)` depends only on the prefix, so step `t`
cannot move when later data arrives — the property a point-in-time forecast
needs. The model never smooths, because smoothing is lookahead. A regime with
fewer than `min_observations` weighted observations falls back to the pooled
sample and reports `pooled=True` with its own `observations` count instead of
dropping the regime silently. The caller supplies the prior and transition
matrix and records them with the forecast.

## Correlated scenario paths

`janus.forecast.scenario_paths.simulate_paths` replays joint history in
whole-row blocks: one row index feeds every asset, so the simulated paths keep
same-day correlation without a copula dependency. `block_size` trades structure
for variety — larger blocks keep more of the original serial dependence but
offer fewer distinct starts; the default of 5 covers a trading week. The output
carries `quantiles_by_asset` in the shared `QuantileForecast` shape, the terminal
correlation matrix, and `direction_probability()`, whose value can be passed to
`generate_scenario_tree` without changing that function. Simulated paths are a
description of history's joint moves, not a forecast of realized returns, not
investment advice, and not an execution path.

## Hierarchical pooling

`janus.forecast.hierarchical` is a second, deliberately small model class: a
logistic likelihood over `rsi_14`, `trend`, and `breadth` whose intercept and
slopes are global while entity, sector, and regime each carry an offset with a
shared Gaussian prior. That is partial pooling: a group with four rows borrows
strength from the pool instead of being trusted on its own, and a group with one
row does not silently become a point estimate.

The model is fixed by the following choices, and every one of them is visible in
the artifact rather than inferred:

- Standardization: features are z-scored with the mean and population standard
  deviation (`ddof=0`) of the fit window.
- Priors: `b0, b ~ N(0, 100^2)` (precision `1e-4`), and each offset
  `u_g ~ N(0, tau^2)` with `tau = 1.0` by default and `--tau` to override it. A
  fixed hyperprior is deliberate; estimating `tau` needs a marginal likelihood.
  `--tau 0` pins every offset to zero and collapses the two groups onto the same
  probability, which is the executable definition of full pooling.
- Fit: MAP by Newton, stopping at `max|delta theta| < 1e-10` and failing after
  200 iterations instead of returning a number that is not converged.
- Prediction: `p_up` is `sigmoid(eta_hat)`, the posterior median under the
  Laplace approximation, with
  `ci90 = [sigmoid(eta_hat - 1.6448536269514722*sd), sigmoid(eta_hat + 1.6448536269514722*sd)]`
  and `sd = sqrt(z' Sigma z)`. There is no RNG and no quadrature: the interval
  only needs `eta ~ N(eta_hat, sd^2)` and a monotone link.
- A probe whose entity, sector, or regime was not a training level contributes
  that offset as zero and reports `seen=no`. A new ticker is a fact, not missing
  data, so this is not an error.

`as_of` is a hard cut. A training row counts only when its outcome existed at
`as_of`; the fixture convention is `resolved_at = as_of + 30 days`, so a row that
resolves after the fit date cannot move the estimate. A replay that used such a
row would be lucky rather than honest. A future `--as-of` is refused with exit
code 2, matching the ledger's own refusal of a future timestamp.

Rows are sorted by `(as_of, entity, sector, regime, rsi_14, trend, breadth,
outcome)` before any statistic, the artifact is canonical JSON, and floats are
rounded to 12 decimals before hashing. Two fits on the same input are
byte-identical and a shuffled dataset hashes to the same `digest`, so the
artifact is a reproducible object rather than a log line. `predict` recomputes
that digest and refuses an artifact whose numbers were edited after the fit.

### Subcommands

- `janus forecast hierarchical fit --dataset <f> --as-of <ISO> --out <f> [--tau 1.0] [--json]`
  writes the artifact and prints `n_training=59 entities=8 digest=<16 hex>`.
- `janus forecast hierarchical predict --model <f> --input <f> [--json]` prints
  one line per probe in input order:
  `T00 tech risk-on p=0.899000 ci90=[0.655873,0.976509] sd=0.936991 seen=yes`.
- `janus forecast hierarchical walk-forward --dataset <f> --probes <f> --dates <f> --out <f> [--tau 1.0]`
  refits once per date and writes JSONL sorted by `(as_of, probe index)`, one
  line per pair: `{"as_of","entity","p_up","ci90","sd","n_training"}`. Each
  date's lines are reproduced by fitting that date standalone, so the replay is
  not a second arithmetic path.

Inputs are JSON. A dataset is
`{"version":1,"rows":[["<date>","<entity>","<sector>","<regime>",rsi,trend,breadth,outcome], ...]}`;
probes are `{"rows":[{"entity","sector","regime","features":{...}}]}`; `--dates`
is a JSON list of ISO timestamps.

### Failure states

Exit 0 is success. Exit 2 is a usage error: a future `as_of`, a negative `--tau`,
malformed JSON, an unknown dataset or artifact version. Exit 3 is insufficient
data and names the cause: `hierarchical: fewer than 2 settled rows at as_of ...`,
`hierarchical: missing feature rsi_14 in row 3`, `hierarchical: constant feature
breadth in the fit window`. Exit 4 is a numerical failure -- a non-finite
Hessian, `hierarchical: Newton did not converge in 200 iterations`, or a replay
mismatch -- and it never degrades into a probability.

The committed check is `tests/fixtures/hier126.json` with
`tests/test_hierarchical.py`; it pins the three posteriors, the interval widths,
the `--tau 0` collapse, the `as_of` cut, and the walk-forward replay. The fixture
is synthetic and the card claims no predictive skill: it checks arithmetic and
the honesty of the `as_of` rule, not returns. There is no transaction cost, no
per-horizon pooling, and no calibration layer on top -- those are separate cards.

## Model registry

A forecast must be reproducible months later, so every fitted model can be
written as a content-addressed artifact. The registry is a local file store, not
a database table, and adding it required no migration.

- `ModelRegistry()` writes to `$JANUS_HOME/models/<artifact_id>.json` (default
  `~/.janus/models/`); `JANUS_HOME` redirects the store. Each file is canonical
  JSON (sorted keys, tight separators) written with an atomic replace.
- `artifact_id` is the SHA-256 of the canonical JSON of the model card,
  parameters, feature values and hash, data snapshot, code version, and artifact
  version. `created_at` is excluded, so saving identical content is idempotent
  and the id stays stable.
- `save(model, features=..., data_snapshot=..., code_version=...)` records the
  fitted parameters and card, computes `features_hash` with
  `janus.analysis.features.features_hash`, and defaults `version` to the model
  card's version.
- `load(ref)` accepts a full 64-hex id, a unique id prefix of at least four
  characters, or an exact version. A missing or ambiguous reference raises
  `ArtifactNotFoundError`; an ambiguous one names every candidate id. A file
  that is not valid JSON or no longer re-hashes to its name raises
  `ArtifactCorruptError`.
- `replay(ref, features=...)` rebuilds the model from the artifact and returns
  the same probability as `predict_one`; supplying a different feature vector
  raises `FeatureHashMismatchError`.
- The ledger links a prediction to an artifact through the existing
  `model_version` column with the convention
  `<version>@<artifact_id[:12]>` (for example `logit-v1@0123456789ab`).
  `resolve_prediction(prediction)` loads that artifact and requires the
  prediction's `features_hash` to match, so a foreign feature snapshot is
  refused. This is a convention carried in an existing column, not a schema
  field.
- `janus model list [--json]` lists artifacts, oldest first. Skipping is
  deliberate: a corrupt file is left out so one bad artifact cannot hide the
  rest, and its path is warned about on stderr. Text mode therefore still exits
  0. `--json` exits 1 when anything was skipped, printing the readable
  artifacts and naming the corrupt paths on stderr, because a short JSON list
  must not read as a complete one.
- `janus model show <ref> [--json]` prints one artifact. A missing or corrupt
  artifact exits 1 with `artifact not found: ...` or `artifact corrupt: ...`
  on stderr.

## Calibration service

`CalibrationService` fits Platt scaling or isotonic regression and reports:

- Brier, log loss, ECE, and a reliability curve;
- slices by regime, horizon, and persona when metadata is supplied;
- `from_store` over settled predictions, so the report is built from the ledger.
  It reads the horizon and the thesis's persona id; pass `regime_resolver` to
  add regime slices, or call `report` with explicit metadata.

## Forecast combination

`janus.forecast.combination` stacks the open forecasts of one thesis instead of
trusting a single model:

- A member is the `(model_version, horizon)` pair, rendered as
  `model_version:horizon` (for example `baseline-v1:1M`). Keying by model alone
  made the normal case — one model forecasting 1M and 3M on the same thesis —
  collide, so the stack could not carry both; keying by the pair also measures a
  model's Brier score per horizon instead of pooling horizons together. Each
  member's weight is proportional to `1 / max(brier, brier_floor)` over its
  settled outcomes, so a model that was right more often earns more say.
- `max_weight` (default `0.5`) caps any single member. When a member hits the
  cap, its excess is redistributed across the uncapped members in proportion to
  their raw weights. A stack whose member count makes the cap infeasible (`cap *
  members < 1`) is refused rather than silently diluted.
- `min_members` (default 2) and `min_history` (default 10) fail closed per
  member. A member with too few settled outcomes is removed from the stack and
  listed in `excluded` with its count and the floor it missed, so a fresh model
  cannot borrow credibility from one lucky call and still cannot quietly veto
  the calibrated ones. An excluded member carries no weight at all — it is not
  a member with weight `0`, which would keep counting in `effective_members`.
  If every member is excluded the command refuses with
  `insufficient_members` (exit `1`) instead of reporting an uncalibrated
  number.
- Only outcomes resolved at or before `as_of` set a weight, and only forecasts
  stamped at or before `as_of` count — on both sides: a forecast dated after the
  query is excluded from the stack, and a prediction created after the query is
  excluded from the calibration history even when its outcome was settled with a
  backdated `realized_at`, so it cannot calibrate with information that did not
  exist yet.
- Members are sorted by name and the payload hashed, so the same members and
  history produce the same `digest`. The exclusions are part of the hash, so a
  stack that dropped a member cannot reuse the digest of one that kept it. The
  result is a weighted probability with every member's id, weight, Brier, and
  sample count; it is not written to the ledger and claims no out-of-sample
  skill.
- `disagreement` is the spread of the member probabilities (`max - min`), and
  `ensemble_brier` is the weight-weighted member Brier, i.e. the Brier the
  stack would be expected to score if its members kept their current
  calibration. `disagreement` is **not** a confidence score: it measures how
  far apart the models are, not how likely the combined number is to be right.
  Two models that disagree violently produce a wide spread, and a wide spread
  is a reason to read the members, not a reason to trust the average; two
  models that agree can be wrong together, and the same spread says nothing
  about that. The stack's own Brier cannot be measured from member history, so
  `ensemble_brier` describes the inputs, not the ensemble's realized skill.
- The text report prints `disagreement` and `ensemble_brier` on the summary
  line and every member's `brier` beside its weight, plus one line per excluded
  member and one per missing family.
- Members come from three record families: `logistic` (a stored probability),
  `quantile` (a row that carries quantiles) and `regime` (a regime-conditioned
  model version). The ledger has no family column, so the row shape decides.
  The report names the families that contributed and, for each one that did
  not, the reason — no such row on the thesis, a row without a probability, or
  a member the history floor excluded. A family that never showed up is named
  rather than silently skipped, so a single-model thesis cannot be read as an
  ensemble of three. The family is a provenance label: it does not change the
  weights. Nothing here selects or promotes a family; that is a separate
  decision this command does not take.

```sh
janus forecast combine <thesis-id> --as-of 2026-02-01T00:00:00+00:00 \
  --max-weight 0.5 --min-members 2 --min-history 10 --json
```

The cap limits concentration, not correlation: two members that read the same
signal can still move together, and the report says so.

## Conformal prediction

`janus.forecast.conformal` adds split-conformal direction sets and return
intervals on top of settled forecasts. The guarantee is distribution-free and
finite-sample: with `n` exchangeable calibration samples, the prediction set
contains the true label with probability at least `1 - alpha` on a new exchangeable
point. That exchangeability assumption is the limitation, so the report also
shows empirical coverage on a held-out time slice, per horizon and regime.

- Direction: nonconformity is `1 - p(up)` for an up outcome and `p(up)` for a
  down outcome. A probe returns the labels whose conformal p-value is greater
  than `alpha`, the `p_values` themselves, and `calibration_size`.
- Intervals: the nonconformity is `|actual - point|`; the half width is the
  `ceil((n + 1)(1 - alpha))`-th smallest residual, and `predict(point)` returns
  `point +/- half_width`. A point forecast without a `0.5` quantile, or a
  realized value without an explicit return or start/end price, is skipped and
  counted rather than imputed.
- `alpha` must be strictly between 0 and 1, and the calibration set must have
  `ceil((n + 1)(1 - alpha)) <= n` samples. A short set raises
  `InsufficientCalibration`; the service reports `status: "insufficient_data"`
  naming the count and the minimum instead of returning a weak bound.
- `as_of` is a hard cut on `realized_at`. A sample without a resolution time is
  an explicit error, because an as-of calibration cannot place it in time; a
  sample that resolves after `as_of` is excluded, not silently included.
- Samples are ordered by `(resolved_at, prediction_id)` before the split; the
  first `n - evaluation` calibrate and the tail evaluates. Scores are sorted, so
  a shuffled input produces the same calibration and the same prediction set.
  The artifact carries `version: "conformal-v1"` and refuses an unknown version.

`JanusService.conformal_report` builds both sections from settled predictions
and returns the calibration and evaluation prediction ids as provenance. The
CLI and MCP surfaces share it:

```sh
janus conformal --as-of 2026-02-01T00:00:00+00:00 --alpha 0.1 --json
```

Text mode prints one line per section and exits 1 when both sections are
`insufficient_data`; `--json` always emits the full report. The default is
`--min-calibration 20 --min-evaluation 10`, so a store with fewer than 30
settled predictions says so rather than fabricating coverage. This is research
tooling: coverage is a property of the calibration sample, not a claim that a
forecast is profitable, and there is no execution path.

## Time-decayed online calibration

`janus.forecast.online_calibration` recalibrates on settled forecasts with a
recency weight instead of treating a two-year-old outcome like yesterday's:

- `weight = 0.5 ** (age_days / half_life_days)` measured back from `as_of`. The
  default half-life is 90 days; `--half-life-days` sets it explicitly.
- The fit is a weighted Platt map (`a * logit(p) + b`) solved by Newton with
  backtracking and a ridge prior centered at the identity (`a=1, b=0`). The
  prior is what keeps an all-one-class or saturated sample finite; it is echoed
  in the report.
- `effective_samples = (Σw)² / Σw²` and the fit fails closed below
  `min_effective` (default 10). A short or stale sample raises
  `InsufficientOnlineCalibration` naming the effective size; the service reports
  `status: "insufficient_data"` rather than returning the prior as a calibrated
  probability.
- Only outcomes resolved at or before `as_of` enter. A prediction without a
  probability or with a non-binary outcome score is counted as `skipped`; an
  outcome that resolves after `as_of` is counted as `excluded_after_as_of`.
- `by_regime` fits one map per regime when that slice's effective size clears
  the minimum, and reports `insufficient_data` with the reason otherwise. The
  service accepts a `regime_resolver`; without one every sample is
  `unclassified`, because the ledger does not persist a regime snapshot.
- The drift alarm compares the recent cohort (`as_of - drift_window_days`) with
  the older reference cohort. Both need `min_effective` outcomes; otherwise the
  status is `insufficient_cohorts` with the counts. When both are present,
  `delta = recent_brier - reference_brier` and `alarm` is `delta > threshold`
  (default 0.05). This is a cohort heuristic, not a significance test.
- Samples are sorted by `(resolved_at, prediction_id)` before weighting, so a
  shuffled input produces the same artifact. The version is
  `online-platt-v1`.

```sh
janus calibration --as-of 2026-02-01T00:00:00+00:00 --half-life-days 90 \
  --min-effective 10 --drift-window-days 180 --drift-threshold 0.05 --json
```

The CLI exits 1 when the pooled fit is `insufficient_data` and prints the
weighted Brier before/after plus `alarm=ALARM|ok`. `--json` always emits the full
report, including provenance prediction ids and the stated limitations.

## Calibration drift on the dashboard

The market dashboard carries a `drift` block so a panel can show whether
reliability moved without re-running a report by hand. `build_market_dashboard`
accepts `drift=` and `MarketDashboard.drift` defaults to `{}`, so a payload built
without ledger evidence is unchanged; the panel fixture shows the shape.

The block is shaped per horizon and per regime:

```json
"drift": {
  "status": "ok",                 // ok | drift | insufficient_sample
  "recent_samples": 42,
  "baseline_samples": 60,
  "min_samples": 20,
  "window": {"recent_days": 30, "baseline_days": 90, "recent_from": "...", "baseline_from": "..."},
  "thresholds": {"brier": 0.05, "log_loss": 0.1, "ece": 0.05},
  "by_horizon": {"1M": {"status": "ok", "recent_brier": 0.118, "reference_brier": 0.104,
                         "delta": 0.014, "threshold": 0.05, "samples": 42,
                         "n_recent": 18, "n_baseline": 24}},
  "by_regime": {"risk-on": {"...": "same keys"}},
  "regime_source": "caller-supplied",
  "regime_version": "unversioned",
  "digest": "..."
}
```

- `regime_source` and `regime_version` name the labeller that defined the
  cohorts. A caller-supplied label is `caller-supplied` / `unversioned`; an
  HMM-labelled report uses `gaussian-hmm` / `regime-hmm-v1`. A relabel changes
  which cohort each forecast belongs to, so the pair belongs in the payload.

- The statistic is the recent-versus-baseline comparison already defined in
  `forecast/drift.py`: the recent window is `(as_of - recent_days, as_of]` and
  the baseline is the equally sized window immediately before it. Thresholds are
  per metric and default to `brier=0.05`, `log_loss=0.10`, `ece=0.05`.
- `status` is `drift` when any slice's Brier delta reaches its threshold, `ok`
  when every slice is below it, and `insufficient_sample` when a cohort has fewer
  than `min_samples` settled outcomes. Below the floor the block still reports
  the counts (`recent_samples`, `baseline_samples`, `min_samples`) so the panel
  can name the gap instead of hiding the panel.
- Only outcomes settled at or before `as_of` count, and `as_of` cuts both
  cohorts. A naive timestamp is rejected by the CLI and by the service; it is
  never coerced to UTC.
- `disagreement`-style labels do not apply here: drift is a cohort comparison,
  not a confidence score, and a `stable`/`ok` reading is not a promise about
  future reliability.

## Manual recalibration and calibrator versions

`janus calibration recalibrate` pins one calibrator version from a stated
window. It does not run on a schedule and it does not promote the version into
`forecast/` models by itself; an operator decides when to pin and which version
to use.

```sh
janus calibration recalibrate --as-of 2026-02-01T00:00:00+00:00   --window-days 180 --min-samples 20 --half-life-days 90 --min-effective 10 --json
```

- The window is `(as_of - window_days, as_of]` on `resolved_at`. The version row
  stores `as_of`, `window_start`, `window_days`, the settled sample count, the
  evidence prediction ids, the half-life and effective sample size, and the
  fitted `a`/`b`.
- `digest` is a SHA-256 over the window, the evidence rows (prediction id,
  probability, outcome, settlement time), and the fitted map, so the same inputs
  reproduce the same digest. The `calibration_version` table is append-only and
  keyed by that digest: re-running the same inputs returns `status: unchanged`
  and adds no row, while changed samples produce a new row and leave the old one
  untouched.
- A window below `--min-samples`, or a fit below `--min-effective`, prints
  `insufficient_sample` with the counts, exits 1, and writes nothing, so the
  previous calibrator stays current. A storage failure exits 2 with the previous
  version still intact (the insert is the only write).
- The command is reproducible: no RNG, no wall clock in the digest, and samples
  are sorted by `(resolved_at, prediction_id)` before fitting.

## Settlement

`SettlementService` resolves a prediction through a resolver and writes the
outcome through the append-only ledger. The first resolver is
`DirectionOutcomeResolver`: it labels `up` / `down` / `flat` from a start/end
price pair and scores a P(up) forecast as 1 for `up`, 0 otherwise. It rejects a
prediction whose target is not `direction` or `up`, so the P(up) convention is
explicit. A settled prediction cannot be settled twice.

## Debrief and persona weighting

`AttributionEngine` decomposes an outcome into technical, fundamental, macro,
sentiment, and luck contributions and normalizes them to a share of 1.
`debrief_prediction` stores the attribution and lessons as a `Review`.

`janus review narrate <prediction-id> [--as-of <ISO>] [--json]` renders an
offline narrative debrief from the stored prediction, outcome, and review. It
is read-only and deterministic. Every sentence cites the stored fact ids it
restates (`[prediction:<id>]`, `[outcome:<id>]`, `[review:<id>]`), and every
number in a sentence must appear in the facts it cites: `validate_narrative`
rejects an unknown citation, an uncited sentence, or an uncited number (it
checks citations and numbers only, not entailment). Missing optional data is
printed as `insufficient data — ...` rather than filled in. With `--as-of`
(default: now) only a prediction whose `as_of` and a review whose `created_at`
are at or before the cut are visible, and an outcome realized after the cut is
reported as missing; the latest visible review is used, and a newer prediction
or a cut with no visible review is refused with the cut named. The template
makes no provider or network call,
writes no row, and contains no advice, return promise, or broker field.

`PersonaPolicy` maps a taste profile to feature weights and ranks evidence by
category. Two personas can therefore read the same evidence differently; the
weights are stored with the `Persona` and are auditable.

## Persona tournament

`PersonaTournament` runs every stored persona over the same fixed scenario set,
so a result cannot be cherry-picked from a favorable subset. It reports Brier,
log loss, ECE, hit rate, and max drawdown by persona, with deterministic
bootstrap intervals. The report always includes the scenario count, persona
count, seed, and bootstrap size.

## Counterfactual replay

`CounterfactualReplay` answers "what if we only knew X?" from the prediction's
`as_of` snapshot. It can remove evidence ids, add observations that were valid
and published at that time, override feature values, or swap the persona. The
report keeps the recorded probability separate from the replayed baseline and
explains the delta. Swapped evidence published after `as_of` raises
`CounterfactualLeak`; the original evidence list never contains future rows.

```bash
janus counterfactual <prediction-id> --remove <observation-id> --persona <id>
```

## Walk-forward evaluation

`WalkForwardSplitter` creates rolling train/test windows with explicit purge and
embargo gaps. `WalkForwardBacktester` re-fits the model per fold, reports Brier,
log loss, accuracy, gross and net returns, and turnover. Costs are reported in
basis points; no performance number is meaningful without them. Non-monotonic
timestamps raise `LeakDetected`, and the same inputs produce the same report.

## Anti-lookahead rules

1. Every query carries `as_of`.
2. Fundamentals use as-filed data, not restated data.
3. Macro uses ALFRED vintages when available.
4. Prices are adjusted consistently; corporate actions are explicit.
5. Backtests use delisted names where possible.
6. Predictions are written before outcomes and never edited.

## LLM role

LLMs extract evidence, write narratives, generate scenarios, and explain
counterfactuals. They do not compute indicators, size positions, or invent
prices. Deterministic code owns every number that can be checked.
