"""Causal regime conditioning for return quantiles (#129).

Two pieces, both strictly forward-looking:

* :func:`forward_state_probabilities` filters regime labels into
  ``P(state_t | labels_0..t)``. It never smooths, so the value at step ``t``
  cannot depend on what happened after ``t``.
* :class:`RegimeConditionedQuantiles` fits return quantiles per regime. A regime
  with fewer than ``min_observations`` weighted observations falls back to the
  pooled sample and says so (``pooled=True``) instead of dropping the regime.

The output is the shared :class:`~janus.forecast.quantiles.QuantileForecast`, so a
caller can compare it with the empirical baseline without new plumbing.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Mapping, Sequence

import numpy as np

from .quantiles import QuantileForecast, _validate_probabilities


def _normalised_row(row: Mapping[str, float], expected: set[str], where: str) -> np.ndarray:
    if set(row) != expected:
        raise ValueError(f"{where} must name every state, got {sorted(row)}")
    values = np.array([float(row[state]) for state in sorted(expected)], dtype=float)
    if not np.isfinite(values).all() or (values < 0).any():
        raise ValueError(f"{where} must be finite and non-negative")
    total = float(values.sum())
    if abs(total - 1.0) > 1e-9:
        raise ValueError(f"{where} must sum to 1, got {total}")
    return values


def forward_state_probabilities(
    labels: Iterable[str],
    *,
    prior: Mapping[str, float],
    transition: Mapping[str, Mapping[str, float]],
) -> list[dict[str, float]]:
    """``P(state_t | labels_0..t)`` for every label, in one forward pass."""

    states = tuple(sorted(prior))
    if not states:
        raise ValueError("prior must declare at least one state")
    missing = [state for state in states if state not in transition]
    unknown = [state for state in transition if state not in states]
    if missing or unknown:
        raise ValueError(
            f"transition must have one row per prior state "
            f"(missing {sorted(missing)}, unknown {sorted(unknown)})"
        )
    probabilities = _normalised_row(prior, set(states), "prior")
    matrix = np.array(
        [_normalised_row(transition[state], set(states), f"transition row {state!r}") for state in states]
    )
    output: list[dict[str, float]] = []
    for position, label in enumerate(labels):
        if label not in states:
            raise ValueError(f"unknown regime label at position {position}: {label!r}")
        posterior = (probabilities @ matrix) * np.array(
            [1.0 if state == label else 0.0 for state in states]
        )
        total = float(posterior.sum())
        if total <= 0.0:
            raise ValueError(
                f"regime label {label!r} at position {position} has zero probability "
                "under the transition matrix"
            )
        probabilities = posterior / total
        output.append({state: float(value) for state, value in zip(states, probabilities)})
    if not output:
        raise ValueError("labels must not be empty")
    return output


def _weighted_quantiles(
    values: np.ndarray, weights: np.ndarray, probabilities: Sequence[float]
) -> np.ndarray:
    order = np.argsort(values, kind="stable")
    sorted_values, sorted_weights = values[order], weights[order]
    # Rows with no weight are not part of this regime: keeping them makes ``xp``
    # repeat, and ``np.interp`` then reads quantiles off the wrong order
    # statistics -- a tail outside the regime's own support.
    positive = sorted_weights > 0.0
    sorted_values, sorted_weights = sorted_values[positive], sorted_weights[positive]
    if sorted_values.size == 0:
        raise ValueError("state weights must carry positive mass")
    cumulative = np.cumsum(sorted_weights)
    total = float(cumulative[-1])
    if total <= 0.0:
        raise ValueError("state weights must carry positive mass")
    positions = (cumulative - 0.5 * sorted_weights) / total
    return np.interp(probabilities, positions, sorted_values)


@dataclass(frozen=True)
class RegimeQuantileForecast:
    quantiles: QuantileForecast
    regime: str
    pooled: bool
    observations: int


class RegimeConditionedQuantiles:
    """Quantiles per regime, with an explicit pooled fallback."""

    def __init__(
        self,
        quantiles: Sequence[float] = (0.1, 0.5, 0.9),
        *,
        min_observations: int = 20,
    ) -> None:
        self.quantiles = _validate_probabilities(quantiles)
        if float(min_observations) != int(min_observations):
            raise ValueError(
                f"min_observations must be a whole number, got {min_observations}"
            )
        if min_observations < 1:
            raise ValueError(f"min_observations must be >= 1, got {min_observations}")
        self.min_observations = int(min_observations)
        self._samples: dict[str, tuple[np.ndarray, np.ndarray]] | None = None
        self._pooled = (np.empty(0), np.empty(0))

    def fit(
        self,
        returns: Sequence[float],
        state_weights: Sequence[Mapping[str, float]],
    ) -> "RegimeConditionedQuantiles":
        values = np.asarray(list(returns), dtype=float)
        if values.ndim != 1 or values.size == 0:
            raise ValueError("returns must be a non-empty one-dimensional sequence")
        if not np.isfinite(values).all():
            raise ValueError("returns contain a non-finite value")
        if len(state_weights) != values.size:
            raise ValueError(
                f"returns has {values.size} values but state_weights has "
                f"{len(state_weights)} rows"
            )
        regimes = sorted({state for row in state_weights for state in row})
        if not regimes:
            raise ValueError("state_weights must declare at least one regime")
        matrix = np.array(
            [
                _normalised_row(row, set(regimes), f"state_weights row {index}")
                for index, row in enumerate(state_weights)
            ]
        )
        self._samples = {
            regime: (values, matrix[:, column])
            for column, regime in enumerate(regimes)
        }
        self._pooled = (values, np.ones(values.size, dtype=float))
        return self

    def predict(self, *, regime: str, horizon: int = 1) -> RegimeQuantileForecast:
        if self._samples is None:
            raise RuntimeError("model is not fitted")
        if horizon < 1:
            raise ValueError("horizon must be >= 1")
        if regime not in self._samples:
            raise ValueError(f"unknown regime: {regime!r}")
        values, weights = self._samples[regime]
        mass = float(weights.sum())
        pooled = mass < self.min_observations
        chosen_values, chosen_weights = (
            self._pooled if pooled else (values, weights)
        )
        numbers = [
            float(value)
            for value in _weighted_quantiles(
                chosen_values * float(np.sqrt(horizon)), chosen_weights, self.quantiles
            )
        ]
        observed = max(1, int(round(mass)))
        return RegimeQuantileForecast(
            quantiles=QuantileForecast.from_values(
                self.quantiles, numbers, observations=observed
            ),
            regime=regime,
            pooled=pooled,
            observations=observed,
        )
