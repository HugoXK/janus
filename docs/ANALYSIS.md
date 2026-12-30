# Analysis

The analysis layer is deterministic and point-in-time. Every feature is computed
from data known at `as_of`, and every materialized vector carries a hash.

## Indicator engine (v1)

`core/janus/analysis/indicators.py` owns the deterministic primitives:

| Indicator | Parameters | Warmup | NaN policy |
| --- | --- | --- | --- |
| SMA | window | window | leading NaN |
| EMA | span | 1 | from first |
| RSI | window | window | neutral 50 |
| MACD | fast/slow/signal | slow | from first |
| ATR | window | window | leading NaN |
| Bollinger | window/num_std | window | leading NaN |
| OBV | none | 1 | from first |
| VWAP | window or cumulative | 1 | leading NaN |
| ROC | window | window | leading NaN |
| Relative strength | benchmark | 1 | leading NaN |

`INDICATOR_SPECS` records each warmup/NaN contract. `indicator_version(name,
**params)` hashes the resolved parameters, so changing a window or a smoothing
constant produces a new identifier instead of silently reusing the old one.
Indicators are causal: a future row cannot change a historical value, and a
test computes each indicator on a prefix to prove it.

## Feature registry (v1)

| Feature | Definition | Notes |
| --- | --- | --- |
| `close` | Latest close | Raw price |
| `return_1d` / `5d` / `21d` | Simple returns | No lookahead |
| `rsi_14` | Wilder RSI(14) | Bounded 0–100 |
| `macd_hist` | MACD histogram | 12/26/9 default |
| `atr_14_pct` | ATR(14) / close | Volatility, scale-free |
| `bb_width_20` | Bollinger width(20) / mid | Volatility regime |
| `obv_slope_20` | 20-day change in OBV | Volume confirmation |
| `relative_strength_63` | Asset vs benchmark, normalized | Optional benchmark |
| `breadth` | Share of names above long MA | Optional breadth series |

The registry lives in `core/janus/analysis/features.py`. A new feature should add
a `FeatureSpec`, a test, and a version bump if the meaning changes.

## Feature store

`core/janus/analysis/feature_store.py` materializes a feature dict:

```python
feature_store.materialize("AAPL", as_of, features, version="v1", source_hash=...)
feature_store.get("AAPL", as_of, names=["rsi_14"])
feature_store.history("AAPL", "rsi_14")
```

- `as_of` must be timezone-aware.
- `get` returns the latest materialization at or before the requested time.
- `features_hash` is a SHA-256 of the canonical JSON feature vector.
- `source_hash` links the vector to the input snapshot.
- Re-materializing the same `(entity_id, as_of, version)` with a different hash
  raises `FeatureConflict`. A real revision must use a new version or pass
  `allow_revision=True` explicitly.

## Dashboard contracts

`core/janus/analysis/dashboards.py` defines:

- `MarketDashboard`: regime, breadth, volatility, indices, `features_hash`,
  and an optional `drift` block per horizon and per regime (calibration
  monitoring; see `docs/FORECASTING.md`). It defaults to `{}`, so a payload
  built without ledger evidence is unchanged.
- `SectorRow` / `SectorDashboard`: relative return, RS ratio, RS momentum,
  quadrant, breadth.
- `StockDashboard`: close, feature dict, `features_hash`.

These models are part of `CONTRACT_MODELS` and the exported JSON Schema.

## Fundamentals and events

`core/janus/analysis/fundamentals.py` turns as-filed SEC facts into revenue,
margin, cash-flow, leverage, growth, EPS, PE, and book-value features. Only
facts published at or before `as_of` participate; a later restatement is visible
only to later views. A fact whose period end is after `as_of` is excluded, and a
fact with no parseable period is listed in `skipped_period` instead of being
dropped silently. Every feature carries the observation ids that produced it,
and missing inputs are listed explicitly. PE provenance lists EPS only, because
the price is caller-supplied and has no observation id; PE is therefore not
reproducible from provenance alone. Non-finite values (`nan`, `inf`) are treated
as missing so a corrupt feed cannot poison the JSON report.

`detect_events` maps filing/news text to earnings, M&A, litigation, insider, and
guidance flags with the supporting observation ids. Patterns match on word
boundaries and ambiguous words require context: `results` needs a financial or
quarterly qualifier, `probe` needs a legal/regulatory qualifier, `settlement`
needs "agreement"/"of"/"settled", and `outlook` needs a company/guidance
qualifier. "Courtesy", "courtyard", "probation", "settlement cycle" and
"analysts probe the outlook" therefore produce no flag.

## Event windows (v1)

`core/janus/analysis/events.py` normalizes tagged earnings, guidance, M&A,
litigation, and insider events into one record (`event_type`, `entity_id`,
`published_at`, `source_observation_id`, `payload`) with a stable `event_id`.
Machine event types are `earnings`, `guidance`, `ma`, `litigation`, and
`insider`; `m&a` is accepted as an alias and normalized to `ma`. Each type has
a default 30-day window (`earnings`, `guidance`, `ma`, `litigation`, `insider`).

An event is visible only when `published_at <= as_of`. A missing or naive
`published_at` raises `EventTimeError` naming `published_at`; it is never
coerced to UTC, and the same rows plus the same `as_of` produce the same flag
vector. An unknown `event_type` raises `UnknownEventType` naming the value. A
row with no `source_observation_id` is skipped and listed in
`skipped_no_provenance`, never dropped silently.

The feature vector carries `event_<type>_<window>d` flags, for example
`event_earnings_30d`, `event_litigation_30d`, or `event_insider_30d`, and every
flag lists the source observation ids that prove it. Window lengths come from
configuration, not constants:
`[data.analysis.event_windows]` in `config.toml` (resolved by
`load_event_windows`); a configured window changes both the flag name and its
lookback.

## Event study (v1)

`core/janus/analysis/event_study.py` measures abnormal returns around an event
instead of eyeballing the window. `EventStudySpec` names the event types, an
inclusive estimation window (default `(-60, -10)` sessions), an inclusive event
window (default `(-5, 5)`), and a floor on the number of events. The
estimation window must end before the event window starts — that rule is enforced
when the spec is built, so a normal-return model cannot see any event-window
session it scores.

Normal return is the mean daily return over the estimation window (a mean
adjustment, not a market model). Each `EventResult` carries the per-session
`ar` list, the `car`, the normal return, and at least one citation id that
resolves to an observation visible at `as_of`. A citation list is all-or-nothing:
if any named id does not resolve at `as_of`, the event is not scored. Events whose
event window is not fully observable at `as_of` are excluded and listed in
`skipped_incomplete_window`; events without a resolvable citation are listed in
`skipped_no_citation`; an event date that is not a session is listed in
`skipped_no_session`. Rows are sorted by `(event_date, entity_id, event_id)` and
the same store plus `as_of` yields byte-identical JSON. Fewer than `min_events`
scored events raises `EventStudyInsufficientError` with `n` and `min_n`; fewer
than ten estimation returns raises it naming the entity.

This is a historical measurement, not a forecast, and nothing here trades.

## Macro betas

`core/janus/analysis/macro_betas.py` estimates how far an entity's daily return
moves when a macro factor moves, using only what was known at `as_of`.

**Direction.** A row's `beta` is the OLS coefficient on the factor's change:
`beta > 0` means a one-unit factor change moves the entity's daily return by
`beta` in return units (a `0.02` beta on a percentage-point rate change is 200
basis points — 2 percentage points — of return per point). `stderr`, `t`, and
`r2` are ordinary least squares statistics with `n - k - 1` degrees of freedom.

**`diff` or `pct`.** `diff` is for level series — rates, credit spreads, an
index level used as a level change — and `pct` for series whose scale is
relative, such as an FX rate or an oil price. The transform is part of the
factor's provenance, so a report says which one produced it.

**Window and floor.** The estimate uses the last `window` common sessions at or
before `as_of` (default 126). Fewer than `min_observations` common sessions
(default 60) reports `status="insufficient_history"` with `beta=None`; it never
silently reports zero.

**Staleness.** A factor whose latest release is older than
`max_staleness_days` marks every row that uses it `stale=true` and adds one
warning, but still reports the estimate: the number is shown, and its age is
shown with it.

**Vintage clock.** Series come from
`janus.data.macro.load_macro_observations`, so a revision published after
`as_of` is invisible. One stored ALFRED pull carries many reference periods at a
single `published_at`, so a series is keyed by the period a value describes
(`value["date"]`, else `valid_from`): the newest `(published_at,
observation_id)` vintage of each period at or before `as_of` wins, and the rows it
supersedes are counted in `superseded_vintages`. Periods are ordered and
transformed first; each change is then dated by the later vintage's publication
day — the first day it could be known — and the changes one release day makes
visible together aggregate into that day's single value (sum for `diff`,
compounding for `pct`). A row that names no reference period is ignored, counted
in `skipped_no_period`, and warned about. `beta_hash` is the SHA-256 of the
canonical report, so the same store, panel, and `as_of` can be checked for byte
identity.

**Sector rows.** Sectors exist only through an explicit `symbol,sector` map
(CLI `--sector-file`). A sector's return is the equal-weight mean of its
members' returns on the days where every member has a return; excluded days are
counted in `provenance["sector_excluded_sessions"]`. A symbol missing from the
map, or a map entry that is not in the panel, is an error naming the symbol.

Limits, stated rather than hidden: a fixed short window is one regime, not a
time-varying beta; factors that are collinear raise an error instead of being
dropped; standard errors are plain OLS, not HAC or robust; a non-positive price
close raises naming the symbol and session instead of becoming an infinite
return; and the output is a historical sensitivity, not a return forecast. This
is research tooling: it does not promise a return and has no execution path.

## Liquidity and capacity

`core/janus/analysis/liquidity.py` turns an as-of OHLCV frame into the numbers a
forecast needs to state a capacity assumption:

| Metric | Definition |
| --- | --- |
| `adv_usd` | mean daily dollar volume over the last `adv_window` bars |
| `latest_dollar_volume_usd` | close × volume on the newest bar |
| `turnover_ratio` | newest volume / mean volume in the window |
| `spread_high_low` | mean `(high − low) / midpoint`; a range-based upper bound |
| `spread_roll` | Roll serial-covariance proxy, clamped at zero |
| `volatility_daily` / `_annual` | standard deviation of daily returns, ×√252 |
| `capacity_bands` | for each participation rate `p`: `adv_usd × p` notional and `0.5 × σ × √p × 10,000` bps of impact |

`turnover_ratio` is **relative volume**, not share turnover: Janus has no
shares-outstanding input on this path. The impact coefficient (0.5) is a stated
prior, not a calibrated execution model. There is no order-routing or execution
path; the report is research context.

A bar frame must carry `close`, `high`, `low` and `volume` in one adjustment
basis. Rows after `as_of` are dropped before validation, so a future row cannot
change an earlier profile. A non-positive price or volume, a duplicate
timestamp, `high < low`, or a missing column raises `LiquidityInputError`. The
newest bar older than `max_staleness_days` raises `StaleLiquidityInput`; fewer
than `min_observations` bars raise `InsufficientLiquidityHistory`. Nothing is
silently filled with zero.

The stored-observation path is `JanusService.liquidity_profile` (MCP
`janus_liquidity`) and the CLI:

```sh
janus liquidity ACME --as-of 2026-02-01T00:00:00+00:00 --window 20 --json
```

It reads `price` observations published at or before `as_of`, prefers adjusted
OHLCV fields when present, filters by `--source` when two feeds overlap, and
returns the observation ids and source names that produced the window. The
computation is O(window); provenance storage is not duplicated.

## Regime baseline

`classify_regime` is a rule-based baseline:

| Condition | Label |
| --- | --- |
| annualized vol ≥ 35% | `high-vol` |
| trend ≥ 3% and breadth ≥ 55% | `risk-on` |
| trend ≤ -3% and breadth ≤ 45% | `risk-off` |
| otherwise | `range` |

The label is `rule_based@1.0.0` (`core/janus/analysis/regime_source.py`); an
omitted `regime_model` selects it and an unregistered name is refused. A
learned model can replace the classifier one registered name at a time without
changing the dashboard contract; see the
[rule-based regime model card](MODEL-CARD-REGIME-RULE-BASED.md) for its
features, window, failure modes and exchangeability limits.

## Regime probability model (v1)

`core/janus/analysis/regime_model.py` fits a **Gaussian hidden Markov model**
(2 states by default: `calm`, `stressed`) over the existing `regime_features`
columns — `volatility`, `trend`, `breadth` — standardized on the fitted window.
It does not re-derive any feature. Emissions are diagonal Gaussians, the fit is
Baum-Welch EM, and the exported state is the newest visible row's *filtered*
posterior `P(state_t | rows <= t)`, so it consumes no future bar. The HMM was
chosen over a change-point model because the dashboard contract asks for a
probability per regime, not a break date: a change-point filter reports
run-length or "changed" mass, while the HMM's posterior maps directly onto the
regime names a dashboard can carry.

```python
from janus.analysis.regime_model import (
    fit_regime_probabilities,
    walk_forward_regime_probabilities,
)

report = fit_regime_probabilities(prices, as_of=as_of, window=252, seed=7)
report.probabilities   # {"calm": 0.02, "stressed": 0.98}
report.model_version   # "regime-hmm-v1"
report.digest          # SHA-256 over the canonical report
```

**`as_of` and determinism.** Rows after `as_of` are dropped before the feature
frame is built. The fit uses the trailing `window` (default **252**) usable
rows, standardizes them on their own mean and standard deviation, and seeds the
only stochastic step — k-means++ emission initialization — with `seed` (default
**7**). States are re-ordered by fitted mean volatility, so `calm` and
`stressed` do not switch between runs. The report records `model_version`,
`seed`, `window`, `observations`, `window_start`, `window_end`, and a SHA-256
`digest`; the same rows, seed, and `as_of` reproduce the same probabilities and
digest. A different `as_of` produces a different window and therefore a
different digest.

**Failure paths.** Fewer usable rows than `min_observations` (default **60**)
raises `InsufficientRegimeHistory` carrying `required` and `observed`; in a
walk-forward run it also names `fold_index`. A non-finite feature row at or
before `as_of` raises `NonFiniteRegimeFeature` naming the feature and row
instead of being dropped. Only the leading indicator warmup (the 200-bar trend
window, before the first fully-finite row) is trimmed; nothing inside the
usable range is silently filled. A naive `as_of`, `window < min_observations`,
`n_states < 2`, or a negative seed raises `RegimeModelError`.

**Walk-forward.** `walk_forward_regime_probabilities(prices, fold_as_ofs=[...])`
refits at each fold and returns one `WalkForwardFold` per fold with its
probabilities and a per-fold `stability` in `[0, 1]`: `1 - total variation`
against the previous fold, where `1.0` means the posterior did not move and
`0.0` means it flipped completely. The first fold has no predecessor and reports
`stability=None`; the aggregate is the mean over the remaining folds. The
`RegimeProbabilityReport` and walk-forward payloads are plain dictionaries, so
the dashboard contract can carry them: `MarketDashboard` gained the optional
`regime_probabilities`, `regime_stability`, and `regime_model` fields. They are
empty by default, and the existing `regime` label is unchanged.

**Assumptions.** Features are the baseline's point-in-time regime features;
Gaussian emissions are an approximation, and the two states are volatility
states, not the baseline's `risk-on` / `risk-off` / `range` taxonomy. Regimes
are assumed to persist (the transition matrix is fitted, not imposed), the
window is assumed representative, and EM is assumed to reach a useful local
optimum from the seeded start. There is no online or streaming update.

**Limits.** The fit is in-sample and uncalibrated: `0.98` is not a claim that
98% of such days were `stressed`. Well-separated regimes push posteriors to
0 or 1, and a window containing only one active regime splits it arbitrarily,
so state meaning is relative to the fitted window and a walk-forward fold can
be unstable without the market changing. There is no macro, options, or
cross-asset feature, no BIC/state-count selection, and no GPU or new
dependency — the path is pure NumPy and remains offline-testable.

**Why `classify_regime` stays the default.** It is auditable, deterministic,
cheap, and already wired into the dashboard contract; the HMM is research
context until calibration and out-of-sample evidence justify promotion.
Promoting it would relabel dashboards, which is a separate, explicit change.

### Model card and version pinning

`janus regime card [--json]` prints the static card from
`core/janus/analysis/regime_model.py`. It records the feature list, the
252-row default window and 60-row minimum, the two state names and their
volatility ordering, the known failure modes, the exchangeability assumption,
and the promotion criteria. Every `RegimeProbabilityReport` already pins
`model_version` and a SHA-256 `digest` over its seed, window and posterior, so
a consumer can reject an unknown version instead of silently reading a
different model.

### Out-of-sample evaluation

`janus regime evaluate` compares the HMM label with the rule-based label as a
*calibration slice*. It is deliberately not a forecast model:

```bash
# Prices are date,close[,breadth]; forecasts default to the settled ledger.
janus regime evaluate \
  --prices prices.csv \
  --forecasts settled.csv \
  --as-of 2026-02-01T00:00:00Z \
  --bootstrap 1000 --min-bin 5 --json
# A store-backed run:
janus regime evaluate --prices prices.csv --db janus.db
```

On the committed 420-row fixture, the same command evaluates to
`verdict=inconclusive` with a negative point estimate: `delta=-0.0206`
(rule Brier minus HMM Brier), 95% CI [-0.0595, +0.0213], `folds_fitted=22`,
and `eligible_instants=22`:

```sh
uv run janus regime evaluate \
  --prices tests/fixtures/regime/prices.csv \
  --forecasts tests/fixtures/regime/forecasts.csv
```

The prices fixture lives at `tests/fixtures/regime/prices.csv` and its generated
forecasts at `tests/fixtures/regime/forecasts.csv`. `rule_based@1.0.0` stays
the dashboard/default label, and the HMM (`gaussian-hmm` / `regime-hmm-v1`)
remains research-only, not promoted: the 95% interval straddles zero, so the
committed evidence does not justify a dashboard-contract change.

The forecasts CSV is `prediction_id,as_of,probability,outcome,realized_at
[,horizon]`. The protocol is:

- Both label sets are point-in-time. The HMM is refit at each distinct
  prediction `as_of` (or at evenly spaced folds under `--max-folds`) on rows
  at or before that instant; the rule label comes from the same trailing
  features. A prediction before the first usable fold is `insufficient`, not
  forward-fitted.
- For each forecast, the base rate for its label is estimated only from
  outcomes whose `realized_at` is at or before that forecast's `as_of`, with
  Laplace smoothing. A label needs `--min-bin` earlier outcomes before it is
  scored.
- The paired difference (rule Brier minus HMM Brier) is bootstrapped over
  predictions. The verdict is `hmm_better` only when the 95% interval is
  entirely above zero, `rule_better` when it is entirely below, and
  `inconclusive` otherwise.
- A negative or inconclusive result is printed and exits zero. Only
  `--require-improvement` turns the verdict into a gate. Nothing is promoted:
  the result is evidence for a separate dashboard-contract change.

`by_regime` also reports the forecast Brier and the calibration gap
(`|mean probability - observed rate|`) per label, so a reader can see which
cohort carried the difference. The report carries the model card and its own
digest, so the same prices, forecasts and seed reproduce it exactly.

The report names two different depths. `folds_fitted` is the number of HMM
refits behind the labels that were returned, after any early folds dropped for
insufficient history; `eligible_instants` is the number of distinct prediction
instants that survived warmup. They differ when `--max-folds` caps the walk:
several instants then share one fold, and the printed `folds_fitted` is the
walk-forward depth, not the number of labelled instants.

### Regime-sliced drift provenance

`build_drift_report` and `build_dashboard_drift` accept `regime_source` and
`regime_version`, and both the JSON and the dashboard block always name them.
The defaults stay `caller-supplied` / `unversioned` because the ledger stores no
regime per prediction; naming a registered labeller fills that labeller's
version (`rule_based` → `1.0.0`, `gaussian-hmm` → `regime-hmm-v1`).
`janus regime drift --prices ... --db
...` builds that report directly from settled forecasts, so a drift alert can
be traced to the model that defined the cohorts.

The limit is exchangeability: a forecast cohort is treated as comparable
within a label until the market changes. A drift alert can therefore mean the
label stopped meaning the same thing, not only that reliability moved. The
report says so in its `limitations` and names the source and version that
would have to be re-evaluated before changing the slice.

### Evaluation limits

The score tests the *label* as a slicing variable, not the HMM's posterior
calibration. A regime label can group forecasts well and still produce an
overconfident posterior, or vice versa. The base rate is a deliberately simple
recalibration; a production promotion would compare it with the existing
isotonic and decay-weighted calibrators, on a larger and more varied sample,
with a pre-registered decision rule. Until then the rule-based label remains
the default and the HMM stays an opt-in research field.

## Sector rotation

`rrg_coordinates` computes RS ratio and RS momentum normalized around 100 from
the raw relative-strength series and preserves the four quadrants. By default
(`smoothing="none"`) the output is the unsmoothed coordinates, byte-identical
to the original simplified RRG. The opt-in `smoothing="jdk"` mode applies the
standard JdK presentation smoothing to both series before quadrant
classification; any other value raises `SectorSmoothingError`.

The raw series are:

- `rs_ratio = 100 * rs / rolling_mean(rs, window)`, where `rs = sector_price /
  benchmark_price` and the benchmark is forward-filled to the sector index.
- `rs_momentum = 100 * rs_ratio / rs_ratio.shift(momentum_window)`.

With `smoothing="jdk"`, each `rs_ratio` and `rs_momentum` series is replaced by
a trailing 5-period weighted moving average with weights `1, 2, 3, 4, 5`
(oldest to newest), normalized by `15`:

`smoothed[t] = (1*x[t-4] + 2*x[t-3] + 3*x[t-2] + 4*x[t-1] + 5*x[t]) / 15`

The window is trailing only: there is no look-ahead and no back-fill. A point
is computed only when all five observations ending at that point are finite;
otherwise it is `NaN`. `rrg_coordinates` still returns one row per sector
carrying the latest point's `rs_ratio`, `rs_momentum`, and `quadrant`.
`sector_snapshot` forwards `smoothing` and keeps its existing `fillna(100.0)`
for the two RRG axes.

| Quadrant | RS ratio | RS momentum | Reading |
| --- | --- | --- | --- |
| `leading` | ≥ 100 | ≥ 100 | relative strength is strong and still improving |
| `weakening` | < 100 | ≥ 100 | relative strength is weak but improving |
| `lagging` | < 100 | < 100 | relative strength is weak and deteriorating |
| `improving` | ≥ 100 | < 100 | relative strength is strong but deteriorating |

A non-finite ratio or momentum is classified `neutral` and is not placed in a
quadrant. Contract-version 2 does not change the thresholds.

## Sector fundamentals contract (contract-version: 2)

`sector_snapshot` returns one row per sector with the price rotation columns
above plus two nullable fundamental fields and a coverage note:

| Column | Source | Missing policy |
| --- | --- | --- |
| `pe_ratio` | caller-supplied row, or `price / eps` when only those are given and `eps > 0` | `None` |
| `revenue_growth_yoy` | caller-supplied row | `None` |
| `coverage` | computed per sector | `ok`, `partial`, `not-yet-published` or `missing` |

The sector contract is **2**. The bump records the added fields and is
documentation-only: no runtime `VERSION` constant is introduced and the
returned frame carries no version key, so there is one description of the
contract instead of a constant that can drift from it.

The fundamentals input is a long frame (one row per sector vintage) with a
`sector` column or a sector index. When a `published_at` column is present:

- only rows with `published_at <= as_of` participate;
- the latest visible vintage per sector wins, and a tie keeps the later input
  row;
- `as_of` is required and must be timezone-aware; a naive value raises
  `ValueError`.

The dashboard consumes the frame directly; no separate join is needed:

```python
snapshot = sector_snapshot(
    sector_prices,
    benchmark,
    fundamentals=sector_rows,  # sector, pe_ratio, revenue_growth_yoy, published_at
    as_of=datetime(2026, 2, 1, tzinfo=timezone.utc),
)
# columns: rs_ratio, rs_momentum, quadrant, breadth, relative_return_63d,
#          pe_ratio, revenue_growth_yoy, coverage
```

Rows whose sector is missing or not present in the price frame are skipped and
counted in `frame.attrs["skipped_fundamentals"]`; a row whose `published_at` is
unparseable is counted there too. A negative `price` or a non-positive
`shares_outstanding` raises `SectorFundamentalsError` naming the sector and the
field. Validation runs only on the selected, visible row, so a corrupt newer
vintage cannot change an earlier as-of view.

A sector with no fundamentals keeps `None` in both fields; `fillna(0.0)` is
forbidden for this contract. `coverage` distinguishes a sector with no linked
rows (`missing`) from one whose only rows are later than `as_of`
(`not-yet-published`) and from a selected row that carries just one of the two
fields (`partial`). The price columns keep their documented fill values
(`100.0` for the RRG axes, `0.0` for relative return and breadth).

**Limits.** Both fundamentals are caller-supplied sector aggregates, not a
vendor feed: Janus has no live consensus or revision estimate on this path.
`revenue_growth_yoy` is trailing-year revenue growth, not an earnings-revision
series, and `pe_ratio` inherits the accounting regime behind `eps` and the
price's timestamp, so it is not comparable across sectors without checking
those inputs. Coverage is per sector, not per field. The frame is deterministic
for the same inputs and `as_of`: no wall-clock and no network are read.

## Options-implied (v1)

Options features are **reads** over one stored chain snapshot. A snapshot is an
`Observation` of kind `option_chain` (see `docs/DATA_MODEL.md`); nothing here
fetches or downloads a chain. `options implied` reports stored implied
volatilities; `options greeks` solves volatility from the mid and applies a
European Black-Scholes-Merton pricer. `yfinance` has no historical chain
endpoint, so a point-in-time provider or a nightly operator capture is
split-out. The committed fixtures under `tests/fixtures/options/` are the
format such an ingestion path must satisfy. The offline path is:

```sh
janus options import --input PATH --db PATH --source operator --json
```

The importer validates the fixture shape, requires `id` to be
`options:<entity>:<capture ISO>`, and requires `raw_hash` to be the SHA-256 of
the canonical `value` JSON. It writes one row, is idempotent for the same
snapshot, and refuses different content for an existing id without modifying
the store. Invalid input exits `2`, names the offending field, and writes
nothing.

```sh
janus options implied --entity ACME --as-of 2026-02-15 \
  --max-age-hours 96 --db ~/.janus/janus.db --json
```

```sh
janus options greeks --entity ACME --as-of 2026-02-15 \
  --max-age-hours 96 --rate 0.05 --dividend-yield 0.0 \
  --db ~/.janus/janus.db --json
```

`options greeks` selects the same newest snapshot at or before `--as-of`, uses
the same mid rule, and never reads a stored `implied_vol`. For each contract it
solves the European Black-Scholes-Merton implied volatility from the mid over a
fixed `[1e-8, 3.0]` bracket, then evaluates greeks. Time to expiry is
`(expiry - as_of.date()).days / 365.0`; an expiry at or before `as_of` is an
error naming it. `--rate` and `--dividend-yield` are flat continuously
compounded decimals (default `0.0`); no curve is bootstrapped. Delta is per
1.00 spot, gamma per 1.00 spot squared, vega per 1.00 volatility, theta per
year (`-dPrice/dT`), and rho per 1.00 rate. A solved IV above `3.0` is an
error, not a clamp, and a mid at or outside its no-arbitrage bound is an error,
not a clamped price. Any failing contract fails the whole read; no JSON is
emitted. The text surface prints one line per contract with expiry, right,
strike, mid, solved IV percent, delta, vega, and snapshot provenance.

### Snapshot selection

`select_snapshot` takes the newest row with `published_at <= as_of`; ties break
on the observation id, so store and insertion order cannot change the pick. No
row at or before `as_of` is `insufficient data`. The newest row older than
`max_age_hours` (default **96**) against `as_of` is a **stale** error naming the
snapshot id and its age in hours. The age is measured against `as_of`, not
wall-clock, so a replay is reproducible. Staleness is an error, never a filter.

### Metrics

All values are decimals: `0.32` is 32%. `skew_95_105` and `term_slope` are
returned as decimal IV differences (`0.06` means six vol points); the text
surface multiplies by 100 and prints `+6.0p`.

- `atm_iv` — the strike shared by a call and a put nearest
  `underlying_price`; **ties choose the lower strike**. The value is the mean of
  that strike's call and put `implied_vol`.
- `skew_95_105` — `iv(call nearest 0.95·S) − iv(call nearest 1.05·S)`. Positive
  means downside is bid. A candidate must sit within **±2.5%** of the target;
  otherwise the metric is `insufficient data` naming the missing moneyness. The
  tolerance is never widened.
- `term_slope` — `atm_iv(front) − atm_iv(back)` with expiries sorted by date,
  `front` and `back` named in the output. Fewer than two expiries reports
  `insufficient data` for this metric while the per-expiry rows still print.
- `put_call_oi` — `Σ put open_interest / Σ call open_interest`, per expiry and
  for the whole chain. Zero call OI is an error, not infinity.
- `implied_move_pct` — `(call_mid + put_mid) / S` at the ATM strike of the front
  expiry, `mid = (bid + ask) / 2`. A crossed quote (`bid > ask`) or a missing
  `bid`/`ask` is an error naming `(right, strike, expiry)`; `last` is never
  substituted for a mid.

`options implied` reads `implied_vol` from the snapshot and never solves it.
Its skew is **moneyness**-defined rather than delta-defined. `options greeks`
is the pricing path: it solves IV from the mid under the European
Black-Scholes-Merton assumptions above and never reads a stored `implied_vol`.
For `options implied`, an `implied_vol` outside `[0, 3.0]` is a data-quality
error — it catches a percentage that was not converted instead of silently
rescaling it. A contract without `implied_vol` is `insufficient data` for
`options implied`; the whole snapshot without one says so.

Every expiry row and the summary carry `snapshot_id`, `observation_id`,
`published_at`, `strikes_used`, and `expiries_used`, so each number can be
audited by hand. Failures exit **3** with a typed message naming the contract,
snapshot, or missing moneyness; the JSON payload is never emitted for a failed
read.

### Limitations

No chain ingestion or capture job, no delta skew, no vol-surface interpolation
or arbitrage checks, no forward/dividend/rate curve, no American exercise (the
pricer is European only), no FX on strikes, and no feature-store
materialization in this slice. One snapshot is one underlying and one currency.
Open interest must be present for every contract; a missing value fails closed
rather than being read as zero.

## Sentiment features (v1)

Sentiment is an **optional** read over local fixture rows: one row is
`(source, published_at, score, credibility)`. Nothing here fetches a feed,
scrapes social media, or downloads a paid dataset; the committed fixture under
`tests/fixtures/sentiment/items.json` is the format an ingestion path must
satisfy.

```sh
janus sentiment features --as-of 2026-02-24T00:00:00+00:00 \
  --input tests/fixtures/sentiment/items.json --json
```

### Offline import and stored reads

`janus sentiment import --entity ID --input PATH --db PATH [--source NAME] [--json]`
reads a JSON list of objects with non-empty `source`, timezone-aware `published_at`,
finite `score` in `[-1.0, 1.0]`, and a `credibility` tier (extra fields preserved),
validating every row before writing anything. The row `source` stays in `value["source"]`;
`--source` sets only top-level provenance (default `import`), never a missing row `source`.
Invalid rows exit `2` naming the row index and field and write nothing.

Each row becomes one `Observation(kind=sentiment)` with the row's `published_at`,
import-time `observed_at`, the row fields in `value`, and content-addressed id
`sentiment:<entity>:<sha256 hex of canonical row JSON>` over
`json.dumps(row, sort_keys=True, separators=(",", ":"), ensure_ascii=False)` (UTF-8);
`raw_hash` is `sha256:` plus that digest. Identical re-import leaves the row unchanged
(including `observed_at`) without duplicating it; different content, even at the same
`source`/`published_at` with another `score`, gets a distinct id and both survive.
`--json` reports `entity_id`, `source`, `status`, `imported`, `unchanged`, sorted `ids`.

`janus sentiment features --as-of T --db PATH --entity ID [--half-life-hours H] [--json]`
reads all stored `sentiment` rows for the entity, applies the `published_at <= T` cut in
memory (future rows count in `coverage.items_dropped_future`), rebuilds items from
`value["source"]`, the observation's `published_at`, `value["score"]` and
`value["credibility"]`, and returns byte-identical JSON to the equivalent `--input` list.
`--db`/`--entity` are exclusive with `--input` and must be paired (exit `2`); a malformed
stored `value` exits `2` naming the observation id. Store mode opens the database read-only
(`mode=ro`) and writes nothing: a missing store, a foreign SQLite file or a store whose
schema is behind this build exits `1` with `store_unavailable` and never creates or migrates
a file.

### Point-in-time and decay

Only rows with `published_at <= as_of` participate; a row published later is
excluded and counted in `coverage.items_dropped_future` (a dropped future row
is normal filtering, not an error). The cut happens **before** the rest of the
row is validated: `published_at` is read on every row, and a row that does not
participate cannot fail the replay because of a score or credibility tier that
did not exist at `as_of`. Rows that do participate are still validated loudly.
The `--input` loader applies that cut before it validates a row too, so a
fixture, the same rows passed to the library, and stored rows produce the same
score. The store-backed read first requires every stored `value` to carry the
four item fields (a missing one exits `2` naming the observation id) and then
applies the cut before score/credibility validation.
`published_at` and `as_of` must carry a timezone offset — a naive timestamp is
rejected by field name on any row rather than guessed into UTC.

Each row gets `w = credibility * 0.5 ** (age_hours / half_life_hours)` with
`age_hours = (as_of - published_at) / 3600`, and
`sentiment_score = Σ(w·score) / Σw`. The default half-life is 24 hours and is
configurable via `--half-life-hours`; the effective value is echoed as
`sentiment_half_life_hours`. Credibility is a closed set: `primary = 1.0`,
`secondary = 0.6`, `social = 0.3`. An unknown tier raises
`UnknownCredibilityTier` naming the tier and the accepted set.

Decay is exponential, not a linear window: an item one half-life older weighs
exactly half as much. As soon as one row weight is subnormal (below
`2**-1022`) or has underflowed to `0.0`, every weight is rebuilt by subtracting
the smallest age before the exponent: one common factor, so the weighted mean is
unchanged mathematically, while the ratio between rows is no longer built from
subnormal floats and a lone aged row reports its own score instead of `1.0`.
The exponent is computed from the age difference rather than `exp(log w_i -
max log w)`, so an exact tier ratio such as `social/primary = 0.3` stays exact.
A row that still underflows after the shift is counted in
`coverage.items_dropped_aged` — that is what "aged out" means, not a silent
zero. Ordinary ranges never take the shift, so their output is bit-identical;
a zero total, which the shift makes unreachable, stays a typed
`SentimentInputError` (CLI exit 2) rather than a traceback. Rows are ordered by
`(published_at, source, score, credibility)` internally — a total order, not
just a stable one — so the same rows and `as_of` produce byte-identical JSON
even when tie-sharing rows are shuffled in the input.

### Coverage and limits

- Output is `as_of` (the cut the numbers were read at, echoed so a saved JSON
  file is interpretable on its own), `sentiment_score`, `sentiment_items`,
  `sentiment_half_life_hours`, and `coverage` (`items_used`,
  `items_dropped_future`, `items_dropped_aged`, `sources`).
- "No data" is `sentiment_score = null` with `items_used = 0`; a measured zero
  is `0.0` with `items_used = 1`. A missing source is never back-filled with a
  default value.
- `score` must be finite and lie in `[-1.0, 1.0]`; anything else is a typed
  input error, not a clamped value. A fixture that is not a JSON list, or not
  decodable UTF-8 text, is the same typed input error (CLI exit 2).
- **Coverage:** local fixtures only — no paid feeds, no live or real-time
  endpoints, no social scraping. The producer is offline and deterministic.
- **Optionality:** the feature is opt-in; nothing in the forecast engine reads
  it in this slice.
- **`short_interest` (delivered offline):** `janus short-interest import`
  validates and stores one local snapshot (`short_interest:<entity>:<settlement_date>`,
  canonical `sha256:` raw hash), and `janus short-interest features --entity ID
  --as-of T` reads the newest stored row at or before the cut, ties broken by
  observation id. A row older than `--max-age-days` (default 30) against
  `as_of` is a stale error (exit 3), never a silent filter. A `--max-age-days`
  value outside the `timedelta` range is a usage error (exit 2). The payload carries
  `short_interest_pct = short_interest_shares / float_shares` as a decimal and
  `days_to_cover` exactly as stored; the read opens an existing store
  read-only (a missing `--db` exits 1 and creates no file), and missing data,
  staleness and undecodable or out-of-range rows fail closed (exit 3). No
  live, paid or free source is wired: this is an offline import and read
  surface only, and no forecast engine reads it yet.
- No return promises and no execution path; this module only scores rows that
  are already on disk.

## Persona-conditioned retrieval (v1)

A persona changes **which evidence is retrieved**, not the prose that describes it.
`core/janus/persona/retrieval.py` ranks a supplied corpus of news/filing evidence
with the existing `PersonaPolicy.score`/`rank` (the scoring formula is unchanged);
the persona contributes weights over evidence categories, and nothing more.
A persona is never turned into a prompt role-play.

- **Point in time:** `rank_evidence(items, persona, *, as_of, limit=None)` admits
  only evidence with `published_at <= as_of`. Evidence published later is counted
  in `excluded_published_after` and reported, never dropped silently. A naive
  `as_of` or `published_at` is `EvidenceInputError("as_of must be timezone-aware")`
  / `("evidence <id>: published_at must be timezone-aware")` — the field name is
  in the message; nothing is coerced to UTC.
- **Determinism:** the ranking is score-descending with ties broken by evidence
  id, so shuffling the input cannot reorder it, and the same corpus, persona and
  `as_of` produce the same ranking byte for byte.
- **Auditability:** `RankedEvidence.to_record()` is the review payload —
  `retrieval` (`persona-weights-v1`), `persona_id`, `persona_name`, `as_of`,
  the resolved `weights`, the ranked `evidence_ids`, per-item `scores`,
  `excluded_published_after` and `reason`. A review can therefore show why this
  persona retrieved this evidence.
- **Failure states:** an empty corpus (or a corpus entirely after the clock) is
  an explicit empty ranking with a `reason`, not an error; an empty weight
  vector, an empty profile, or a profile whose weights are all zero or negative
  is `PersonaWeightsError` naming the persona. A duplicate or empty evidence id,
  an empty text, or `limit <= 0` is `EvidenceInputError`.
- **Non-goals:** no embedding or vector search, no LLM re-ranker, no index, no
  fetching of news or filings — the caller supplies the corpus. No return
  promises and no execution path.

## Persona fitness windows (v1)

`core/janus/persona/evolution.py` is the pure part of the epic's promotion gate
("no persona is promoted without held-out evidence"). It adds no scoring model:
`persona_probability` from the tournament is the only score function.

- **Split:** `split_windows(scenarios, as_of, holdout_fraction)` cuts by
  `resolved_at` — at or before `as_of` is training data, after it is held out —
  so no held-out row can influence the fitness a candidate was fitted on. There
  is no random split and no per-row sampling; shuffling the input cannot move a
  row across the cut.
- **Floor, not a knob:** `holdout_fraction` is the minimum share of the sample
  the holdout must carry. A sample with less held-out evidence is refused
  (`EvolutionError("holdout_too_small")`) rather than reported: a promotion
  decided on too little held-out data is the failure the gate exists to stop.
  Values outside `(0, 1)`, an empty scenario set, an empty holdout
  (`holdout_empty`, naming `as_of`) and an empty training window are typed
  `EvolutionError`s with a stable `.code`.
- **Fitness:** `fitness(scenarios, persona, as_of)` returns exactly
  `{persona_id, n, brier, log_loss, score}`. `n` counts only rows resolved at or
  before `as_of`; appending a later row leaves its canonical JSON byte-identical.
  `score` is `1 - brier` (higher is better, in `[0, 1]`).
- **Determinism:** no RNG and no wall clock is read; the same fixture, persona
  and `as_of` produce the same JSON sha256.

## Persona evolution artifacts (v1)

`evolve()` is the offline run around the existing gate; `janus persona evolve`
is its CLI boundary. It adds no scoring model and no store write on the read
path.

- **Two cuts, one interval:** `fitness_cut` ends the fitting data and `as_of`
  ends the evaluation data. The gate scores only rows in
  `(fitness_cut, as_of]`, the same right-open interval
  `evaluate_promotion()` uses. Rows after `as_of` are counted in `ignored_n` and
  cannot change the verdict.
- **Report:** `winner`, `decision`, `incumbent_id`, `candidate_id`,
  `heldout_delta`, `seed`, `persona_digest`, both cuts, `train_n`, `holdout_n`,
  `ignored_n`, both scores, and the versioned id/version/digest. `artifact_digest`
  is the sha256 of every other field, so the same fixture and personas are
  byte-identical across runs.
- **Versioning:** a promotion writes a new row addressed by the candidate digest
  (`<incumbent>@<digest12>`) with `rules["parent_id"]` and a
  `rules["evolution"]` record (both scores, both cuts, the delta and the seed).
  The lineage module's `rules["fitness"]` is left to its own calibration and
  drawdown metrics rather than inventing a third one. `created_at` is the run's
  `as_of`, never the wall clock,
  so the stored digest is reproducible. A second run is idempotent; a different
  payload at the same id is a named `promotion_conflict`, never an overwrite.
- **Safety gate:** `no_promotion` (including a tie) writes nothing, and
  `promote()` refuses to be called on it so a caller cannot mistake "the
  incumbent stays" for a version. The incumbent row is never mutated.
- **Optional dependency:** the pure run never imports AgentDescent. The
  `[evolution]` extra is the seam for the AgentDescent proposal source; asking
  for `--proposer agentdescent` without it raises
  `EvolutionError("dependency_missing")` with the install hint, never a
  traceback, and `import janus` is unaffected.
- **AgentDescent is only a proposal source:** it is seeded with the incumbent's
  canonical 9-dimension profile JSON (`SingleSlot`), sees only scenarios with
  `resolved_at <= fitness_cut`, and its mapped result is a candidate `Persona`
  scored by the unchanged gate on `(fitness_cut, as_of]`. The gate remains the
  only promotion authority. The offline `run`/`propose`/`reward` callables are
  deterministic and need no model key; a model-backed proposer is a separate
  decision. Refusals: `agentdescent_failed`, `agentdescent_unmappable` and
  `agentdescent_tasks_invalid` exit 2; `dependency_missing` and
  `promotion_conflict` exit 1.

## Attribution and the luck null (v2)

`core/janus/review/attribution.py` replaces the heuristic split for the cases a
review needs to argue about: which candidate deserves the credit when candidates
move together, and how much of the result a coin could have produced. The
heuristic `simple_attribution` stays public and keeps its behaviour — the new
report is additive.

- **Shapley:** `shapley(candidates, worth)` enumerates every coalition and
  returns the exact Shapley value of the game, so the arithmetic carries no
  sampling error and the result does not depend on candidate order.
- **Game used by `attribute`:** `worth(S)` is the share of outcome variance the
  coalition `S` explains (`corr^2` between the coalition's summed contributions
  and the outcome). Shares are these values normalised to sum to `1.0`; a
  negative share means the candidate worked against the outcome.
- **Luck:** `attribute` returns `{"payload_version": 2, "as_of", "shares",
  "luck": {"point", "lo", "hi", "seed", "draws", "alpha"}}`. The luck point is
  `1 - explained`, i.e. the part of the outcome the evidence does not account
  for. The `lo`/`hi` band is the spread of a seeded permutation null (default
  200 draws) that destroys the evidence/outcome pairing, applied symmetrically
  and clipped to `[0, 1]`; a pure-noise corpus therefore reports `1.0` with its
  upper bound pinned there.
- **Reproducing the band:** the v2 payload echoes `seed`, `draws` and `alpha`
  inside `luck`, so a saved report carries the parameters that determine its
  band. The defaults are `seed=0`, `draws=200` and `alpha=0.05`; the same inputs
  and parameters are byte-identical, and changing only `seed` leaves the shares
  unchanged but moves the band. The three-key v1 payload is replaced; there is
  no compatibility flag.
- **Point in time:** `as_of` is required, tz-aware, and part of the payload; the
  same `as_of`, parameters and inputs produce byte-identical JSON — within a
  process and across processes, because a coalition's `frozenset` order is
  sorted before it is summed.
- **Failure states:** no observations, fewer than two candidates, a candidate
  with no observations, a non-finite contribution, a naive `as_of`, an invalid
  `seed` (must be an integer; `bool` rejected), an invalid `draws` (must be a
  positive integer; `bool` rejected), an invalid `alpha` (must be a finite
  number strictly between 0 and 1; `bool` rejected), or a game whose values are
  all zero raise `AttributionError` naming the candidate or field. No path
  returns a zero-filled split.
- **Approximation:** Shapley is exact *for the game it is given*. The game is
  that candidates contribute additively to the outcome; correlated candidates
  break that assumption, so the shares are an attribution of the linear signal,
  not a causal claim. The luck band assumes exchangeable observations. No LLM
  judgement, no new data source, no execution or advice.

## Tests

- `tests/test_breadth.py` — advances/declines, new highs/lows, McClellan, TRIN.
- `tests/test_regime.py` — volatility, trend, regime labels.
- `tests/test_sector.py` — relative returns, RRG quadrants, breadth.
- `tests/test_features.py` — feature vector, hash, point-in-time store.
- `tests/test_sentiment.py` — fixture coverage, exponential decay, point-in-time cut, typed input errors, CLI and byte-stable output.
- `tests/test_liquidity.py` — ADV/spread/turnover/impact formulas, as-of cut,
  typed missing/stale failures, provenance, CLI and MCP service.
- `tests/test_dashboards.py` — dashboard models and contract registration.
