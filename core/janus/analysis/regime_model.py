"""A Gaussian HMM over the existing regime features, fitted as of ``as_of``.

The rule-based :func:`janus.analysis.regime.classify_regime` answers "which
label is this row"; this module answers "how sure is the model, and of what".
It reuses :func:`janus.analysis.regime.regime_features` for volatility, trend,
and breadth and never re-derives them.

Three properties are the contract:

- **Point-in-time.** Rows after ``as_of`` are dropped before anything else, so
  a future bar cannot change an earlier fit.
- **Deterministic.** The EM initialisation is seeded; the same rows, seed, and
  ``as_of`` produce the same probabilities and the same digest. States are
  re-ordered by their fitted mean volatility, so the labels do not switch
  between folds.
- **Fail closed.** Too few usable rows raise :class:`InsufficientRegimeHistory`
  with the required and observed counts; a non-finite feature row raises
  :class:`NonFiniteRegimeFeature` instead of being dropped.

The fit is batch-only and offline: no streaming update, no GPU, no optional
dependency. Everything is pure NumPy.
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Optional, Sequence

import numpy as np
import pandas as pd

from .regime import regime_features

MODEL_FAMILY = "gaussian-hmm"
MODEL_VERSION = "regime-hmm-v1"
FEATURE_COLUMNS: tuple[str, ...] = ("volatility", "trend", "breadth")
DEFAULT_SEED = 7
DEFAULT_WINDOW = 252
DEFAULT_MIN_OBSERVATIONS = 60
DEFAULT_STATES = 2
DEFAULT_MAX_ITER = 200
DEFAULT_TOLERANCE = 1e-7
VARIANCE_FLOOR = 1e-3
TRANSITION_SMOOTHING = 1e-6

#: The static model card is part of the research contract, not a dashboard
#: field: it names the features, the window, the pinned version and the known
#: ways the fit can mislead. ``model_card`` copies it so a caller can annotate
#: one evaluation without mutating the next.
REGIME_MODEL_CARD: dict[str, Any] = {
    "model": MODEL_FAMILY,
    "model_version": MODEL_VERSION,
    "version_pinning": (
        "every report carries model_version and a digest over its fitted "
        "window, seed and posterior; consumers must reject an unknown version"
    ),
    "family": "Gaussian hidden Markov model fitted with Baum-Welch EM",
    "features": list(FEATURE_COLUMNS),
    "feature_source": "janus.analysis.regime.regime_features",
    "training_window": {
        "default_rows": DEFAULT_WINDOW,
        "minimum_rows": DEFAULT_MIN_OBSERVATIONS,
        "selection": "trailing rows at or before the report's as_of",
    },
    "states": {
        "default": DEFAULT_STATES,
        "names": ["calm", "stressed"],
        "ordering": "ascending fitted mean volatility",
    },
    "output": (
        "filtered posterior for the newest visible row; no future bar enters "
        "the feature frame or the forward pass"
    ),
    "known_failure_modes": [
        "a window containing one active regime splits it arbitrarily",
        "well-separated states push posteriors to 0 or 1 and hide uncertainty",
        "state meaning is relative to the fitted window, not a fixed taxonomy",
        "a short or non-stationary window can make the transition matrix unstable",
        "Gaussian emissions are an approximation to fat-tailed market returns",
        "EM can converge to a local optimum; the seed makes it reproducible, not correct",
    ],
    "assumptions": [
        "regimes persist and the fitted transition matrix describes that persistence",
        "the trailing window is representative of the state the newest row belongs to",
        "the three features carry the regime information relevant to calibration",
        "calibration slices are exchangeable within a label until the market changes",
    ],
    "evaluation": {
        "protocol": (
            "walk-forward refit at each prediction as_of; compare regime-sliced "
            "temporal base-rate Brier against the rule-based slice with a paired "
            "bootstrap interval (janus regime evaluate)"
        ),
        "status": "research-only; classify_regime remains the dashboard default",
        "promotion_criteria": (
            "a reviewed run whose 95% interval for the paired difference is "
            "entirely above zero, plus a separate dashboard-contract change"
        ),
    },
    "limitations": [
        "no macro, options or cross-asset feature",
        "no BIC or state-count selection in the default path",
        "batch-only: no online or streaming update",
    ],
}


def model_card() -> dict[str, Any]:
    """Return a deep copy of :data:`REGIME_MODEL_CARD`."""

    return json.loads(json.dumps(REGIME_MODEL_CARD))


class RegimeModelError(ValueError):
    """Base class for a regime model that cannot run on the given input."""


class InsufficientRegimeHistory(RegimeModelError):
    """There are fewer usable feature rows than the minimum window requires."""

    def __init__(
        self, required: int, observed: int, *, fold_index: Optional[int] = None
    ) -> None:
        self.required = int(required)
        self.observed = int(observed)
        self.fold_index = fold_index
        where = "" if fold_index is None else f" in walk-forward fold {fold_index}"
        super().__init__(
            f"insufficient regime history{where}: "
            f"required {self.required} rows, observed {self.observed}"
        )


class NonFiniteRegimeFeature(RegimeModelError):
    """A feature row at or before ``as_of`` is not finite; nothing is dropped."""

    def __init__(self, feature: str, row: Any, value: float) -> None:
        self.feature = feature
        self.row = str(row)
        self.value = float(value)
        super().__init__(
            f"non-finite {feature} at {self.row}: {self.value!r}; "
            "the row is rejected instead of being dropped"
        )


def _as_of_stamp(as_of: datetime) -> pd.Timestamp:
    if not isinstance(as_of, datetime):
        raise RegimeModelError("as_of must be a datetime")
    if as_of.tzinfo is None or as_of.tzinfo.utcoffset(as_of) is None:
        raise RegimeModelError("as_of must be timezone-aware")
    stamp = pd.Timestamp(as_of)
    if stamp.tz is not None:
        stamp = stamp.tz_convert("UTC").tz_localize(None)
    return stamp


def _state_names(count: int) -> tuple[str, ...]:
    if count == 2:
        return ("calm", "stressed")
    if count == 3:
        return ("calm", "normal", "stressed")
    return tuple(f"state_{index}" for index in range(count))


def _validate_options(
    *, window: int, min_observations: int, n_states: int, seed: int
) -> None:
    for name, value in (
        ("window", window),
        ("min_observations", min_observations),
        ("n_states", n_states),
    ):
        if isinstance(value, bool) or not isinstance(value, int):
            raise RegimeModelError(f"{name} must be an integer, got {value!r}")
    if window < 2:
        raise RegimeModelError(f"window must be at least 2, got {window}")
    if min_observations < 2:
        raise RegimeModelError(
            f"min_observations must be at least 2, got {min_observations}"
        )
    if window < min_observations:
        raise RegimeModelError(
            f"window {window} is shorter than min_observations {min_observations}"
        )
    if n_states < 2:
        raise RegimeModelError(f"n_states must be at least 2, got {n_states}")
    if isinstance(seed, bool) or not isinstance(seed, int) or seed < 0:
        raise RegimeModelError(f"seed must be a non-negative integer, got {seed!r}")


def _feature_frame(
    prices: pd.DataFrame,
    *,
    as_of: datetime,
    breadth: Optional[pd.Series],
) -> pd.DataFrame:
    if not isinstance(prices, pd.DataFrame):
        raise RegimeModelError("prices must be a pandas DataFrame")
    if not isinstance(prices.index, pd.DatetimeIndex):
        raise RegimeModelError("prices must carry a DatetimeIndex")
    if "close" not in prices.columns:
        raise RegimeModelError("prices must include a 'close' column")

    stamp = _as_of_stamp(as_of)
    visible = prices.loc[prices.index <= stamp]
    if visible.empty:
        return pd.DataFrame(columns=list(FEATURE_COLUMNS), dtype=float)

    series = visible["close"].astype(float)
    breadth_series = breadth if breadth is not None else visible.get("breadth")
    if breadth_series is not None:
        breadth_series = pd.Series(breadth_series).reindex(prices.index)
        breadth_series = breadth_series.loc[breadth_series.index <= stamp]
    return regime_features(series, breadth_series)


def _usable_matrix(
    features: pd.DataFrame,
    *,
    min_observations: int,
    window: int,
    fold_index: Optional[int],
) -> pd.DataFrame:
    if features.empty:
        raise InsufficientRegimeHistory(
            min_observations, 0, fold_index=fold_index
        )
    finite = np.isfinite(features[list(FEATURE_COLUMNS)].to_numpy(dtype=float))
    complete = finite.all(axis=1)
    # A leading run of incomplete rows is the indicator warmup (the 200-bar
    # trend window), not corrupt data: those rows are unavailable, not dropped.
    first_complete = int(np.argmax(complete)) if complete.any() else None
    if first_complete is None:
        raise InsufficientRegimeHistory(
            min_observations, 0, fold_index=fold_index
        )
    rows = features.iloc[first_complete:]
    matrix = rows[list(FEATURE_COLUMNS)].to_numpy(dtype=float)
    bad = ~np.isfinite(matrix)
    if bad.any():
        index, column = np.argwhere(bad)[0]
        raise NonFiniteRegimeFeature(
            FEATURE_COLUMNS[int(column)], rows.index[int(index)], matrix[index, column]
        )
    return rows.tail(window)


def _standardise(matrix: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    mean = matrix.mean(axis=0)
    std = matrix.std(axis=0)
    std = np.where(std > 0.0, std, 1.0)
    return (matrix - mean) / std, mean, std


def _kmeans_plus_plus(
    matrix: np.ndarray, n_states: int, rng: np.random.Generator
) -> np.ndarray:
    """Seeded k-means++ seeding, one centre per state.

    The seed makes the only stochastic step in the fit explicit. Distances are
    compared in the standardised feature space.
    """

    count = matrix.shape[0]
    centres = [matrix[int(rng.integers(count))]]
    for _ in range(1, n_states):
        distances = np.min(
            ((matrix[:, None, :] - np.asarray(centres)[None, :, :]) ** 2).sum(axis=2),
            axis=1,
        )
        total = float(distances.sum())
        if total <= 0.0:
            index = int(rng.integers(count))
        else:
            index = int(rng.choice(count, p=distances / total))
        centres.append(matrix[index])
    return np.asarray(centres, dtype=float)


def _initial_parameters(
    matrix: np.ndarray, n_states: int, seed: int
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    rng = np.random.default_rng(seed)
    centres = _kmeans_plus_plus(matrix, n_states, rng)
    distances = ((matrix[:, None, :] - centres[None, :, :]) ** 2).sum(axis=2)
    assignments = distances.argmin(axis=1)
    global_variance = matrix.var(axis=0)
    global_variance = np.where(global_variance > 0.0, global_variance, 1.0)
    means = np.empty((n_states, matrix.shape[1]))
    variances = np.empty_like(means)
    for state in range(n_states):
        members = matrix[assignments == state]
        if len(members) == 0:
            # An empty cluster is re-seeded on the worst-explained point instead
            # of being left with NaN parameters.
            worst = int(distances.min(axis=1).argmax())
            means[state] = matrix[worst]
            variances[state] = global_variance
        else:
            means[state] = members.mean(axis=0)
            variances[state] = members.var(axis=0)
    variances = np.maximum(variances, VARIANCE_FLOOR)
    transition = np.full((n_states, n_states), (1.0 - 0.9) / (n_states - 1))
    np.fill_diagonal(transition, 0.9)
    prior = np.full(n_states, 1.0 / n_states)
    return prior, transition, means, variances


def _log_emissions(
    matrix: np.ndarray, means: np.ndarray, variances: np.ndarray
) -> np.ndarray:
    norm = np.sum(np.log(2.0 * math.pi * variances), axis=1)
    squared = ((matrix[:, None, :] - means[None, :, :]) ** 2 / variances[None, :, :]).sum(
        axis=2
    )
    return -0.5 * (norm[None, :] + squared)


def _forward_backward(
    log_emissions: np.ndarray, prior: np.ndarray, transition: np.ndarray
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, float]:
    """Scaled forward-backward; returns filtered ``alpha`` and smoothed ``gamma``."""

    length, states = log_emissions.shape
    row_max = log_emissions.max(axis=1)
    scaled = np.exp(log_emissions - row_max[:, None])
    alpha = np.zeros((length, states))
    scaling = np.zeros(length)
    alpha[0] = prior * scaled[0]
    scaling[0] = alpha[0].sum()
    if scaling[0] <= 0.0:
        raise RegimeModelError("degenerate emission likelihood at the first row")
    alpha[0] /= scaling[0]
    for step in range(1, length):
        alpha[step] = (alpha[step - 1] @ transition) * scaled[step]
        scaling[step] = alpha[step].sum()
        alpha[step] /= scaling[step]
    beta = np.zeros((length, states))
    beta[-1] = 1.0
    for step in range(length - 2, -1, -1):
        beta[step] = (transition @ (scaled[step + 1] * beta[step + 1])) / scaling[step + 1]
    gamma = alpha * beta
    gamma /= gamma.sum(axis=1, keepdims=True)
    log_likelihood = float(np.log(scaling).sum() + row_max.sum())
    return alpha, beta, gamma, scaling, log_likelihood


def _xi_sum(
    alpha: np.ndarray,
    beta: np.ndarray,
    scaled: np.ndarray,
    transition: np.ndarray,
    scaling: np.ndarray,
) -> np.ndarray:
    length, states = alpha.shape
    totals = np.zeros((states, states))
    for step in range(length - 1):
        xi = alpha[step][:, None] * transition * (scaled[step + 1] * beta[step + 1])[None, :]
        totals += xi / scaling[step + 1]
    rows = totals.sum(axis=1, keepdims=True)
    rows = np.where(rows > 0.0, rows, 1.0)
    return totals / rows


def _em(
    matrix: np.ndarray,
    *,
    n_states: int,
    seed: int,
    max_iter: int,
    tolerance: float,
) -> dict[str, Any]:
    prior, transition, means, variances = _initial_parameters(matrix, n_states, seed)
    previous: Optional[float] = None
    iterations = 0
    converged = False
    for iteration in range(max_iter):
        log_emissions = _log_emissions(matrix, means, variances)
        alpha, beta, gamma, scaling, log_likelihood = _forward_backward(
            log_emissions, prior, transition
        )
        iterations = iteration + 1
        if previous is not None and abs(log_likelihood - previous) < tolerance:
            converged = True
            break
        previous = log_likelihood
        scaled = np.exp(log_emissions - log_emissions.max(axis=1)[:, None])
        totals = gamma.sum(axis=0)
        totals = np.where(totals > 0.0, totals, 1.0)
        prior = gamma[0] / gamma[0].sum()
        transition = _xi_sum(alpha, beta, scaled, transition, scaling)
        transition = transition + TRANSITION_SMOOTHING
        transition /= transition.sum(axis=1, keepdims=True)
        means = (gamma.T @ matrix) / totals[:, None]
        variances = (gamma.T @ (matrix**2)) / totals[:, None] - means**2
        variances = np.maximum(variances, VARIANCE_FLOOR)

    # Final E-step, so the reported posterior belongs to the reported params.
    log_emissions = _log_emissions(matrix, means, variances)
    alpha, beta, gamma, scaling, log_likelihood = _forward_backward(
        log_emissions, prior, transition
    )
    return {
        "prior": prior,
        "transition": transition,
        "means": means,
        "variances": variances,
        "alpha": alpha,
        "log_likelihood": log_likelihood,
        "iterations": iterations,
        "converged": converged,
    }


def _canonical_order(
    params: dict[str, Any],
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Reorder states by fitted mean volatility so labels never switch."""

    order = np.argsort(params["means"][:, 0], kind="stable")
    return (
        params["prior"][order],
        params["transition"][np.ix_(order, order)],
        params["means"][order],
        params["variances"][order],
        params["alpha"][:, order],
    )


@dataclass(frozen=True)
class RegimeProbabilityReport:
    """A point-in-time fit and the filtered regime probabilities it implies."""

    as_of: str
    model: str
    model_version: str
    seed: int
    window: int
    window_start: str
    window_end: str
    observations: int
    states: tuple[str, ...]
    probabilities: dict[str, float]
    log_likelihood: float
    iterations: int
    converged: bool
    digest: str

    def canonical_json(self) -> str:
        return json.dumps(
            {
                "as_of": self.as_of,
                "model": self.model,
                "model_version": self.model_version,
                "seed": self.seed,
                "window": self.window,
                "window_start": self.window_start,
                "window_end": self.window_end,
                "observations": self.observations,
                "states": list(self.states),
                "probabilities": self.probabilities,
                "log_likelihood": self.log_likelihood,
                "iterations": self.iterations,
                "converged": self.converged,
            },
            sort_keys=True,
            separators=(",", ":"),
        )

    def to_dict(self) -> dict[str, Any]:
        payload = json.loads(self.canonical_json())
        payload["digest"] = self.digest
        return payload


def _digest(payload: dict[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def fit_regime_probabilities(
    prices: pd.DataFrame,
    *,
    as_of: datetime,
    breadth: Optional[pd.Series] = None,
    window: int = DEFAULT_WINDOW,
    seed: int = DEFAULT_SEED,
    n_states: int = DEFAULT_STATES,
    min_observations: int = DEFAULT_MIN_OBSERVATIONS,
    max_iter: int = DEFAULT_MAX_ITER,
    tolerance: float = DEFAULT_TOLERANCE,
) -> RegimeProbabilityReport:
    """Fit a Gaussian HMM on rows ``<= as_of`` and report the latest posterior.

    ``prices`` is an as-of OHLC frame with a ``close`` column; ``breadth`` is an
    optional series, falling back to a ``breadth`` column. Probability mass sums
    to 1 within ``1e-6`` and is attached to the newest visible row's *filtered*
    posterior, so it uses no future bar inside the window.
    """

    _validate_options(
        window=window, min_observations=min_observations, n_states=n_states, seed=seed
    )
    features = _feature_frame(prices, as_of=as_of, breadth=breadth)
    rows = _usable_matrix(
        features,
        min_observations=min_observations,
        window=window,
        fold_index=None,
    )
    if len(rows) < min_observations:
        raise InsufficientRegimeHistory(min_observations, len(rows))

    matrix, _, _ = _standardise(rows[list(FEATURE_COLUMNS)].to_numpy(dtype=float))
    params = _em(
        matrix,
        n_states=n_states,
        seed=seed,
        max_iter=max_iter,
        tolerance=tolerance,
    )
    _, _, _, _, alpha = _canonical_order(params)
    names = _state_names(n_states)
    posterior = alpha[-1]
    posterior = posterior / posterior.sum()
    probabilities = {
        name: float(value) for name, value in zip(names, posterior)
    }
    stamp = _as_of_stamp(as_of).tz_localize("UTC").isoformat()
    payload = {
        "as_of": stamp,
        "model": MODEL_FAMILY,
        "model_version": MODEL_VERSION,
        "seed": seed,
        "window": window,
        "window_start": rows.index[0].isoformat(),
        "window_end": rows.index[-1].isoformat(),
        "observations": int(len(rows)),
        "states": list(names),
        "probabilities": probabilities,
        "log_likelihood": float(params["log_likelihood"]),
        "iterations": int(params["iterations"]),
        "converged": bool(params["converged"]),
    }
    return RegimeProbabilityReport(
        as_of=payload["as_of"],
        model=payload["model"],
        model_version=payload["model_version"],
        seed=payload["seed"],
        window=payload["window"],
        window_start=payload["window_start"],
        window_end=payload["window_end"],
        observations=payload["observations"],
        states=names,
        probabilities=probabilities,
        log_likelihood=payload["log_likelihood"],
        iterations=payload["iterations"],
        converged=payload["converged"],
        digest=_digest(payload),
    )


@dataclass(frozen=True)
class WalkForwardFold:
    index: int
    as_of: str
    window_start: str
    window_end: str
    observations: int
    probabilities: dict[str, float]
    stability: Optional[float]
    digest: str

    def to_dict(self) -> dict[str, Any]:
        payload = json.loads(self.canonical_json())
        payload["digest"] = self.digest
        return payload

    def canonical_json(self) -> str:
        return json.dumps(
            {
                "index": self.index,
                "as_of": self.as_of,
                "window_start": self.window_start,
                "window_end": self.window_end,
                "observations": self.observations,
                "probabilities": self.probabilities,
                "stability": self.stability,
            },
            sort_keys=True,
            separators=(",", ":"),
        )


@dataclass(frozen=True)
class WalkForwardRegimeReport:
    model: str
    model_version: str
    seed: int
    window: int
    min_observations: int
    folds: tuple[WalkForwardFold, ...]
    stability: Optional[float]
    digest: str

    def canonical_json(self) -> str:
        return json.dumps(
            {
                "model": self.model,
                "model_version": self.model_version,
                "seed": self.seed,
                "window": self.window,
                "min_observations": self.min_observations,
                "folds": [
                    json.loads(fold.canonical_json()) for fold in self.folds
                ],
                "stability": self.stability,
                "fold_digests": [fold.digest for fold in self.folds],
            },
            sort_keys=True,
            separators=(",", ":"),
        )

    def to_dict(self) -> dict[str, Any]:
        payload = json.loads(self.canonical_json())
        payload["digest"] = self.digest
        payload["folds"] = [fold.to_dict() for fold in self.folds]
        return payload


def _total_variation(left: dict[str, float], right: dict[str, float]) -> float:
    keys = set(left) | set(right)
    return 0.5 * sum(abs(left.get(key, 0.0) - right.get(key, 0.0)) for key in keys)


def walk_forward_regime_probabilities(
    prices: pd.DataFrame,
    *,
    fold_as_ofs: Sequence[datetime],
    breadth: Optional[pd.Series] = None,
    window: int = DEFAULT_WINDOW,
    seed: int = DEFAULT_SEED,
    n_states: int = DEFAULT_STATES,
    min_observations: int = DEFAULT_MIN_OBSERVATIONS,
    max_iter: int = DEFAULT_MAX_ITER,
    tolerance: float = DEFAULT_TOLERANCE,
) -> WalkForwardRegimeReport:
    """Refit at each fold and report probabilities plus per-fold stability.

    ``stability`` is ``1 - total variation`` between consecutive folds, in
    ``[0, 1]``; the first fold has no predecessor and reports ``None``. The
    aggregate is the mean over the folds that have a predecessor.
    """

    _validate_options(
        window=window, min_observations=min_observations, n_states=n_states, seed=seed
    )
    fold_list = list(fold_as_ofs)
    if len(fold_list) < 2:
        raise RegimeModelError(
            f"walk-forward needs at least 2 folds, got {len(fold_list)}"
        )
    stamps = [_as_of_stamp(stamp) for stamp in fold_list]
    for previous, current in zip(stamps, stamps[1:]):
        if current <= previous:
            raise RegimeModelError(
                "fold_as_ofs must be strictly increasing; "
                f"got {previous.isoformat()} then {current.isoformat()}"
            )

    folds: list[WalkForwardFold] = []
    previous_probabilities: Optional[dict[str, float]] = None
    stabilities: list[float] = []
    for index, _stamp in enumerate(stamps):
        try:
            fold_report = fit_regime_probabilities(
                prices,
                as_of=fold_list[index],
                breadth=breadth,
                window=window,
                seed=seed,
                n_states=n_states,
                min_observations=min_observations,
                max_iter=max_iter,
                tolerance=tolerance,
            )
        except InsufficientRegimeHistory as error:
            raise InsufficientRegimeHistory(
                error.required, error.observed, fold_index=index
            ) from error
        stability = (
            None
            if previous_probabilities is None
            else 1.0 - _total_variation(previous_probabilities, fold_report.probabilities)
        )
        if stability is not None:
            stabilities.append(stability)
        fold_payload = {
            "index": index,
            "as_of": fold_report.as_of,
            "window_start": fold_report.window_start,
            "window_end": fold_report.window_end,
            "observations": fold_report.observations,
            "probabilities": fold_report.probabilities,
            "stability": stability,
        }
        folds.append(
            WalkForwardFold(
                index=index,
                as_of=fold_report.as_of,
                window_start=fold_report.window_start,
                window_end=fold_report.window_end,
                observations=fold_report.observations,
                probabilities=fold_report.probabilities,
                stability=stability,
                digest=_digest(fold_payload),
            )
        )
        previous_probabilities = fold_report.probabilities

    aggregate = float(np.mean(stabilities)) if stabilities else None
    payload = {
        "model": MODEL_FAMILY,
        "model_version": MODEL_VERSION,
        "seed": seed,
        "window": window,
        "min_observations": min_observations,
        "folds": [json.loads(fold.canonical_json()) for fold in folds],
        "stability": aggregate,
        "fold_digests": [fold.digest for fold in folds],
    }
    report = WalkForwardRegimeReport(
        model=MODEL_FAMILY,
        model_version=MODEL_VERSION,
        seed=seed,
        window=window,
        min_observations=min_observations,
        folds=tuple(folds),
        stability=aggregate,
        digest=_digest(payload),
    )
    return report

