"""Out-of-sample comparison of regime labels for calibration (#737).

The HMM in :mod:`janus.analysis.regime_model` is research context until it
earns a place. This module is the honest way to ask whether it does:

* both label sets are computed from rows at or before each prediction's
  ``as_of`` — the HMM by a walk-forward refit, the baseline by the rule-based
  ``classify_regime``;
* the score is *temporal*: for each forecast, the per-label base rate is
  estimated only from outcomes realized at or before that forecast's ``as_of``,
  then scored against the forecast's actual outcome. A label that groups
  forecasts into more homogeneous cohorts earns a lower Brier score;
* the comparison is paired and bootstrapped over predictions, so the result is
  a difference with an interval rather than a single number;
* nothing is promoted. A negative or inconclusive result is a valid result and
  the command exits zero unless the caller explicitly asks for a gate.

The protocol is deliberately narrow. It measures the value of a regime *label*
as a slicing variable; it is not a forecast model, and it does not claim that a
better slice makes the HMM's own posterior calibrated.
"""

from __future__ import annotations

import hashlib
import json
import math
import random
from bisect import bisect_right
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping, Optional, Sequence

import pandas as pd

from .regime import regime_features
from .regime_model import (
    DEFAULT_MAX_ITER,
    DEFAULT_MIN_OBSERVATIONS,
    DEFAULT_SEED,
    DEFAULT_STATES,
    DEFAULT_TOLERANCE,
    DEFAULT_WINDOW,
    MODEL_FAMILY,
    MODEL_VERSION,
    InsufficientRegimeHistory,
    fit_regime_probabilities,
    model_card,
    walk_forward_regime_probabilities,
)

EVALUATION_VERSION = "janus-regime-eval/1"
DEFAULT_BOOTSTRAP = 1000
DEFAULT_MIN_BIN = 5
DEFAULT_MAX_FOLDS = 120
CONFIDENCE = 0.95


class RegimeEvaluationError(ValueError):
    """Input that cannot be evaluated without guessing."""


@dataclass(frozen=True)
class ForecastSample:
    """One settled binary forecast, as the evaluator needs it."""

    prediction_id: str
    as_of: datetime
    probability: float
    outcome: int
    realized_at: datetime
    horizon: str = ""

    def __post_init__(self) -> None:
        for name in ("as_of", "realized_at"):
            value = getattr(self, name)
            if value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
                raise RegimeEvaluationError(f"{name} must be timezone-aware")
        if not self.prediction_id.strip():
            raise RegimeEvaluationError("prediction_id must be non-empty")
        if not math.isfinite(self.probability) or not 0.0 <= self.probability <= 1.0:
            raise RegimeEvaluationError("probability must be finite and in [0, 1]")
        if self.outcome not in (0, 1):
            raise RegimeEvaluationError("outcome must be 0 or 1")
        if self.realized_at <= self.as_of:
            raise RegimeEvaluationError("realized_at must be after as_of")

    def to_dict(self) -> dict[str, Any]:
        return {
            "prediction_id": self.prediction_id,
            "as_of": self.as_of.astimezone(timezone.utc).isoformat(),
            "probability": self.probability,
            "outcome": self.outcome,
            "realized_at": self.realized_at.astimezone(timezone.utc).isoformat(),
            "horizon": self.horizon,
        }


@dataclass(frozen=True)
class RegimeLabel:
    """The two label sets for one instant."""

    as_of: datetime
    hmm: str
    hmm_probabilities: dict[str, float]
    rule: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "as_of": self.as_of.astimezone(timezone.utc).isoformat(),
            "hmm": self.hmm,
            "hmm_probabilities": dict(self.hmm_probabilities),
            "rule": self.rule,
        }


@dataclass(frozen=True)
class RegimeLabelSet:
    """Labels for every requested instant, plus the walk-forward depth.

    ``folds_fitted`` is the number of HMM refits behind the labels that were
    actually returned. It is not the number of labelled instants: when
    ``--max-folds`` is smaller than the number of distinct ``as_of`` values,
    several instants share one fold, and early folds dropped for insufficient
    history are not refits of the returned walk.
    """

    labels: list[RegimeLabel]
    folds_fitted: int

    def __iter__(self) -> Iterator[RegimeLabel]:
        return iter(self.labels)

    def __len__(self) -> int:
        return len(self.labels)

    def __getitem__(self, index: int) -> RegimeLabel:
        return self.labels[index]


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
        raise RegimeEvaluationError("timestamp must be timezone-aware")
    return value.astimezone(timezone.utc)


def _naive_utc(value: datetime) -> pd.Timestamp:
    return pd.Timestamp(_utc(value)).tz_localize(None)


def read_price_csv(path: str | Path) -> pd.DataFrame:
    """Read ``date,close[,breadth]`` and return a sorted, tz-naive UTC frame.

    Duplicate dates are refused: two closes for one day make the point-in-time
    row ambiguous, and silently keeping either one would make the evaluation
    irreproducible.
    """

    try:
        frame = pd.read_csv(path)
    except (OSError, pd.errors.ParserError, pd.errors.EmptyDataError) as exc:
        raise RegimeEvaluationError(f"cannot read prices {path}: {exc}") from exc
    if "date" not in frame.columns or "close" not in frame.columns:
        raise RegimeEvaluationError("prices need 'date' and 'close' columns")
    try:
        stamps = pd.to_datetime(frame["date"], utc=True, errors="raise")
    except (ValueError, TypeError) as exc:
        raise RegimeEvaluationError(f"prices date column is not ISO-8601: {exc}") from exc
    index = pd.DatetimeIndex(stamps).tz_localize(None)
    if index.has_duplicates:
        duplicates = sorted({stamp.isoformat() for stamp in index[index.duplicated()]})
        raise RegimeEvaluationError(f"duplicate price date(s): {', '.join(duplicates)}")
    close = pd.to_numeric(frame["close"], errors="coerce")
    if close.isna().any() or not close.map(math.isfinite).all():
        raise RegimeEvaluationError("prices close column must be finite numbers")
    if (close <= 0).any():
        raise RegimeEvaluationError("prices close column must be positive")
    data: dict[str, Any] = {"close": close.to_numpy(dtype=float)}
    if "breadth" in frame.columns:
        breadth = pd.to_numeric(frame["breadth"], errors="coerce")
        if breadth.isna().any() or not breadth.map(math.isfinite).all():
            raise RegimeEvaluationError("prices breadth column must be finite numbers")
        data["breadth"] = breadth.to_numpy(dtype=float)
    typed = pd.DataFrame(data, index=index).sort_index()
    return typed


def read_forecast_csv(path: str | Path) -> list[ForecastSample]:
    """Read ``prediction_id,as_of,probability,outcome,realized_at[,horizon]``."""

    try:
        frame = pd.read_csv(path)
    except (OSError, pd.errors.ParserError, pd.errors.EmptyDataError) as exc:
        raise RegimeEvaluationError(f"cannot read forecasts {path}: {exc}") from exc
    required = {"prediction_id", "as_of", "probability", "outcome", "realized_at"}
    missing = sorted(required - set(frame.columns))
    if missing:
        raise RegimeEvaluationError(
            "forecasts are missing column(s): " + ", ".join(missing)
        )
    samples: list[ForecastSample] = []
    seen: set[str] = set()
    for index, row in frame.iterrows():
        prediction_id = str(row["prediction_id"]).strip()
        if prediction_id in seen:
            raise RegimeEvaluationError(f"duplicate prediction_id: {prediction_id}")
        seen.add(prediction_id)
        try:
            as_of = datetime.fromisoformat(str(row["as_of"]).replace("Z", "+00:00"))
            realized_at = datetime.fromisoformat(
                str(row["realized_at"]).replace("Z", "+00:00")
            )
            probability = float(row["probability"])
            outcome_value = float(row["outcome"])
        except (TypeError, ValueError) as exc:
            raise RegimeEvaluationError(
                f"forecast row {index + 2} is not parseable: {exc}"
            ) from exc
        if outcome_value not in (0.0, 1.0):
            raise RegimeEvaluationError(
                f"forecast {prediction_id}: outcome must be 0 or 1"
            )
        samples.append(
            ForecastSample(
                prediction_id=prediction_id,
                as_of=as_of,
                probability=probability,
                outcome=int(outcome_value),
                realized_at=realized_at,
                horizon=str(row.get("horizon", "") or ""),
            )
        )
    if not samples:
        raise RegimeEvaluationError("forecast file holds no rows")
    return samples


def store_forecasts(store: Any, *, as_of: Optional[datetime] = None) -> list[ForecastSample]:
    """Settled, binary forecasts from the ledger; unusable rows are skipped."""

    cutoff = None if as_of is None else _utc(as_of)
    samples: list[ForecastSample] = []
    for prediction, outcome in store.settled_predictions():
        probability = prediction.probability
        score = outcome.score
        if probability is None or score is None or float(score) not in (0.0, 1.0):
            continue
        if cutoff is not None and (
            prediction.as_of > cutoff or outcome.realized_at > cutoff
        ):
            continue
        samples.append(
            ForecastSample(
                prediction_id=prediction.id,
                as_of=_utc(prediction.as_of),
                probability=float(probability),
                outcome=int(float(score)),
                realized_at=_utc(outcome.realized_at),
                horizon=str(prediction.horizon),
            )
        )
    return samples


def _fold_stamps(
    as_ofs: Iterable[datetime], max_folds: int
) -> list[datetime]:
    unique = sorted({_utc(stamp) for stamp in as_ofs})
    if not unique:
        raise RegimeEvaluationError("no prediction timestamps to label")
    if max_folds < 1:
        raise RegimeEvaluationError("max_folds must be at least 1")
    if max_folds == 1:
        return [unique[-1]]
    if len(unique) <= max_folds:
        return unique
    # Keep the first and last folds so the evaluation still spans the sample.
    indices = sorted(
        {
            round(position * (len(unique) - 1) / (max_folds - 1))
            for position in range(max_folds)
        }
    )
    return [unique[index] for index in indices]


def assign_regime_labels(
    prices: pd.DataFrame,
    as_ofs: Iterable[datetime],
    *,
    breadth: Optional[pd.Series] = None,
    window: int = DEFAULT_WINDOW,
    seed: int = DEFAULT_SEED,
    n_states: int = DEFAULT_STATES,
    min_observations: int = DEFAULT_MIN_OBSERVATIONS,
    max_iter: int = DEFAULT_MAX_ITER,
    tolerance: float = DEFAULT_TOLERANCE,
    max_folds: int = DEFAULT_MAX_FOLDS,
) -> RegimeLabelSet:
    """Label each instant with the HMM argmax and the rule-based baseline.

    The HMM is refit at every fold (or once, when there is a single instant) on
    rows at or before that fold. A prediction between folds takes the label of
    the most recent fold at or before it, so the label it sees is never fitted
    on a row after the prediction.

    The returned :class:`RegimeLabelSet` also carries ``folds_fitted``, the
    number of refits that produced these labels, so a caller can report the
    walk-forward depth instead of the number of labelled instants.
    """

    stamps = [_utc(stamp) for stamp in as_ofs]
    if not stamps:
        return RegimeLabelSet(labels=[], folds_fitted=0)
    folds = _fold_stamps(stamps, max_folds)
    while True:
        try:
            if len(folds) == 1:
                report = fit_regime_probabilities(
                    prices,
                    as_of=folds[0],
                    breadth=breadth,
                    window=window,
                    seed=seed,
                    n_states=n_states,
                    min_observations=min_observations,
                    max_iter=max_iter,
                    tolerance=tolerance,
                )
                fold_reports = [
                    RegimeLabel(
                        as_of=folds[0],
                        hmm=max(
                            report.probabilities,
                            key=lambda name: report.probabilities[name],
                        ),
                        hmm_probabilities=dict(report.probabilities),
                        rule="",
                    )
                ]
            else:
                walk = walk_forward_regime_probabilities(
                    prices,
                    fold_as_ofs=folds,
                    breadth=breadth,
                    window=window,
                    seed=seed,
                    n_states=n_states,
                    min_observations=min_observations,
                    max_iter=max_iter,
                    tolerance=tolerance,
                )
                fold_reports = [
                    RegimeLabel(
                        as_of=folds[index],
                        hmm=max(
                            fold.probabilities,
                            key=lambda name: fold.probabilities[name],
                        ),
                        hmm_probabilities=dict(fold.probabilities),
                        rule="",
                    )
                    for index, fold in enumerate(walk.folds)
                ]
            break
        except InsufficientRegimeHistory as error:
            # Early folds can predate the 200-bar trend warmup. Drop the
            # unusable prefix and refit; a prediction before the first usable
            # fold is labelled ``insufficient`` below, never fitted forward.
            if len(folds) == 1:
                fold_reports = []
                break
            start = 0 if error.fold_index is None else error.fold_index + 1
            if start == 0 or start >= len(folds):
                raise
            folds = folds[start:]

    cutoff = _naive_utc(max(stamps))
    visible = prices.loc[prices.index <= cutoff]
    if breadth is None:
        breadth_series = visible.get("breadth")
    else:
        breadth_series = pd.Series(breadth).reindex(prices.index)
        breadth_series = breadth_series.loc[breadth_series.index <= cutoff]
    features = regime_features(visible["close"].astype(float), breadth_series)
    rule_by_stamp: dict[pd.Timestamp, str] = {
        pd.Timestamp(index): str(value) for index, value in features["regime"].items()
    }

    labeled: list[RegimeLabel] = []
    for stamp in stamps:
        position = bisect_right(folds, stamp) - 1
        if position < 0 or position >= len(fold_reports):
            labeled.append(
                RegimeLabel(
                    as_of=stamp,
                    hmm="insufficient",
                    hmm_probabilities={},
                    rule="unknown",
                )
            )
            continue
        fold = fold_reports[position]
        rule_stamp = _naive_utc(stamp)
        candidates = [value for index, value in rule_by_stamp.items() if index <= rule_stamp]
        labeled.append(
            RegimeLabel(
                as_of=stamp,
                hmm=fold.hmm,
                hmm_probabilities=dict(fold.hmm_probabilities),
                rule=candidates[-1] if candidates else "unknown",
            )
        )
    return RegimeLabelSet(labels=labeled, folds_fitted=len(fold_reports))


def _population(values: Sequence[float]) -> Optional[float]:
    if not values:
        return None
    return float(sum(values) / len(values))


def _slice_metrics(rows: Sequence[Mapping[str, Any]], key: str) -> dict[str, Any]:
    groups: dict[str, list[Mapping[str, Any]]] = {}
    for row in rows:
        label = str(row.get(key) or "unknown")
        groups.setdefault(label, []).append(row)
    payload: dict[str, Any] = {}
    for label in sorted(groups):
        cohort = groups[label]
        probabilities = [float(row["probability"]) for row in cohort]
        outcomes = [int(row["outcome"]) for row in cohort]
        errors = [
            (probability - outcome) ** 2
            for probability, outcome in zip(probabilities, outcomes)
        ]
        mean_probability = _population(probabilities)
        observed_rate = _population([float(value) for value in outcomes])
        payload[label] = {
            "n": len(cohort),
            "mean_probability": mean_probability,
            "observed_rate": observed_rate,
            "brier": _population(errors),
            "calibration_gap": (
                None
                if mean_probability is None or observed_rate is None
                else abs(mean_probability - observed_rate)
            ),
        }
    return payload


def temporal_calibration_score(
    rows: Sequence[Mapping[str, Any]],
    key: str,
    *,
    min_bin: int = DEFAULT_MIN_BIN,
) -> dict[str, Any]:
    """Score the label-defined base rate using only outcomes known at ``as_of``.

    The base rate is Laplace-smoothed (``(positives + 1) / (n + 2)``). A label
    with fewer than ``min_bin`` earlier outcomes is skipped rather than scored
    against a number invented from one observation. A row's own outcome is
    never visible to its own prediction: it can only enter a later forecast's
    history after ``realized_at``.
    """

    if min_bin < 1:
        raise RegimeEvaluationError("min_bin must be at least 1")
    ordered = sorted(rows, key=lambda row: (row["as_of"], row["prediction_id"]))
    events = sorted(rows, key=lambda row: (row["realized_at"], row["prediction_id"]))
    counts: dict[str, list[int]] = {}
    cursor = 0
    errors: dict[str, float] = {}
    skipped = 0
    for row in ordered:
        while cursor < len(events) and events[cursor]["realized_at"] <= row["as_of"]:
            event = events[cursor]
            label = str(event.get(key) or "unknown")
            bucket = counts.setdefault(label, [0, 0])
            bucket[0] += 1
            bucket[1] += int(event["outcome"])
            cursor += 1
        label = str(row.get(key) or "unknown")
        seen, positives = counts.get(label, [0, 0])
        if seen < min_bin:
            skipped += 1
            continue
        rate = (positives + 1.0) / (seen + 2.0)
        errors[str(row["prediction_id"])] = (rate - float(row["outcome"])) ** 2
    return {
        "scored": len(errors),
        "skipped": skipped,
        "brier": _population(list(errors.values())),
        "errors": errors,
    }


def _bootstrap_interval(
    values: Sequence[float], *, iterations: int, seed: int
) -> tuple[Optional[float], Optional[float]]:
    if iterations < 1 or len(values) < 2:
        return None, None
    rng = random.Random(seed)  # noqa: S311  # bootstrap resampling is statistical, not cryptographic
    means: list[float] = []
    size = len(values)
    for _ in range(iterations):
        total = 0.0
        for _ in range(size):
            total += values[rng.randrange(size)]
        means.append(total / size)
    means.sort()
    low = means[int((1.0 - CONFIDENCE) / 2.0 * (len(means) - 1))]
    high = means[int((1.0 + CONFIDENCE) / 2.0 * (len(means) - 1))]
    return float(low), float(high)


def _digest(payload: Mapping[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def evaluate_regime_slices(
    samples: Sequence[ForecastSample],
    prices: pd.DataFrame,
    *,
    as_of: Optional[datetime] = None,
    window: int = DEFAULT_WINDOW,
    seed: int = DEFAULT_SEED,
    n_states: int = DEFAULT_STATES,
    min_observations: int = DEFAULT_MIN_OBSERVATIONS,
    max_folds: int = DEFAULT_MAX_FOLDS,
    min_bin: int = DEFAULT_MIN_BIN,
    bootstrap: int = DEFAULT_BOOTSTRAP,
) -> dict[str, Any]:
    """Compare the HMM and rule labels as calibration slices, out of sample."""

    if bootstrap < 0:
        raise RegimeEvaluationError("bootstrap must be non-negative")
    cutoff = None if as_of is None else _utc(as_of)
    chosen = [
        sample
        for sample in samples
        if cutoff is None
        or (sample.as_of <= cutoff and sample.realized_at <= cutoff)
    ]
    if len(chosen) < 2:
        raise RegimeEvaluationError(
            "at least two settled forecasts are needed for an evaluation"
        )
    if not isinstance(prices, pd.DataFrame) or "close" not in prices.columns:
        raise RegimeEvaluationError("prices must be a DataFrame with a 'close' column")
    price_cutoff = _naive_utc(
        cutoff if cutoff is not None else max(sample.as_of for sample in chosen)
    )
    visible_prices = prices.loc[prices.index <= price_cutoff]
    if visible_prices.empty:
        raise RegimeEvaluationError("no price rows fall at or before the cutoff")

    label_set = assign_regime_labels(
        visible_prices,
        [sample.as_of for sample in chosen],
        window=window,
        seed=seed,
        n_states=n_states,
        min_observations=min_observations,
        max_folds=max_folds,
    )
    labels = label_set.labels
    label_by_stamp = {_utc(label.as_of): label for label in labels}
    rows: list[dict[str, Any]] = []
    skipped_before_warmup = 0
    for sample in chosen:
        label = label_by_stamp[_utc(sample.as_of)]
        if label.hmm == "insufficient" or label.rule == "unknown":
            skipped_before_warmup += 1
            continue
        row = sample.to_dict()
        row.update(
            {
                "as_of": sample.as_of,
                "realized_at": sample.realized_at,
                "hmm": label.hmm,
                "hmm_probabilities": dict(label.hmm_probabilities),
                "rule": label.rule,
            }
        )
        rows.append(row)
    rows.sort(key=lambda row: (row["as_of"], row["prediction_id"]))

    hmm_score = temporal_calibration_score(rows, "hmm", min_bin=min_bin)
    rule_score = temporal_calibration_score(rows, "rule", min_bin=min_bin)
    common = sorted(set(hmm_score["errors"]) & set(rule_score["errors"]))
    paired = [hmm_score["errors"][key] for key in common]
    deltas = [
        rule_score["errors"][key] - hmm_score["errors"][key] for key in common
    ]
    hmm_brier = _population(paired)
    rule_brier = _population([rule_score["errors"][key] for key in common])
    delta = _population(deltas)
    low, high = _bootstrap_interval(deltas, iterations=bootstrap, seed=seed)
    if low is not None and low > 0.0:
        verdict = "hmm_better"
    elif high is not None and high < 0.0:
        verdict = "rule_better"
    else:
        verdict = "inconclusive"

    model_version = MODEL_VERSION
    report: dict[str, Any] = {
        "spec_version": EVALUATION_VERSION,
        "model": MODEL_FAMILY,
        "model_version": model_version,
        "as_of": (cutoff or max(sample.realized_at for sample in chosen)).isoformat(),
        "prices": {
            "rows": int(len(visible_prices)),
            "start": visible_prices.index[0].isoformat(),
            "end": visible_prices.index[-1].isoformat(),
        },
        "samples": len(chosen),
        "eligible_samples": len(rows),
        "skipped_before_warmup": skipped_before_warmup,
        "folds_fitted": label_set.folds_fitted,
        "eligible_instants": len({row["as_of"] for row in rows}),
        "window": window,
        "seed": seed,
        "min_bin": min_bin,
        "bootstrap": {
            "iterations": bootstrap,
            "seed": seed,
            "confidence": CONFIDENCE,
        },
        "score": {
            "scored_pairs": len(common),
            "skipped_no_history": {
                "hmm": hmm_score["skipped"],
                "rule": rule_score["skipped"],
                "unpaired": len(set(hmm_score["errors"]) ^ set(rule_score["errors"])),
            },
            "hmm_brier": hmm_brier,
            "rule_brier": rule_brier,
            "delta": delta,
            "relative_delta": (
                None
                if delta is None or not rule_brier
                else delta / rule_brier
            ),
            "ci_low": low,
            "ci_high": high,
            "verdict": verdict,
        },
        "by_regime": {
            "hmm": _slice_metrics(rows, "hmm"),
            "rule": _slice_metrics(rows, "rule"),
        },
        "promotion": {
            "default_remains": "rule",
            "eligible_for_separate_review": verdict == "hmm_better",
            "note": (
                "Promotion is a separate dashboard-contract change; this "
                "command only reports out-of-sample evidence."
            ),
        },
        "model_card": model_card(),
        "limitations": [
            "the score tests the label as a calibration slice, not the HMM posterior",
            "regimes are assumed exchangeable within a label; a changing market can break that",
            "the base rate is Laplace-smoothed and needs earlier settled outcomes in the same label",
            "a short fixture or one active regime can leave a label with no history",
            "research evaluation only; no forecast path and no execution path",
        ],
    }
    report["digest"] = _digest(
        {key: value for key, value in report.items() if key != "digest"}
    )
    return report


__all__ = [
    "CONFIDENCE",
    "DEFAULT_BOOTSTRAP",
    "DEFAULT_MAX_FOLDS",
    "DEFAULT_MIN_BIN",
    "EVALUATION_VERSION",
    "ForecastSample",
    "RegimeEvaluationError",
    "RegimeLabel",
    "RegimeLabelSet",
    "assign_regime_labels",
    "evaluate_regime_slices",
    "read_forecast_csv",
    "read_price_csv",
    "store_forecasts",
    "temporal_calibration_score",
]
