# Calibration drift

`janus.forecast.drift` answers a monitoring question the calibration report
does not: **is reliability worse than it was, and which settled forecasts say
so?** It compares a recent window of `window_days` with the `baseline_days` window
immediately before it, at an explicit `as_of`.

Research tooling only: a drift alert is not investment advice and has no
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

Either overall window below `min_samples` raises `InsufficientHistory` rather
than reporting a number it cannot defend.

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

Metrics are `brier`, `log_loss`, and `ece`; defaults `0.05`, `0.10`, and
`0.05`. An alert fires when `recent - baseline >= threshold`, so a higher metric
is worse. Every alert cites the settled predictions in both windows, newest
first, with `prediction_id`, `outcome_id`, probability, outcome, `realized_at`,
and `source`.

Report status: `degraded` if any alert fires, else `partial` if any slice is
`insufficient`, else `stable`.

## Determinism and provenance

- No RNG, no wall clock. The report is a pure function of the points and
  `as_of`.
- The digest is SHA-256 over canonical JSON of the report content, so the same
  inputs produce the same digest regardless of input order.
- Duplicate prediction ids raise `DuplicateSample` unconditionally, before any
  window rule drops a row. A malformed probability, outcome, label, or naive
  timestamp raises `InvalidSample`.
- Probabilistic forecasts need a stored `probability` and a settled `score`;
  quantile-only settlements are skipped and counted in
  `skipped_non_probabilistic`.
## CLI and MCP

`janus review drift --as-of <ISO> [--db PATH] [--window-days 30]
[--baseline-days 90] [--min-samples 20] [--threshold METRIC=VALUE]...
[--regime-map FILE] [--json]` requires a timezone-aware cut, reports four
slice kinds, and prints `DriftReport.to_dict()` on `--json` (human output:
`status`, `as_of`, alerts, `digest`). `--threshold` repeats for `brier`,
`log_loss`, and `ece`; `--regime-map` reads `{prediction_id: regime}` for
settled predictions, refuses unknown ids by name, and counts unmapped rows in
`missing_regime` (no map keeps `caller-supplied` and omits regime slices).
Exit `0` for `stable`/`partial`/`degraded`, `2` for malformed options or an
invalid map, `3` for `InsufficientHistory` with the shortfall on stderr.
MCP `janus_calibration_drift` mirrors the options, requires `as_of`, returns
the report plus `provenance: computed`, and refuses a bad map with
`invalid_regime_map`.

## Limitations

- A drift alert compares windows; it does not establish the cause of a change.
- A stable slice is not a guarantee of future reliability.
- Regime labels are caller-supplied: the ledger stores no per-prediction
  regime, and a thin slice is `insufficient`, never called stable.
