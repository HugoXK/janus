from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Iterable, Protocol, Sequence

import numpy as np


def _validate_probabilities(probabilities: Iterable[float]) -> tuple[float, ...]:
    values = tuple(float(value) for value in probabilities)
    if not values or any(not 0.0 < value < 1.0 for value in values):
        raise ValueError("quantiles must be strictly between 0 and 1")
    if list(values) != sorted(values):
        raise ValueError("quantiles must be sorted")
    keys = [f"{value:.2f}" for value in values]
    if len(set(keys)) != len(keys):
        raise ValueError("quantiles must be at least 0.01 apart")
    return values


class QuantileModel(Protocol):
    """The interface every quantile model shares: ``fit`` then ``predict``.

    Models that condition on features or on a regime still return
    :class:`QuantileForecast`, so a caller (backtest, scenario tree, MCP tool)
    can swap an empirical baseline for a learned one without changing its code.
    """

    def fit(self, *args: Any, **kwargs: Any) -> "QuantileModel": ...

    def predict(self, *, horizon: int = 1) -> QuantileForecast: ...


@dataclass(frozen=True)
class QuantileForecast:
    quantiles: dict[str, float]
    level: float
    observations: int

    @classmethod
    def from_values(
        cls,
        probabilities: Sequence[float],
        values: Sequence[float],
        *,
        observations: int,
    ) -> "QuantileForecast":
        """Build a forecast from already-computed quantile values.

        The same checks every model owes its caller: probabilities inside
        ``(0, 1)``, sorted, one value each, finite and non-decreasing (a
        crossing forecast is a bug, not a shape).
        """

        probs = _validate_probabilities(probabilities)
        numbers = tuple(float(value) for value in values)
        if len(numbers) != len(probs):
            raise ValueError(
                f"quantiles and values must have the same length: "
                f"{len(probs)} != {len(numbers)}"
            )
        if any(not math.isfinite(value) for value in numbers):
            raise ValueError("quantile values must be finite")
        if any(right < left for left, right in zip(numbers, numbers[1:])):
            raise ValueError("quantile values must be non-decreasing")
        if observations < 1:
            raise ValueError("observations must be >= 1")
        return cls(
            quantiles={f"{value:.2f}": number for value, number in zip(probs, numbers)},
            level=probs[-1] - probs[0],
            observations=int(observations),
        )

    @property
    def width(self) -> float:
        keys = sorted(self.quantiles, key=float)
        if len(keys) < 2:
            return 0.0
        return self.quantiles[keys[-1]] - self.quantiles[keys[0]]



class EmpiricalQuantileModel:
    """Distribution-free return quantiles from point-in-time history.

    The model assumes returns are independent enough that a horizon scales with
    ``sqrt(horizon)``. It is deliberately simple: a documented baseline with an
    explicit sample and no normality assumption.
    """

    def __init__(self, quantiles: Sequence[float] = (0.1, 0.5, 0.9)) -> None:
        self.quantiles = _validate_probabilities(quantiles)
        self.returns_: np.ndarray | None = None

    def fit(self, returns: Iterable[float]) -> "EmpiricalQuantileModel":
        values = np.asarray(list(returns), dtype=float)
        values = values[np.isfinite(values)]
        if values.size < 2:
            raise ValueError("at least two finite returns are required")
        self.returns_ = np.sort(values)
        return self

    def predict(self, *, horizon: int = 1) -> QuantileForecast:
        if self.returns_ is None:
            raise RuntimeError("model is not fitted")
        if horizon < 1:
            raise ValueError("horizon must be >= 1")
        scaled = self.returns_ * float(np.sqrt(horizon))
        values = np.quantile(scaled, self.quantiles)
        mapping = {
            f"{probability:.2f}": float(value)
            for probability, value in zip(self.quantiles, values)
        }
        level = float(self.quantiles[-1] - self.quantiles[0])
        return QuantileForecast(
            quantiles=mapping,
            level=level,
            observations=int(self.returns_.size),
        )

    def coverage(
        self, outcomes: Iterable[float], *, horizon: int = 1
    ) -> float:
        forecast = self.predict(horizon=horizon)
        keys = sorted(forecast.quantiles, key=float)
        low = forecast.quantiles[keys[0]]
        high = forecast.quantiles[keys[-1]]
        values = np.asarray(list(outcomes), dtype=float)
        values = values[np.isfinite(values)]
        if values.size == 0:
            raise ValueError("at least one outcome is required")
        return float(np.mean((values >= low) & (values <= high)))
