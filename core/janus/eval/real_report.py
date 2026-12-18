"""Walk-forward harness and report for a prices-only BeliefBench pack (#730).

The harness is deliberately narrow and honest about its scope:

* input is a prices-only panel (``date,symbol,close`` plus optional sector tags);
  the pack is built by ``real_pack.build_walk_forward_pack`` so every question
  is fixed at an ``as_of`` and resolved from a later close;
* folds are cut by ``as_of``; a test fold's training rows are only scenarios
  whose ``resolved_at`` is strictly before the fold's first ``as_of``;
* five deterministic arms are scored (``always_up``, ``always_down``, seeded
  ``random``, ``logistic`` and ``gbdt``); the learned arms read only trailing
  prices at or before the cut;
* a holdout panel is evaluated separately and never enters training, feature
  computation for dev, or arm selection;
* the report has sorted keys, six-decimal floats, and no wall-clock, path or
  environment value, so two runs are byte-identical.

There is no execution path, no broker integration and no return promise. Costs
are explicit and the sample limits travel with every number.
"""

from __future__ import annotations

import hashlib
import json
import math
import random
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

import numpy as np
import pandas as pd

from ..analysis.features import compute_features
from ..forecast.baseline import LogisticDirectionModel
from ..forecast.calibration import (
    brier_score,
    expected_calibration_error,
    log_loss,
)
from ..forecast.gbdt import GradientBoostedQuantileModel
from .beliefbench import (
    BeliefBench,
    BeliefBenchPackError,
    Scenario,
    contamination_report,
    verify_holdout_digest,
)
from .leakage import (
    LeakageError,
    TemporalRow,
    fuzz_temporal_guard,
    published_guard,
)
from .real_pack import (
    HORIZONS,
    MIN_HISTORY,
    PackBuildError,
    build_walk_forward_pack,
    panel_sha256,
)

ARMS: tuple[str, ...] = ("always_up", "always_down", "random", "logistic", "gbdt")
FEATURE_NAMES: tuple[str, ...] = ("rsi_14", "trend", "breadth")
DEFAULT_BOOTSTRAP = 500
DEFAULT_SEED = 7
DEFAULT_COSTS_BPS = 10.0
DEFAULT_FOLD_EVERY = 21
DEFAULT_MIN_TRAIN_ROWS = 10
GBDT_MIN_SAMPLES_LEAF = 2
MIN_MODEL_TRAIN_ROWS = 2 * GBDT_MIN_SAMPLES_LEAF
PLACES = 6
PROBABILITY_EPSILON = 1e-6
DISCLAIMER = (
    "No orders are executed; this report is not investment advice and makes "
    "no claim about future performance."
)


class RealReportError(ValueError):
    """A named input or report failure (CLI exit code 2)."""

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"[{code}] {detail}")


def _round_float(value: Any) -> Any:
    if isinstance(value, bool) or value is None:
        return value
    number = float(value)
    rounded = round(number, PLACES)
    return 0.0 if rounded == 0.0 else rounded


def _round_json(value: Any) -> Any:
    if isinstance(value, float):
        return _round_float(value)
    if isinstance(value, dict):
        return {key: _round_json(item) for key, item in sorted(value.items())}
    if isinstance(value, (list, tuple)):
        return [_round_json(item) for item in value]
    return value


# ---------------------------------------------------------------------------
# Input loading


def _normalise_panel(prices: pd.DataFrame) -> pd.DataFrame:
    """Validate a wide close panel and return a canonical copy."""

    if not isinstance(prices, pd.DataFrame):
        raise RealReportError("invalid_panel", "panel must be a pandas DataFrame")
    if prices.empty or not len(prices.columns):
        raise RealReportError("invalid_panel", "panel is empty")
    if not isinstance(prices.index, pd.DatetimeIndex):
        raise RealReportError("invalid_panel", "panel index must be a DatetimeIndex")
    frame = prices.copy()
    frame.columns = [str(column) for column in frame.columns]
    if frame.index.tz is None:
        frame.index = frame.index.tz_localize("UTC")
    else:
        frame.index = frame.index.tz_convert("UTC")
    frame = frame.sort_index()
    frame = frame.reindex(sorted(frame.columns), axis=1)
    if frame.isna().any().any():
        raise RealReportError("invalid_panel", "panel is missing a close for at least one (date, symbol)")
    try:
        frame = frame.astype(float)
    except (TypeError, ValueError) as exc:
        raise RealReportError("invalid_panel", f"close values must be numeric: {exc}") from exc
    if not np.isfinite(frame.to_numpy(dtype=float)).all():
        raise RealReportError("invalid_panel", "panel contains a non-finite close value")
    if any(not symbol.strip() for symbol in frame.columns):
        raise RealReportError("invalid_panel", "panel contains an empty symbol")
    return frame


def panel_from_long_frame(frame: pd.DataFrame) -> pd.DataFrame:
    """Turn a long ``date,symbol,close`` frame into a canonical wide panel."""

    if not isinstance(frame, pd.DataFrame) or frame.empty:
        raise RealReportError("invalid_panel", "panel is empty")
    missing = [column for column in ("date", "symbol", "close") if column not in frame.columns]
    if missing:
        raise RealReportError(
            "invalid_panel", "missing column(s): " + ", ".join(missing)
        )
    work = frame[["date", "symbol", "close"]].copy()
    if work["date"].isna().any() or work["symbol"].isna().any():
        raise RealReportError("invalid_panel", "panel has an empty date or symbol")
    work["symbol"] = work["symbol"].astype(str)
    if any(not symbol.strip() for symbol in work["symbol"]):
        raise RealReportError("invalid_panel", "panel contains an empty symbol")
    try:
        work["date"] = pd.to_datetime(work["date"], utc=True, format="mixed")
    except (TypeError, ValueError) as exc:
        raise RealReportError("invalid_panel", f"malformed date value: {exc}") from exc
    if work["date"].isna().any():
        raise RealReportError("invalid_panel", "panel has an invalid date value")
    try:
        work["close"] = work["close"].astype(float)
    except (TypeError, ValueError) as exc:
        raise RealReportError("invalid_panel", f"malformed close value: {exc}") from exc
    if not np.isfinite(work["close"].to_numpy(dtype=float)).all():
        raise RealReportError("invalid_panel", "panel contains a non-finite close value")
    if work.duplicated(["date", "symbol"]).any():
        raise RealReportError("invalid_panel", "duplicate (date, symbol) row")
    try:
        prices = work.pivot(index="date", columns="symbol", values="close")
    except (KeyError, ValueError) as exc:
        raise RealReportError("invalid_panel", f"cannot reshape panel: {exc}") from exc
    if prices.isna().any().any():
        raise RealReportError(
            "invalid_panel",
            "panel is missing a close for at least one (date, symbol)",
        )
    return _normalise_panel(prices)


def load_price_panel(path: str | Path) -> pd.DataFrame:
    """Load an operator ``date,symbol,close`` CSV into a canonical wide panel."""

    target = Path(path)
    try:
        frame = pd.read_csv(target)
    except (OSError, pd.errors.ParserError, pd.errors.EmptyDataError, ValueError) as exc:
        raise RealReportError("invalid_panel", f"cannot read panel: {exc}") from exc
    return panel_from_long_frame(frame)


def load_sectors(path: str | Path) -> dict[str, str]:
    """Load ``symbol,sector`` tags, refusing a malformed file by name."""

    target = Path(path)
    try:
        frame = pd.read_csv(target)
    except (OSError, pd.errors.ParserError, pd.errors.EmptyDataError, ValueError) as exc:
        raise RealReportError("invalid_sectors", f"cannot read sectors: {exc}") from exc
    if frame.empty:
        raise RealReportError("invalid_sectors", "sectors file has no rows")
    missing = [column for column in ("symbol", "sector") if column not in frame.columns]
    if missing:
        raise RealReportError(
            "invalid_sectors", "sectors needs symbol,sector columns; missing " + ", ".join(missing)
        )
    mapping: dict[str, str] = {}
    for index, row in frame.iterrows():
        symbol = str(row["symbol"]).strip() if not pd.isna(row["symbol"]) else ""
        sector = str(row["sector"]).strip() if not pd.isna(row["sector"]) else ""
        if not symbol or not sector:
            raise RealReportError(
                "invalid_sectors", f"sectors row {index} has an empty symbol or sector"
            )
        if symbol in mapping:
            raise RealReportError("invalid_sectors", f"sectors repeats symbol {symbol}")
        mapping[symbol] = sector
    return dict(sorted(mapping.items()))


def _load_json_object(path: str | Path, code: str = "invalid_pack") -> dict[str, Any]:
    target = Path(path)
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except OSError as exc:
        raise RealReportError(code, f"cannot read pack: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise RealReportError(code, f"pack is not valid JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise RealReportError(code, "pack must be a JSON object")
    return payload


def _check_pack_envelope(
    payload: Mapping[str, Any],
    *,
    allow_external: bool,
    allow_holdout: bool,
    pack_path: Optional[str | Path] = None,
) -> None:
    split = payload.get("split", "dev")
    if split not in ("dev", "holdout"):
        raise RealReportError("invalid_pack", f"pack split is {split!r}; choose dev or holdout")
    provenance = payload.get("provenance")
    if not isinstance(provenance, dict) or not provenance.get("authored"):
        raise RealReportError("invalid_pack", "pack has no provenance.authored field")
    authored = str(provenance["authored"])
    if split == "holdout":
        if not allow_holdout:
            raise RealReportError(
                "holdout_refused",
                "holdout pack requires --allow-holdout or the explicit --holdout-prices path",
            )
        if authored == "in-repo":
            if pack_path is None:
                raise RealReportError(
                    "holdout_refused",
                    "committed holdout pack needs a path beside HOLDOUT.sha256",
                )
            try:
                verify_holdout_digest(pack_path)
            except BeliefBenchPackError as exc:
                raise RealReportError("holdout_refused", str(exc)) from exc
    if authored != "in-repo" and not allow_external:
        raise RealReportError(
            "external_pack_refused",
            f"pack provenance is {authored!r}; pass allow_external / --allow-external",
        )


def _bench_from_payload(payload: Mapping[str, Any]) -> BeliefBench:
    pack_id = payload.get("pack_id")
    version = payload.get("version")
    if not isinstance(pack_id, str) or not pack_id:
        raise RealReportError("invalid_pack", "pack has no pack_id")
    if not isinstance(version, str) or not version.strip():
        raise RealReportError("invalid_pack", "pack has no version")
    scenarios = payload.get("scenarios")
    if not isinstance(scenarios, list) or not scenarios:
        raise RealReportError("invalid_pack", "pack has no scenarios")
    try:
        bench = BeliefBench(
            pack_id=pack_id,
            provenance=dict(payload.get("provenance", {})),
            version=version,
            split=str(payload.get("split", "dev")),
        )
        for item in scenarios:
            if not isinstance(item, dict):
                raise RealReportError("invalid_pack", "pack has a non-object scenario")
            if "regime" not in item:
                raise RealReportError(
                    "invalid_pack", f"scenario {item.get('id', '<no id>')!r} has no regime"
                )
            try:
                scenario = Scenario.from_dict(item)
            except (KeyError, ValueError, TypeError) as exc:
                raise RealReportError(
                    "invalid_pack",
                    f"scenario {item.get('id', '<no id>')!r}: {exc}",
                ) from exc
            try:
                bench.add(scenario)
            except ValueError as exc:
                raise RealReportError("invalid_pack", str(exc)) from exc
    except RealReportError:
        raise
    except (KeyError, ValueError, TypeError) as exc:
        raise RealReportError("invalid_pack", f"malformed pack: {exc}") from exc
    _validate_scenarios(bench)
    return bench


def _validate_scenarios(bench: BeliefBench) -> None:
    for scenario in bench.scenarios:
        outcome = scenario.resolution.get("outcome")
        if outcome not in (0, 1) or isinstance(outcome, bool):
            raise RealReportError(
                "invalid_pack",
                f"scenario {scenario.id} outcome must be 0 or 1",
            )
        if scenario.horizon not in HORIZONS:
            raise RealReportError(
                "unknown_horizon",
                f"scenario {scenario.id} has unknown horizon {scenario.horizon!r}",
            )


def load_report_pack(
    path: str | Path,
    *,
    allow_external: bool = False,
    allow_holdout: bool = False,
) -> dict[str, Any]:
    """Load and validate a pack JSON for the report harness.

    An operator-supplied pack needs ``allow_external``; a holdout pack needs
    both ``allow_holdout`` and (for an in-repo pack) a matching
    ``HOLDOUT.sha256`` beside it.
    """

    payload = _load_json_object(path)
    _check_pack_envelope(
        payload,
        allow_external=allow_external,
        allow_holdout=allow_holdout,
        pack_path=path,
    )
    _bench_from_payload(payload)
    return payload


def validate_config(
    *,
    horizons: Sequence[str],
    fold_every: int,
    costs_bps: float,
    bootstrap: int,
    min_train_rows: int,
) -> None:
    if not horizons:
        raise RealReportError("unknown_horizon", "at least one horizon is required")
    unknown = [name for name in horizons if name not in HORIZONS]
    if unknown:
        raise RealReportError(
            "unknown_horizon",
            "unknown horizon(s): " + ", ".join(unknown) + "; choose from " + ", ".join(HORIZONS),
        )
    if not 1 <= int(fold_every) <= 252:
        raise RealReportError("invalid_fold_every", "fold_every must be in [1, 252]")
    if not math.isfinite(float(costs_bps)) or float(costs_bps) < 0:
        raise RealReportError("invalid_costs_bps", "costs_bps must be finite and non-negative")
    if int(bootstrap) < 1:
        raise RealReportError("invalid_bootstrap", "bootstrap must be at least 1")
    if int(min_train_rows) < 1:
        raise RealReportError("invalid_min_train_rows", "min_train_rows must be at least 1")


# ---------------------------------------------------------------------------
# Point-in-time observations and features


def panel_temporal_rows(panel: pd.DataFrame) -> list[TemporalRow]:
    """The panel as versioned observation rows for the temporal-leak suite."""

    rows: list[TemporalRow] = []
    for stamp in panel.index:
        aware = stamp.to_pydatetime()
        if aware.tzinfo is None:
            aware = aware.replace(tzinfo=timezone.utc)
        aware = aware.astimezone(timezone.utc)
        for symbol in sorted(panel.columns):
            rows.append(
                TemporalRow(
                    row_id=f"{aware.date().isoformat()}:{symbol}",
                    key=f"{symbol}:close",
                    published_at=aware,
                    value=float(panel.at[stamp, symbol]),
                )
            )
    return rows


def temporal_observation_guard(
    rows: Sequence[TemporalRow], as_of: datetime
) -> tuple[TemporalRow, ...]:
    """Point-in-time guard used by this harness: rows visible at ``as_of``."""

    return published_guard(rows, as_of)


def leakage_fuzz_summary(panel: pd.DataFrame, *, seed: int = 0) -> dict[str, Any]:
    """Run ``fuzz_temporal_guard`` over the panel's observation rows."""

    rows = panel_temporal_rows(panel)
    if not rows:
        raise RealReportError("invalid_panel", "panel has no observation rows")
    last = max(row.published_at for row in rows)
    try:
        report = fuzz_temporal_guard(
            rows, as_of=last, guard=temporal_observation_guard, seed=seed
        )
    except LeakageError as exc:
        raise RealReportError("leakage", str(exc)) from exc
    if not report.ok:
        failed = ", ".join(attack.attack for attack in report.attacks if not attack.passed)
        raise RealReportError("leakage", f"temporal guard failed attacks: {failed}")
    return {
        "ok": True,
        "rows": report.rows,
        "digest": report.digest,
        "attacks": {attack.attack: attack.passed for attack in report.attacks},
    }


@dataclass
class _FeatureSource:
    """Trailing-close feature lookup for one panel, cached by (entity, as_of)."""

    frame: pd.DataFrame
    breadth: pd.Series
    _cache: dict[tuple[str, str], tuple[float, float, float]] = field(default_factory=dict)

    @classmethod
    def from_panel(cls, panel: pd.DataFrame) -> "_FeatureSource":
        frame = panel.copy()
        if frame.index.tz is not None:
            frame.index = frame.index.tz_convert("UTC").tz_localize(None)
        frame = frame.sort_index().astype(float)
        moving = frame.rolling(MIN_HISTORY, min_periods=MIN_HISTORY).mean()
        active = frame.notna().sum(axis=1).replace(0, np.nan)
        breadth = ((frame > moving).sum(axis=1) / active).fillna(0.5)
        return cls(frame=frame, breadth=breadth)

    def vector(self, entity: str, as_of: datetime) -> tuple[float, float, float]:
        key = (entity, as_of.isoformat())
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        if entity not in self.frame.columns:
            raise RealReportError(
                "invalid_pack",
                f"scenario entity {entity!r} is not a column in the panel",
            )
        stamp = pd.Timestamp(as_of)
        if stamp.tz is not None:
            stamp = stamp.tz_convert("UTC").tz_localize(None)
        closes = self.frame[entity].dropna()
        closes = closes.loc[closes.index <= stamp]
        if closes.empty:
            raise RealReportError(
                "short_history",
                f"no prices at or before {as_of.isoformat()} for {entity}",
            )
        prices = pd.DataFrame({"close": closes})
        features = compute_features(prices, breadth=self.breadth, as_of=stamp)
        values = (
            float(features["rsi_14"]),
            float(features["return_21d"]),
            float(features["breadth"]),
        )
        if not all(math.isfinite(value) for value in values):
            raise RealReportError(
                "invalid_panel",
                f"non-finite feature vector at {as_of.isoformat()} for {entity}",
            )
        self._cache[key] = values
        return values


class _GBDTDirectionModel:
    """A deterministic directional probability from the repo's GBDT model.

    The repo's quantile GBDT is fitted to the binary outcome at five quantiles;
    the mean of the five quantile estimates is a continuous probability in
    ``[0, 1]``. Only trailing features are passed in, so it never sees a future
    row.
    """

    features = FEATURE_NAMES

    def __init__(self, *, seed: int = 0) -> None:
        self.seed = seed
        self.model = GradientBoostedQuantileModel(
            quantiles=(0.1, 0.25, 0.5, 0.75, 0.9),
            n_estimators=10,
            learning_rate=0.1,
            max_depth=2,
            min_samples_leaf=GBDT_MIN_SAMPLES_LEAF,
            n_bins=8,
            seed=seed,
            feature_names=FEATURE_NAMES,
        )

    def fit(
        self,
        features: Sequence[Sequence[float]],
        outcomes: Sequence[float],
    ) -> None:
        self.model.fit(features, outcomes)

    def predict_proba(self, features: Sequence[Sequence[float]]) -> np.ndarray:
        forecasts = self.model.predict(features)
        probabilities = []
        for forecast in forecasts:
            values = [float(value) for value in forecast.quantiles.values()]
            mean = sum(values) / len(values)
            clipped = min(max(mean, PROBABILITY_EPSILON), 1.0 - PROBABILITY_EPSILON)
            probabilities.append(clipped)
        return np.asarray(probabilities, dtype=float)


# ---------------------------------------------------------------------------
# Metrics and walk-forward evaluation


def _outcome(scenario: Scenario) -> float:
    return float(int(scenario.resolution["outcome"]))


def _realized_return(scenario: Scenario) -> float:
    resolution = scenario.resolution
    threshold = resolution.get("threshold")
    resolved_close = resolution.get("resolved_close")
    if threshold is None or resolved_close is None:
        return 1.0 if _outcome(scenario) == 1.0 else -1.0
    try:
        base = float(threshold)
        close = float(resolved_close)
    except (TypeError, ValueError):
        base, close = 0.0, 0.0
    if math.isfinite(base) and math.isfinite(close) and base != 0.0:
        return close / base - 1.0
    return 1.0 if _outcome(scenario) == 1.0 else -1.0


def _citation_covered(scenario: Scenario) -> bool:
    if not scenario.evidence:
        return False
    for entry in scenario.evidence:
        if entry.observed_at is None:
            return False
        if entry.observed_at > scenario.as_of:
            return False
    return True


def _directional_accuracy(probabilities: Sequence[float], outcomes: Sequence[float]) -> float:
    if not probabilities:
        return 0.0
    hits = sum(
        1
        for probability, outcome in zip(probabilities, outcomes)
        if (probability >= 0.5) == bool(outcome)
    )
    return hits / len(probabilities)


def _core_metrics(
    probabilities: Sequence[float],
    outcomes: Sequence[float],
    coverage: Sequence[bool],
) -> dict[str, float]:
    return {
        "brier": float(brier_score(probabilities, outcomes)),
        "log_loss": float(log_loss(probabilities, outcomes)),
        "ece": float(expected_calibration_error(probabilities, outcomes)),
        "directional_accuracy": float(_directional_accuracy(probabilities, outcomes)),
        "citation_coverage": float(np.mean(coverage)) if coverage else 0.0,
    }


def _percentile(sorted_values: Sequence[float], quantile: float) -> float:
    if not sorted_values:
        return 0.0
    position = (len(sorted_values) - 1) * quantile
    lower = int(math.floor(position))
    upper = int(math.ceil(position))
    if lower == upper:
        return float(sorted_values[lower])
    fraction = position - lower
    return float(
        sorted_values[lower]
        + (sorted_values[upper] - sorted_values[lower]) * fraction
    )


def _bootstrap_cis(
    probabilities: Sequence[float],
    outcomes: Sequence[float],
    coverage: Sequence[bool],
    *,
    bootstrap: int,
    seed: int,
) -> dict[str, list[float]]:
    """Seeded 95% percentile bootstrap CIs for every metric."""

    n = len(probabilities)
    if n == 0:
        empty = [0.0, 0.0]
        return {
            "brier_ci": empty,
            "log_loss_ci": empty,
            "ece_ci": empty,
            "directional_accuracy_ci": empty,
            "citation_coverage_ci": empty,
        }
    rng = random.Random(seed)  # noqa: S311  # seeded PRNG: bootstrap must reproduce exactly per seed
    samples: dict[str, list[float]] = {
        "brier": [],
        "log_loss": [],
        "ece": [],
        "directional_accuracy": [],
        "citation_coverage": [],
    }
    for _ in range(bootstrap):
        indices = [rng.randrange(n) for _ in range(n)]
        p = [probabilities[index] for index in indices]
        y = [outcomes[index] for index in indices]
        c = [bool(coverage[index]) for index in indices]
        metric_values = _core_metrics(p, y, c)
        for name in samples:
            samples[name].append(metric_values[name])
    result: dict[str, list[float]] = {}
    for name, boot_values in samples.items():
        ordered = sorted(boot_values)
        result[f"{name}_ci"] = [
            _percentile(ordered, 0.025),
            _percentile(ordered, 1.0 - 0.025),
        ]
    return result


def _fold_costs(
    probabilities: Sequence[float],
    realized: Sequence[float],
    *,
    costs_bps: float,
) -> dict[str, float]:
    if not probabilities:
        return {"turnover": 0.0, "gross_return": 0.0, "net_return": 0.0}
    positions = [1.0 if probability >= 0.5 else -1.0 for probability in probabilities]
    gross = float(
        np.mean(
            np.asarray(positions, dtype=float) * np.asarray(realized, dtype=float)
        )
    )
    changes = np.abs(np.diff(np.concatenate([[0.0], np.asarray(positions, dtype=float)])))
    turnover = float(np.mean(changes))
    net = gross - turnover * float(costs_bps) / 10000.0
    return {"turnover": turnover, "gross_return": gross, "net_return": net}


def _mean(values: Sequence[float]) -> float:
    return float(np.mean(values)) if values else 0.0


def _pack_provenance_detail(
    payload: Mapping[str, Any],
    panel: pd.DataFrame,
    *,
    provenance: str,
) -> dict[str, Any]:
    provenance_payload = payload.get("provenance", {})
    pack_bytes = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")
    if provenance == "synthetic-fixture":
        label = "Synthetic fixture panel; NOT market data and not a real-market result."
        authored = "synthetic-fixture"
    else:
        label = (
            "Operator-supplied panel; neither the panel nor the pack is "
            "redistributed by this repository."
        )
        authored = str(provenance_payload.get("authored") or "operator-supplied")
    return {
        "authored": authored,
        "label": label,
        "not_market_data": provenance == "synthetic-fixture",
        "pack_id": payload.get("pack_id"),
        "pack_version": payload.get("version"),
        "pack_sha256": hashlib.sha256(pack_bytes).hexdigest(),
        "panel_sha256": provenance_payload.get("panel_sha256") or panel_sha256(panel),
        "split": payload.get("split", "dev"),
    }


def _sample_limits(
    panel: pd.DataFrame,
    payload: Mapping[str, Any],
    skipped_folds: Sequence[Mapping[str, Any]],
    *,
    costs_bps: float,
    bootstrap: int,
    seed: int,
    min_train_rows: int,
    fuzz: Mapping[str, Any],
    contamination: Sequence[Mapping[str, str]] = (),
    training_rows_source: Optional[str] = None,
) -> dict[str, Any]:
    scenarios = list(payload.get("scenarios", []))
    horizons: dict[str, int] = {}
    regimes: dict[str, int] = {}
    tags: dict[str, int] = {}
    for row in scenarios:
        horizon = str(row.get("horizon", "unknown"))
        horizons[horizon] = horizons.get(horizon, 0) + 1
        regime = str(row.get("regime", "unknown"))
        regimes[regime] = regimes.get(regime, 0) + 1
        for tag in row.get("tags", ()):
            tags[str(tag)] = tags.get(str(tag), 0) + 1
    index = panel.index
    start = _aware_stamp(index.min())
    end = _aware_stamp(index.max())
    limits: dict[str, Any] = {
        "pack_id": payload.get("pack_id"),
        "pack_version": payload.get("version"),
        "panel_sha256": payload.get("provenance", {}).get("panel_sha256")
        or panel_sha256(panel),
        "symbols": sorted(str(column) for column in panel.columns),
        "n_symbols": len(panel.columns),
        "sessions": int(len(panel)),
        "date_min": start.isoformat(),
        "date_max": end.isoformat(),
        "scenarios": len(scenarios),
        "horizons": dict(sorted(horizons.items())),
        "regimes": dict(sorted(regimes.items())),
        "tags": dict(sorted(tags.items())),
        "skipped_folds": list(skipped_folds),
        "min_train_rows": int(min_train_rows),
        "bootstrap": int(bootstrap),
        "seed": int(seed),
        "ci_method": "seeded percentile bootstrap, 95% confidence interval",
        "costs_bps": float(costs_bps),
        "leakage_fuzz": dict(fuzz),
        "contamination_hits": [dict(hit) for hit in contamination],
    }
    if training_rows_source is not None:
        limits["training_rows_source"] = training_rows_source
    return limits


def _aware_stamp(stamp: Any) -> datetime:
    value = pd.Timestamp(stamp).to_pydatetime()
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _evaluate_section(
    payload: Mapping[str, Any],
    panel: pd.DataFrame,
    bench: BeliefBench,
    *,
    costs_bps: float,
    bootstrap: int,
    seed: int,
    min_train_rows: int,
    provenance: str,
    training_scenarios: Sequence[Scenario],
    training_source: _FeatureSource,
    test_source: _FeatureSource,
    training_rows_source: Optional[str],
    contamination_hits: Sequence[Mapping[str, str]],
    fuzz_seed: int,
) -> dict[str, Any]:
    scenarios = sorted(bench.scenarios, key=lambda scenario: scenario.id)
    training_sorted = sorted(training_scenarios, key=lambda scenario: scenario.id)
    fold_times = sorted({scenario.as_of for scenario in scenarios})
    if not fold_times:
        raise RealReportError("invalid_pack", "pack has no scenarios")

    folds: list[dict[str, Any]] = []
    skipped_folds: list[dict[str, Any]] = []
    arm_history: dict[str, dict[str, list[Any]]] = {
        arm: {
            "p": [],
            "y": [],
            "c": [],
            "turnovers": [],
            "gross": [],
            "net": [],
        }
        for arm in ARMS
    }
    evaluated_folds = 0

    for fold_index, fold_as_of in enumerate(fold_times):
        test_rows = [scenario for scenario in scenarios if scenario.as_of == fold_as_of]
        train_rows = [
            scenario
            for scenario in training_sorted
            if scenario.resolved_at < fold_as_of
        ]
        test_ids = [scenario.id for scenario in test_rows]
        required_train_rows = max(int(min_train_rows), MIN_MODEL_TRAIN_ROWS)
        if len(train_rows) < required_train_rows:
            entry = {
                "as_of": fold_as_of.isoformat(),
                "fold_index": fold_index,
                "skipped": True,
                "reason": "insufficient_training_rows",
                "min_train_rows": int(min_train_rows),
                "required_train_rows": required_train_rows,
                "train_rows": len(train_rows),
                "test_rows": len(test_rows),
                "scenario_ids": test_ids,
                "forecasts": {},
                "arms": {},
            }
            folds.append(entry)
            skipped_folds.append(
                {
                    "as_of": fold_as_of.isoformat(),
                    "reason": "insufficient_training_rows",
                    "train_rows": len(train_rows),
                    "min_train_rows": int(min_train_rows),
                    "required_train_rows": required_train_rows,
                }
            )
            continue

        train_vectors = [
            training_source.vector(scenario.entity_id, scenario.as_of)
            for scenario in train_rows
        ]
        train_outcomes = [_outcome(scenario) for scenario in train_rows]
        test_vectors = [
            test_source.vector(scenario.entity_id, scenario.as_of)
            for scenario in test_rows
        ]
        outcomes = [_outcome(scenario) for scenario in test_rows]
        coverage = [_citation_covered(scenario) for scenario in test_rows]
        realized = [_realized_return(scenario) for scenario in test_rows]

        probabilities_by_arm: dict[str, list[float]] = {
            "always_up": [1.0 for _ in test_rows],
            "always_down": [0.0 for _ in test_rows],
        }
        random_arm = random.Random(f"{seed}:{fold_as_of.isoformat()}")  # noqa: S311  # seeded PRNG for the deterministic random arm
        probabilities_by_arm["random"] = [random_arm.random() for _ in test_rows]
        logistic = LogisticDirectionModel()
        try:
            logistic.fit(train_vectors, train_outcomes)
            probabilities_by_arm["logistic"] = [
                float(value) for value in logistic.predict_proba(test_vectors)
            ]
            gbdt = _GBDTDirectionModel(seed=seed)
            gbdt.fit(train_vectors, train_outcomes)
            probabilities_by_arm["gbdt"] = [
                float(value) for value in gbdt.predict_proba(test_vectors)
            ]
        except ValueError as exc:
            raise RealReportError(
                "invalid_pack",
                f"learned arm failed at fold {fold_as_of.isoformat()}: {exc}",
            ) from exc

        fold_arms: dict[str, dict[str, Any]] = {}
        forecasts: dict[str, list[float]] = {}
        for arm in ARMS:
            probabilities = probabilities_by_arm[arm]
            forecasts[arm] = probabilities
            metrics = _core_metrics(probabilities, outcomes, coverage)
            costs = _fold_costs(probabilities, realized, costs_bps=costs_bps)
            fold_arms[arm] = {
                **metrics,
                **costs,
                "n": len(test_rows),
                "costs_bps": float(costs_bps),
            }
            arm_history[arm]["p"].extend(probabilities)
            arm_history[arm]["y"].extend(outcomes)
            arm_history[arm]["c"].extend(coverage)
            arm_history[arm]["turnovers"].append(costs["turnover"])
            arm_history[arm]["gross"].append(costs["gross_return"])
            arm_history[arm]["net"].append(costs["net_return"])
        folds.append(
            {
                "as_of": fold_as_of.isoformat(),
                "fold_index": fold_index,
                "skipped": False,
                "reason": None,
                "train_rows": len(train_rows),
                "test_rows": len(test_rows),
                "scenario_ids": test_ids,
                "forecasts": forecasts,
                "arms": fold_arms,
            }
        )
        evaluated_folds += 1

    if evaluated_folds == 0:
        raise RealReportError(
            "no_evaluable_folds",
            f"every fold lacked enough training rows (need {min_train_rows})",
        )

    arms: dict[str, dict[str, Any]] = {}
    for arm in ARMS:
        history = arm_history[arm]
        probabilities = history["p"]
        outcomes = history["y"]
        coverage = history["c"]
        metrics = _core_metrics(probabilities, outcomes, coverage)
        cis = _bootstrap_cis(
            probabilities,
            outcomes,
            coverage,
            bootstrap=int(bootstrap),
            seed=int(seed),
        )
        arms[arm] = {
            **metrics,
            **cis,
            "n": len(probabilities),
            "fold_count": evaluated_folds,
            "turnover": _mean(history["turnovers"]),
            "gross_return": _mean(history["gross"]),
            "net_return": _mean(history["net"]),
            "costs_bps": float(costs_bps),
        }

    fuzz = leakage_fuzz_summary(panel, seed=fuzz_seed)
    section = {
        "provenance": provenance,
        "provenance_detail": _pack_provenance_detail(payload, panel, provenance=provenance),
        "sample_limits": _sample_limits(
            panel,
            payload,
            skipped_folds,
            costs_bps=costs_bps,
            bootstrap=bootstrap,
            seed=seed,
            min_train_rows=min_train_rows,
            fuzz=fuzz,
            contamination=contamination_hits,
            training_rows_source=training_rows_source,
        ),
        "folds": folds,
        "arms": arms,
    }
    return section


def _build_pack_for_panel(
    panel: pd.DataFrame,
    *,
    pack_id: str,
    version: str,
    horizons: Sequence[str],
    fold_every: int,
    sectors: Optional[Mapping[str, str]],
    split: str = "dev",
) -> dict[str, Any]:
    try:
        built = build_walk_forward_pack(
            panel,
            pack_id=pack_id,
            version=version,
            horizons=horizons,
            fold_every=fold_every,
            sectors=sectors,
            split=split,
        )
    except PackBuildError as exc:
        message = str(exc)
        code = "short_history" if "needs more than" in message else "invalid_panel"
        raise RealReportError(code, message) from exc
    payload = built.to_dict()
    return payload


def _verify_panel_hash(payload: Mapping[str, Any], panel: pd.DataFrame) -> None:
    provenance = payload.get("provenance")
    expected = provenance.get("panel_sha256") if isinstance(provenance, dict) else None
    if not isinstance(expected, str) or not expected:
        raise RealReportError("invalid_pack", "pack has no provenance.panel_sha256")
    actual = panel_sha256(panel)
    if actual == expected:
        return
    # A pack built from a tz-naive frame hashes naive ISO dates; accept the
    # same panel when only the timezone representation differs.
    naive = panel.copy()
    naive.index = naive.index.tz_localize(None)
    if panel_sha256(naive) == expected:
        return
    raise RealReportError(
        "panel_sha256_mismatch",
        f"pack provenance.panel_sha256 {expected[:12]}... does not match "
        f"the panel {actual[:12]}...",
    )


def _contamination_list(
    bench: BeliefBench,
    *,
    holdout: Optional[BeliefBench] = None,
) -> list[dict[str, str]]:
    hits = contamination_report(bench, holdout=holdout)
    return [hit.to_dict() for hit in hits]


def evaluate_pack(
    payload: Mapping[str, Any],
    panel: pd.DataFrame,
    *,
    costs_bps: float = DEFAULT_COSTS_BPS,
    bootstrap: int = DEFAULT_BOOTSTRAP,
    seed: int = DEFAULT_SEED,
    min_train_rows: int = DEFAULT_MIN_TRAIN_ROWS,
    require_clean: bool = False,
    provenance: str = "operator-panel",
    allow_external: bool = True,
    allow_holdout: bool = False,
    pack_path: Optional[str | Path] = None,
) -> dict[str, Any]:
    """Validate and evaluate one pack, returning its report section.

    ``allow_external`` defaults true here because the caller has already built
    or loaded the pack; use :func:`load_report_pack` for the operator file path
    with refusal-by-default semantics.
    """

    validate_config(
        horizons=tuple(HORIZONS),
        fold_every=DEFAULT_FOLD_EVERY,
        costs_bps=costs_bps,
        bootstrap=bootstrap,
        min_train_rows=min_train_rows,
    )
    _check_pack_envelope(
        payload,
        allow_external=allow_external,
        allow_holdout=allow_holdout,
        pack_path=pack_path,
    )
    bench = _bench_from_payload(payload)
    normalised = _normalise_panel(panel)
    _verify_panel_hash(payload, normalised)
    hits = _contamination_list(bench)
    if require_clean and hits:
        first = hits[0]
        raise RealReportError(
            "contamination",
            f"scenario {first['scenario_id']} condition {first['condition']} field {first['field']}",
        )
    return _evaluate_section(
        payload,
        normalised,
        bench,
        costs_bps=float(costs_bps),
        bootstrap=int(bootstrap),
        seed=int(seed),
        min_train_rows=int(min_train_rows),
        provenance=provenance,
        training_scenarios=bench.scenarios,
        training_source=_FeatureSource.from_panel(normalised),
        test_source=_FeatureSource.from_panel(normalised),
        training_rows_source=None,
        contamination_hits=hits,
        fuzz_seed=int(seed),
    )


def build_report(
    panel: pd.DataFrame,
    *,
    pack_id: str,
    horizons: Sequence[str] = tuple(HORIZONS),
    version: str = "1.0.0",
    fold_every: int = DEFAULT_FOLD_EVERY,
    sectors: Optional[Mapping[str, str]] = None,
    costs_bps: float = DEFAULT_COSTS_BPS,
    bootstrap: int = DEFAULT_BOOTSTRAP,
    seed: int = DEFAULT_SEED,
    min_train_rows: int = DEFAULT_MIN_TRAIN_ROWS,
    require_clean: bool = False,
    provenance: str = "operator-panel",
    holdout_panel: Optional[pd.DataFrame] = None,
    pack_payload: Optional[Mapping[str, Any]] = None,
    holdout_pack_payload: Optional[Mapping[str, Any]] = None,
    allow_external: bool = True,
    allow_holdout: bool = False,
    pack_path: Optional[str | Path] = None,
) -> dict[str, Any]:
    """Build (or take) the dev pack and optional holdout, then run the harness."""

    validate_config(
        horizons=horizons,
        fold_every=fold_every,
        costs_bps=costs_bps,
        bootstrap=bootstrap,
        min_train_rows=min_train_rows,
    )
    if not isinstance(pack_id, str) or not pack_id.strip():
        raise RealReportError("invalid_pack", "pack_id must be non-empty")
    normalised = _normalise_panel(panel)
    if pack_payload is not None:
        payload = dict(pack_payload)
        _check_pack_envelope(
            payload,
            allow_external=allow_external,
            allow_holdout=allow_holdout,
            pack_path=pack_path,
        )
        bench = _bench_from_payload(payload)
        _verify_panel_hash(payload, normalised)
    else:
        payload = _build_pack_for_panel(
            normalised,
            pack_id=pack_id.strip(),
            version=version,
            horizons=horizons,
            fold_every=fold_every,
            sectors=sectors,
            split="dev",
        )
        bench = _bench_from_payload(payload)
        _verify_panel_hash(payload, normalised)

    holdout_bench: Optional[BeliefBench] = None
    holdout_payload: Optional[dict[str, Any]] = None
    holdout_normalised: Optional[pd.DataFrame] = None
    if holdout_panel is not None:
        holdout_normalised = _normalise_panel(holdout_panel)
        holdout_payload = _build_pack_for_panel(
            holdout_normalised,
            pack_id=f"{pack_id.strip()}-holdout",
            version=version,
            horizons=horizons,
            fold_every=fold_every,
            sectors=sectors,
            split="holdout",
        )
        holdout_bench = _bench_from_payload(holdout_payload)
        _verify_panel_hash(holdout_payload, holdout_normalised)
    elif holdout_pack_payload is not None:
        holdout_payload = dict(holdout_pack_payload)
        allow_h = bool(allow_holdout)
        _check_pack_envelope(
            holdout_payload,
            allow_external=allow_external,
            allow_holdout=allow_h,
            pack_path=pack_path,
        )
        holdout_bench = _bench_from_payload(holdout_payload)
        if holdout_payload.get("split", "dev") != "holdout":
            raise RealReportError("holdout_refused", "holdout pack must carry split 'holdout'")

    dev_hits = _contamination_list(bench, holdout=holdout_bench)
    holdout_hits = _contamination_list(holdout_bench) if holdout_bench is not None else []
    if require_clean:
        for hit in dev_hits + holdout_hits:
            raise RealReportError(
                "contamination",
                f"scenario {hit['scenario_id']} condition {hit['condition']} field {hit['field']}",
            )

    dev_source = _FeatureSource.from_panel(normalised)
    dev_section = _evaluate_section(
        payload,
        normalised,
        bench,
        costs_bps=float(costs_bps),
        bootstrap=int(bootstrap),
        seed=int(seed),
        min_train_rows=int(min_train_rows),
        provenance=provenance,
        training_scenarios=bench.scenarios,
        training_source=dev_source,
        test_source=dev_source,
        training_rows_source=None,
        contamination_hits=dev_hits,
        fuzz_seed=int(seed),
    )
    holdout_section: Optional[dict[str, Any]] = None
    if holdout_bench is not None and holdout_payload is not None and holdout_normalised is not None:
        holdout_source = _FeatureSource.from_panel(holdout_normalised)
        holdout_section = _evaluate_section(
            holdout_payload,
            holdout_normalised,
            holdout_bench,
            costs_bps=float(costs_bps),
            bootstrap=int(bootstrap),
            seed=int(seed),
            min_train_rows=int(min_train_rows),
            provenance=provenance,
            training_scenarios=bench.scenarios,
            training_source=dev_source,
            test_source=holdout_source,
            training_rows_source="dev-pack",
            contamination_hits=holdout_hits,
            fuzz_seed=int(seed),
        )

    report = {
        "provenance": provenance,
        "provenance_detail": dev_section["provenance_detail"],
        "config": {
            "arms": list(ARMS),
            "bootstrap": int(bootstrap),
            "costs_bps": float(costs_bps),
            "fold_every": int(fold_every),
            "horizons": list(horizons),
            "min_train_rows": int(min_train_rows),
            "seed": int(seed),
        },
        "sample_limits": dev_section["sample_limits"],
        "folds": dev_section["folds"],
        "arms": dev_section["arms"],
        "holdout": holdout_section,
    }
    return _round_json(report)


# ---------------------------------------------------------------------------
# Rendering


def render_json(payload: Mapping[str, Any]) -> str:
    """Canonical JSON: sorted keys, six-decimal floats already rounded, newline."""

    return json.dumps(payload, indent=2, sort_keys=True, allow_nan=False) + "\n"


def _fmt(value: Any) -> str:
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, (int, float)):
        return f"{float(value):.6f}" if isinstance(value, float) else str(value)
    if value is None:
        return "n/a"
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_fmt(item) for item in value) + "]"
    return str(value)


def _section_markdown(section: Mapping[str, Any], title: str) -> list[str]:
    limits = section["sample_limits"]
    detail = section["provenance_detail"]
    lines = [f"## {title}", ""]
    lines.append(f"- provenance: `{section['provenance']}` — {detail['label']}")
    lines.append(f"- pack: `{limits['pack_id']}` version `{limits['pack_version']}`")
    lines.append(f"- panel SHA-256: `{limits['panel_sha256']}`")
    lines.append(f"- symbols ({limits['n_symbols']}): " + ", ".join(f"`{name}`" for name in limits["symbols"]))
    lines.append(f"- date range: `{limits['date_min']}` .. `{limits['date_max']}` ({limits['sessions']} sessions, {limits['scenarios']} scenarios)")
    lines.append(
        "- per-horizon counts: "
        + ", ".join(f"{name}={count}" for name, count in limits["horizons"].items())
    )
    lines.append(
        "- per-regime counts: "
        + ", ".join(f"{name}={count}" for name, count in limits["regimes"].items())
    )
    lines.append(f"- skipped folds: {len(limits['skipped_folds'])}")
    for skipped in limits["skipped_folds"]:
        lines.append(
            f"  - `{skipped['as_of']}` skipped ({skipped['reason']}; "
            f"{skipped['train_rows']} training rows < {skipped['min_train_rows']})"
        )
    lines.append(
        f"- CI method: {limits['ci_method']} (bootstrap={limits['bootstrap']}, seed={limits['seed']})"
    )
    lines.append(f"- costs: {_fmt(limits['costs_bps'])} bps applied to turnover")
    lines.append(
        "- leakage fuzz: "
        + ("green" if limits["leakage_fuzz"].get("ok") else "FAILED")
        + " ("
        + ", ".join(
            f"{name}={'pass' if passed else 'fail'}"
            for name, passed in limits["leakage_fuzz"].get("attacks", {}).items()
        )
        + ")"
    )
    lines.append(f"- contamination hits: {len(limits.get('contamination_hits', []))}")
    if limits.get("training_rows_source"):
        lines.append(f"- training rows source: `{limits['training_rows_source']}` (holdout rows are never used for training or selection)")
    lines.append("")
    lines.append("### Arms")
    lines.append("")
    lines.append(
        "| arm | n | brier | brier 95% CI | log loss | log loss 95% CI | ECE | ECE 95% CI | directional | directional 95% CI | citation | citation 95% CI | turnover | gross | net |"
    )
    lines.append("| --- | ---: | ---: | --- | ---: | --- | ---: | --- | ---: | --- | ---: | --- | ---: | ---: | ---: |")
    for arm in sorted(section["arms"]):
        entry = section["arms"][arm]
        lines.append(
            "| "
            + " | ".join(
                [
                    f"`{arm}`",
                    str(entry["n"]),
                    _fmt(entry["brier"]),
                    _fmt(entry["brier_ci"]),
                    _fmt(entry["log_loss"]),
                    _fmt(entry["log_loss_ci"]),
                    _fmt(entry["ece"]),
                    _fmt(entry["ece_ci"]),
                    _fmt(entry["directional_accuracy"]),
                    _fmt(entry["directional_accuracy_ci"]),
                    _fmt(entry["citation_coverage"]),
                    _fmt(entry["citation_coverage_ci"]),
                    _fmt(entry["turnover"]),
                    _fmt(entry["gross_return"]),
                    _fmt(entry["net_return"]),
                ]
            )
            + " |"
        )
    lines.append("")
    lines.append("### Folds")
    lines.append("")
    lines.append("| fold | as_of | train rows | test rows | status |")
    lines.append("| ---: | --- | ---: | ---: | --- |")
    for fold in section["folds"]:
        status = "evaluated" if not fold["skipped"] else f"skipped: {fold['reason']}"
        lines.append(
            f"| {fold['fold_index']} | `{fold['as_of']}` | {fold['train_rows']} | {fold['test_rows']} | {status} |"
        )
    lines.append("")
    return lines


def render_markdown(report: Mapping[str, Any]) -> str:
    """Deterministic markdown report (no wall clock, paths or environment)."""

    lines = [
        "# Real-data walk-forward BeliefBench report",
        "",
        "> " + DISCLAIMER,
        "",
        "Generated by `scripts/real_report.py`; every number comes from the "
        "stated panel and pack and is reproducible with the same inputs.",
        "",
    ]
    limits = report["sample_limits"]
    lines.append(f"Provenance: `{report['provenance']}` — {report['provenance_detail']['label']}")
    lines.append("")
    lines.extend(_section_markdown(report, "Dev"))
    holdout = report.get("holdout")
    if holdout is not None:
        lines.append("## Holdout (evaluated separately)")
        lines.append("")
        lines.extend(_section_markdown(holdout, "Holdout split"))
    lines.extend(
        [
            "## Notes",
            "",
            "- " + DISCLAIMER,
            f"- Costs are `costs_bps={_fmt(limits['costs_bps'])}` applied to turnover: `net = gross - turnover * costs_bps / 10000`.",
            "- Sample limits above bound every number; skipped folds are excluded from aggregates and listed with their reason.",
            "- This report is generated from a panel supplied by the operator or from the committed synthetic fixture; no market data is fetched and no orders are executed.",
            "",
        ]
    )
    return "\n".join(lines)
