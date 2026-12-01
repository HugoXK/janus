# Calibration drift

`janus.forecast.drift` answers a monitoring question the calibration report
does not: **is reliability worse than it was, and which settled forecasts say
so?** It compares a recent window with the equally sized window immediately
before it, at an explicit `as_of`.

This is research tooling. A drift alert is not investment advice and has no
execution path.

## Windows

```
baseline_from        baseline_to == recent_from            as_of
     |-------------------|-------------------|---------------|
        baseline_days        window_days        (future)
```

- The recent window is `(as_of - window_days, as_of]`.
- The baseline is `(as_of - window_days - baseline_days, as_of - window_days]`.
- Only outcomes realized at or before `as_of` are visible. A later settlement is
  counted in `excluded_after_as_of`, never used.
- History older than `baseline_from` is counted in `excluded_before_baseline`.

The overall recent and baseline windows must each hold at least `min_samples`
settled forecasts; otherwise the call raises `InsufficientHistory` rather than
reporting a number it cannot defend.

## Slices and alerts

Each slice reports `n_recent`, `n_baseline`, the recent and baseline metrics,
their deltas, and its own status:

| Status | Meaning |
| --- | --- |
| `ok` | both windows met the floor and no metric crossed its threshold |
| `alert` | at least one metric delta is at or above its threshold |
| `insufficient` | at least one window is below `min_samples` |

Slices are `overall`, then one per `regime`, `horizon`, and `persona`. A null
label is skipped and counted, not guessed: the ledger has no regime column, so
the caller supplies a `{prediction_id: regime}` map and `missing_regime` records
how many points had none.

Metrics are `brier`, `log_loss`, and `ece`. Default thresholds:

| Metric | Default delta |
| --- | --- |
| `brier` | `0.05` |
| `log_loss` | `0.10` |
| `ece` | `0.05` |

An alert fires when `recent - baseline >= threshold`, so a higher metric is
worse. Every alert cites the settled predictions in both windows, newest first,
with `prediction_id`, `outcome_id`, probability, outcome, `realized_at`, and
`source`.

Report status: `degraded` if any alert fires, else `partial` if any slice is
`insufficient`, else `stable`.

## Determinism and provenance

- No RNG, no wall clock. The report is a pure function of the points and
  `as_of`.
- The digest is SHA-256 over canonical JSON of the report content, so the same
  inputs produce the same digest regardless of input order.
- Duplicate prediction ids raise `DuplicateSample`. A malformed probability,
  outcome, label, or naive timestamp raises `InvalidSample`.
- Probabilistic forecasts need a stored `probability` and a settled `score`;
  quantile-only settlements are skipped and counted in
  `skipped_non_probabilistic`.

## CLI

```sh
janus review drift --as-of 2026-04-01T00:00:00+00:00 \
  --window-days 30 --baseline-days 90 --min-samples 20 \
  --threshold brier=0.05 --threshold ece=0.05 \
  --regimes regimes.json
```

`--regimes` is a JSON object mapping prediction id to a regime label. A missing
or stale input is an explicit error: insufficient history and malformed input
exit 1. `--as-of` rejects a naive timestamp before the store is opened.

## MCP

`janus_calibration_drift` is a READ tool. It takes `as_of`, the window sizes,
`min_samples`, optional `thresholds`, and optional `regimes`.

## Limitations

- A drift alert compares two windows of settled forecasts; it does not establish
  the cause of the change.
- A stable slice is not a guarantee of future reliability.
- Regime labels are caller-supplied because the ledger does not store a regime
  on each prediction.
- Slice floors are per window; a thin regime is `insufficient`, never called
  stable.
