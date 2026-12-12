# Model card — rule-based regime label (`rule_based@1.0.0`)

Status: **default, produced by rule, not trained.** Source of truth:
`core/janus/analysis/regime.py` (`classify_regime`; `latest_regime` adds the
provenance); the name and version come from `regime_source.py`. It outputs
`risk-on` / `risk-off` / `range` / `high-vol` / `unknown` (non-finite input) as
the dashboard's one `regime` string; provenance travels as `regime_source` /
`regime_version` and as the optional `regime_model` field; it covers the
shipped label only, not the opt-in research HMM in `regime_model.py`.

## Features and rules

| Feature | Definition | Window |
| --- | --- | --- |
| `volatility` | Realized volatility of daily returns, × √252 | 20 bars |
| `trend` | 50-bar SMA / 200-bar SMA − 1 | 50 / 200 bars |
| `breadth` | Share above each series' 200-bar SMA; `0.5` if absent | 200 bars |

In order: `volatility ≥ 0.35` → `high-vol`; `trend ≥ 0.03` and
`breadth ≥ 0.55` → `risk-on`; `trend ≤ −0.03` and `breadth ≤ 0.45` →
`risk-off`; otherwise `range`.

## Training and observation window

No training step, fitted parameter, or seed. Callers build the feature frame
from rows at or before `as_of`, so a label at `t` cannot see a bar after `t`.
The 200-bar windows mean the first fully-finite label needs ~200 bars; before
that it is `unknown`.

## Known failure modes

- Thresholds (`0.35`, `±0.03`, `0.55/0.45`) are conventions, not estimates; a
  different asset class has a different volatility scale.
- No hysteresis: a value crossing a cut flips the label and back; `unknown`
  is silent, so callers often drop it.
- Missing breadth is filled with `0.5`, removing breadth from the condition.
- One benchmark proxy and vendor backfills revise past labels; point-in-time
  is about rows, not about data revisions.

## Exchangeability limits

Slices are assumed exchangeable within one label, and that is the weak point:
labels are descriptive, not probabilistic; stability holds only until a
structural break, after which one label mixes two distributions and Brier
comparisons across the break lie; forecasts in a slice share trailing-price
conditioning, so errors are not independent; a drift alert says reliability
moved, never that the regime caused it.

## Provenance and promotion

`resolve_regime_source()` is the only naming point: `rule_based` is the default,
`rule_based@1.0.0` is the qualified pair, and an unregistered name is refused; a
drift report given `regime_source="rule_based"` fills `regime_version="1.0.0"`
instead of `unversioned`. Replacing this label needs a registered source, out-of-sample evidence, and a
dashboard-contract change; none is claimed here, and the change-point model,
walk-forward numbers and the calibration AC stay open on `#737`.
