"""Shapley-style attribution with a null model for luck (#47).

The heuristic split in :mod:`janus.review.debrief` answers "how much of this
outcome was technical, fundamental, macro, sentiment". It cannot answer the two
questions a review actually needs: *which* candidate deserves the credit when
candidates are correlated, and how much of the result a coin could have
produced. This module answers those:

* ``shapley`` is the exact Shapley value over a coalition game, enumerated over
  all subsets (no sampling), so the same game always yields the same number;
* ``null_model`` destroys the evidence/outcome pairing with seeded permutations
  and reports how much of the observed alignment a pairing that carries no
  information still produces -- that ratio is the luck share, with its interval
  taken from the permutation distribution rather than a normal approximation;
* ``attribute`` combines them into a versioned payload: ``{"payload_version":
  2, "as_of", "shares", "luck": {"point", "lo", "hi", "seed", "draws",
  "alpha"}}``, echoing the parameters that determine the luck band.

Everything is deterministic for a given ``as_of``, parameters and inputs: the
same call produces byte-identical JSON. Candidates are treated as independent for
the luck estimate, and the Shapley value is exact for the game it is given --
the approximation error is in the game, not in the arithmetic, and is stated in
``docs/ANALYSIS.md``.
"""

from __future__ import annotations

import math
import random
from dataclasses import dataclass
from datetime import datetime
from typing import Callable, Iterable, Mapping, Optional, Sequence

from ..analysis.feature_store import _normalize_as_of


class AttributionError(ValueError):
    """Attribution cannot be computed without inventing a number."""


def _validate_parameters(*, seed: int, draws: int, alpha: float) -> None:
    """Reject parameter values that cannot be echoed in the v2 payload."""

    if isinstance(seed, bool) or not isinstance(seed, int):
        raise AttributionError("seed must be an integer")
    if isinstance(draws, bool) or not isinstance(draws, int) or draws <= 0:
        raise AttributionError("draws must be a positive integer")
    if (
        isinstance(alpha, bool)
        or not isinstance(alpha, (int, float))
        or not math.isfinite(float(alpha))
        or not 0.0 < float(alpha) < 1.0
    ):
        raise AttributionError("alpha must be a finite number strictly between 0 and 1")


@dataclass(frozen=True)
class Observation:
    """One settled prediction: what each candidate contributed, and what happened."""

    contributions: Mapping[str, float]
    outcome: float


def _coalition_signal(
    observations: Sequence[Observation],
    names: Iterable[str],
) -> list[float]:
    """Per-observation evidence signal of one coalition.

    The coalition arrives as a ``frozenset``, whose string iteration order
    depends on ``PYTHONHASHSEED``; sorting makes the term order (and therefore
    the last bits of the sum) the same in every process.
    """

    ordered = tuple(sorted(names))
    return [
        math.fsum(float(observation.contributions.get(name, 0.0)) for name in ordered)
        for observation in observations
    ]


def _squared_correlation(signal: Sequence[float], outcome: Sequence[float]) -> float:
    """Share of outcome variance the signal explains, in [0, 1].

    A permutation that destroys the pairing makes this collapse to the sampling
    floor, which is what the null model measures. Zero variance on either side
    explains nothing. The quotient is clamped: a perfectly linear corpus lands
    on ``1.0000000000000002`` in floating point, and refusing the strongest
    possible evidence as "outside [0, 1]" would be an artefact of rounding.
    """

    count = len(signal)
    if count < 2:
        raise AttributionError("at least two observations are needed to explain variance")
    mean_signal = math.fsum(signal) / count
    mean_outcome = math.fsum(outcome) / count
    covariance = math.fsum(
        (left - mean_signal) * (right - mean_outcome)
        for left, right in zip(signal, outcome)
    )
    variance_signal = math.fsum((left - mean_signal) ** 2 for left in signal)
    variance_outcome = math.fsum((right - mean_outcome) ** 2 for right in outcome)
    if variance_signal == 0.0 or variance_outcome == 0.0:
        return 0.0
    explained = (covariance * covariance) / (variance_signal * variance_outcome)
    return min(1.0, max(0.0, explained))


def shapley(
    candidates: Sequence[str],
    worth: Callable[[frozenset[str]], float],
) -> dict[str, float]:
    """Exact Shapley values for ``candidates`` over ``worth``.

    The coalition game is enumerated over every subset, so the result is exact
    (up to floating-point summation) and independent of the order the
    candidates are supplied in.
    """

    names = list(candidates)
    if len(names) != len(set(names)):
        raise AttributionError("candidates must be unique")
    count = len(names)
    values = {name: 0.0 for name in names}
    if count == 0:
        return values

    factorial = math.factorial
    for index, name in enumerate(names):
        others = [other for position, other in enumerate(names) if position != index]
        for mask in range(1 << len(others)):
            coalition = frozenset(
                other for bit, other in enumerate(others) if mask & (1 << bit)
            )
            weight = (
                factorial(len(coalition)) * factorial(count - len(coalition) - 1)
            ) / factorial(count)
            marginal = worth(coalition | {name}) - worth(coalition)
            values[name] += weight * marginal
    return values


def null_model(
    *,
    observed: float,
    draws: Sequence[float],
    alpha: float = 0.05,
) -> dict[str, float]:
    """Turn the permutation distribution into the luck share and its band.

    ``observed`` and ``draws`` are explained-variance shares in ``[0, 1]``.
    The luck point is ``1 - observed`` (the part of the outcome the evidence
    does not explain). The band is the spread of the permutation null -- how
    much explanation a pairing carrying no information still reaches -- applied
    symmetrically and clipped to ``[0, 1]``. A pure-noise fixture therefore
    lands at ``1.0`` with its upper bound pinned there, which is the honest
    statement "chance can explain the whole observed alignment".
    """

    if not draws:
        raise AttributionError("null model needs at least one draw")
    if not 0.0 < alpha < 1.0:
        raise AttributionError("alpha must lie strictly between 0 and 1")
    if not 0.0 <= observed <= 1.0:
        raise AttributionError("observed explained share must lie in [0, 1]")

    ordered = sorted(draws)

    def _quantile(fraction: float) -> float:
        position = min(len(ordered) - 1, max(0, round(fraction * (len(ordered) - 1))))
        return ordered[position]

    band = max(0.0, _quantile(1.0 - alpha / 2.0) - _quantile(alpha / 2.0))
    point = min(1.0, max(0.0, 1.0 - observed))
    return {
        "point": point,
        "lo": min(1.0, max(0.0, point - band)),
        "hi": min(1.0, max(0.0, point + band)),
    }


def _permutation_draws(
    observations: Sequence[Observation],
    names: Sequence[str],
    *,
    draws: int,
    seed: int,
) -> list[float]:
    """Explained-variance shares of pairings that carry no information."""

    if draws <= 0:
        raise AttributionError("draws must be a positive integer")
    outcome = [float(observation.outcome) for observation in observations]
    signal = _coalition_signal(observations, names)
    # Canonical order first, so the same corpus supplied in any order still
    # draws the same permutations and therefore the same interval.
    ordered = sorted(zip(signal, outcome))
    canonical_signal = [pair[0] for pair in ordered]
    canonical_outcome = [pair[1] for pair in ordered]
    generator = random.Random(seed)  # noqa: S311  # seeded PRNG for a deterministic permutation test
    result: list[float] = []
    for _ in range(draws):
        shuffled = list(canonical_outcome)
        generator.shuffle(shuffled)
        result.append(_squared_correlation(canonical_signal, shuffled))
    return result


def attribute(
    *,
    as_of: datetime,
    observations: Sequence[Observation],
    candidates: Optional[Sequence[str]] = None,
    draws: int = 200,
    seed: int = 0,
    alpha: float = 0.05,
) -> dict[str, object]:
    """Attribute a set of settled observations at ``as_of``.

    Returns exactly ``{"payload_version": 2, "as_of", "shares", "luck":
    {"point", "lo", "hi", "seed", "draws", "alpha"}}``. The parameters are
    validated and echoed so a saved report can be replayed from its own bytes.
    Two candidates are required: with one candidate there is nothing to
    compare, and a candidate that never appears cannot be attributed.
    """

    _validate_parameters(seed=seed, draws=draws, alpha=alpha)

    try:
        clock = _normalize_as_of(as_of)
    except ValueError as exc:
        raise AttributionError("as_of must be timezone-aware") from exc

    if not observations:
        raise AttributionError("no observations to attribute")
    for index, observation in enumerate(observations):
        if not observation.contributions:
            raise AttributionError(f"observation {index} has no candidate contributions")
        for name, value in observation.contributions.items():
            if not math.isfinite(float(value)):
                raise AttributionError(
                    f"candidate {name} has a non-finite contribution at observation {index}"
                )

    if candidates is None:
        names = sorted(
            {name for observation in observations for name in observation.contributions}
        )
    else:
        names = list(candidates)
    if len(set(names)) != len(names):
        raise AttributionError("candidates must be unique")

    for name in names:
        if not any(name in observation.contributions for observation in observations):
            raise AttributionError(f"candidate {name} has zero observations")

    if len(names) < 2:
        raise AttributionError(
            "attribution needs at least two candidates; "
            f"got {names[0] if names else 'none'}"
        )

    # Canonical order before any arithmetic: floating-point sums are
    # order-dependent in the last digits, so a corpus supplied in a different
    # order would otherwise report a different split for the same evidence.
    observations = sorted(
        observations,
        key=lambda observation: (
            float(observation.outcome),
            tuple(
                sorted(
                    (name, float(value))
                    for name, value in observation.contributions.items()
                )
            ),
        ),
    )

    values = shapley(
        names,
        lambda coalition: _squared_correlation(
            _coalition_signal(observations, coalition),
            [float(observation.outcome) for observation in observations],
        ),
    )
    total = sum(values.values())
    if total <= 0.0:
        total = sum(abs(value) for value in values.values())
    if total == 0.0:
        raise AttributionError(
            "every candidate's Shapley value is zero; refusing to report a zero-filled split"
        )
    shares = {name: values[name] / total for name in names}

    observed = _squared_correlation(
        _coalition_signal(observations, names),
        [float(observation.outcome) for observation in observations],
    )
    draws_values = _permutation_draws(observations, names, draws=draws, seed=seed)
    luck = null_model(observed=observed, draws=draws_values, alpha=alpha)

    return {
        "payload_version": 2,
        "as_of": clock,
        "shares": shares,
        "luck": {**luck, "seed": seed, "draws": draws, "alpha": alpha},
    }
