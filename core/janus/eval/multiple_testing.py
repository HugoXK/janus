"""Multiple-testing control and trial-aware metrics for evaluation (#139).

Running ten baselines and publishing the best one is a selection, not a
finding: the "best" of ten noisy estimates is biased upward even when every
baseline is worthless. This module adds the two floors a research claim needs
before it can be called significant:

- :func:`benjamini_hochberg` — Benjamini-Hochberg false-discovery-rate control
  over a caller-supplied p-value vector, returning the rejected indices, the
  step-up adjusted p-values, and the largest rejected p-value.
- :func:`deflated_sharpe` — a Sharpe ratio discounted by the number of trials
  and by the estimation error of the ratio itself, so a strategy found after a
  hundred attempts has to clear a higher bar than the first one tried.
- :func:`trial_count` — the number of independent trials a caller actually
  ran, taken from the reports it passes rather than guessed.

Determinism: every function is pure and single-threaded. The same input yields
bit-identical output on every platform (no randomness, no hashing, no
floating-point reductions whose order depends on a container's iteration
order). :func:`trial_count` deduplicates by the report's serialised content,
so a duplicate object cannot inflate the trial count.

Non-finite input is an error, not a filtered value. This is deliberately the
opposite of ``janus.forecast.quantiles`` (``EmpiricalQuantileModel.fit`` drops
non-finite returns before fitting): a quantile can still be estimated from the
finite remainder, but a Sharpe ratio or a p-value computed after silently
dropping a return is a different statistic from the one claimed, and the
caller would never learn that the sample changed.

Not in scope: bootstrap or permutation tests, graphical output, any SciPy
dependency, and any change to ``run_baselines``' report shape. These are pure
functions the baseline report can call.

Research tooling only: this module makes no claim about future returns and has
no execution path.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from statistics import NormalDist
from typing import Any, Iterable, Sequence

from .beliefbench import BenchmarkReport

#: Euler-Mascheroni constant in the Gumbel (extreme-value) weights of the
#: expected-maximum approximation; used only by ``_expected_max_z``.
EULER_GAMMA = 0.5772156649015329


@dataclass(frozen=True)
class BhResult:
    """Benjamini-Hochberg result over one family of hypotheses.

    ``rejected`` lists the rejected hypotheses by their index in the caller's
    input, ascending. ``adjusted[i]`` is the step-up adjusted p-value for
    ``pvalues[i]``; it is monotone non-decreasing when the inputs are ordered by
    p-value and is never above 1.0. ``threshold`` is the largest p-value among
    the rejected hypotheses, or ``0.0`` when nothing was rejected, so a caller
    can report the cut the family actually passed rather than the nominal q.
    """

    rejected: list[int]
    adjusted: list[float]
    threshold: float


@dataclass(frozen=True)
class DeflatedSharpe:
    """A Sharpe ratio and the trial-aware version of it.

    ``sr`` is the sample Sharpe ratio (mean over sample standard deviation, not
    annualised). ``sr_deflated`` subtracts the benchmark and the expected best
    Sharpe a worthless strategy would show after ``trials`` attempts.
    ``p_value`` is the one-sided probability of seeing at least this deflated
    ratio under the no-skill null, in ``[0, 1]``.
    """

    sr: float
    sr_deflated: float
    p_value: float


def _validate_q(q: float) -> float:
    try:
        value = float(q)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"q must be a number in (0, 1), got {q!r}") from exc
    if not 0.0 < value < 1.0:
        raise ValueError(f"q must be strictly between 0 and 1, i.e. in (0, 1), got {q!r}")
    return value


def _validate_pvalues(pvalues: Iterable[float]) -> list[float]:
    values: list[float] = []
    for index, raw in enumerate(pvalues):
        try:
            value = float(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"p-value at index {index} must be a number, got {raw!r}"
            ) from exc
        # ``nan`` fails both comparisons, so this also refuses NaN.
        if math.isnan(value) or not 0.0 <= value <= 1.0:
            raise ValueError(
                f"p-value at index {index} must be in [0, 1], got {value!r}"
            )
        values.append(value)
    if not values:
        raise ValueError("at least one p-value is required")
    return values


def benjamini_hochberg(
    pvalues: Sequence[float],
    *,
    q: float = 0.05,
) -> BhResult:
    """Benjamini-Hochberg step-up FDR control.

    Sorts by p-value (ties broken by the original index, ascending), computes
    the step-up adjusted p-value ``min_{j >= i} m * p_(j) / j`` clamped to 1.0,
    and rejects every hypothesis whose adjusted p-value is at most ``q``.

    A p-value vector whose family is larger than the family actually tested
    over-controls (it rejects less than it could); a smaller one under-controls.
    The caller owns that choice — this function never trims the family or drops
    a hypothesis it considers uninteresting.
    """

    values = _validate_pvalues(pvalues)
    level = _validate_q(q)
    count = len(values)

    order = sorted(range(count), key=lambda index: (values[index], index))
    adjusted = [0.0] * count
    running = 1.0
    for rank in range(count - 1, -1, -1):
        index = order[rank]
        running = min(running, values[index] * count / (rank + 1))
        # running <= 1.0 holds by construction: it starts at 1.0 and the
        # recurrence above only lowers it, so the clamp is unreachable.
        adjusted[index] = running

    rejected = [index for index in range(count) if adjusted[index] <= level]
    threshold = max((values[index] for index in rejected), default=0.0)
    return BhResult(rejected=rejected, adjusted=adjusted, threshold=threshold)


def _validate_returns(returns: Iterable[float]) -> list[float]:
    values: list[float] = []
    for index, raw in enumerate(returns):
        try:
            value = float(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"return at index {index} must be a number, got {raw!r}"
            ) from exc
        if not math.isfinite(value):
            raise ValueError(
                f"return at index {index} must be finite, got {value!r}; "
                "the series is refused rather than filtered"
            )
        values.append(value)
    if len(values) < 2:
        raise ValueError(
            f"deflated_sharpe needs at least two returns, got {len(values)}"
        )
    return values


def _validate_trials(trials: int) -> int:
    if isinstance(trials, bool) or not isinstance(trials, int):
        raise ValueError(f"trials must be an integer >= 1, got {trials!r}")
    if trials < 1:
        raise ValueError(f"trials must be >= 1, got {trials!r}")
    return trials


def _norm_cdf(value: float) -> float:
    return NormalDist().cdf(value)


def _norm_ppf(probability: float) -> float:
    """Inverse standard-normal CDF from the standard library.

    scipy is not a dependency and this module does not need one: ``statistics``
    ships the inverse CDF, which is deterministic and branch-only, and the
    expected-maximum formula only needs a few decimals.
    """

    if not 0.0 < probability < 1.0:
        raise ValueError(f"probability must be in (0, 1), got {probability!r}")
    return NormalDist().inv_cdf(probability)


def _expected_max_z(trials: int) -> float:
    """Expected maximum of ``trials`` independent standard normals.

    ``(1 - gamma) * z(1 - 1/N) + gamma * z(1 - 1/(N*e))`` — the standard
    extreme-value approximation used for deflated Sharpe ratios. For a single
    trial the expected maximum is zero by definition, which is what makes
    ``trials=1`` the identity.
    """

    if trials == 1:
        return 0.0
    left = _norm_ppf(1.0 - 1.0 / trials)
    right = _norm_ppf(1.0 - 1.0 / (trials * math.e))
    return (1.0 - EULER_GAMMA) * left + EULER_GAMMA * right


def _sample_moments(values: Sequence[float]) -> tuple[float, float, float, float]:
    count = len(values)
    mean = math.fsum(values) / count
    centred = [value - mean for value in values]
    variance = math.fsum(delta * delta for delta in centred) / (count - 1)
    if variance == 0.0:
        raise ValueError(
            "returns have zero variance; a Sharpe ratio is undefined"
        )
    deviation = math.sqrt(variance)
    m2 = math.fsum(delta * delta for delta in centred) / count
    m3 = math.fsum(delta**3 for delta in centred) / count
    m4 = math.fsum(delta**4 for delta in centred) / count
    skew = m3 / (m2**1.5)
    kurtosis = m4 / (m2 * m2)
    return mean, deviation, skew, kurtosis


def deflated_sharpe(
    returns: Sequence[float],
    *,
    trials: int,
    benchmark_sr: float = 0.0,
) -> DeflatedSharpe:
    """Sharpe ratio discounted by the number of trials and estimation error.

    ``sr`` is the sample mean over the sample standard deviation (``ddof=1``,
    not annualised). The deflated value is

    ``sr - benchmark_sr - E[max_N] * sqrt(var_sr)``

    with ``var_sr = (1 - skew*sr + (kurtosis - 1)/4 * sr**2) / (n - 1)`` and
    ``E[max_N]`` the expected best Sharpe a worthless strategy shows after
    ``trials`` attempts (Bailey & Lopez de Prado). With ``trials=1`` the
    expectation is zero and the deflated value is exactly ``sr - benchmark_sr``.

    ``p_value`` is the one-sided no-skill probability
    ``1 - Phi(sr_deflated / sqrt(var_sr))``, so more trials and a higher
    benchmark both make the claim harder to support. A flat series, fewer than
    two returns, a non-finite return, or ``trials < 1`` raise ``ValueError``:
    every rejected input is named, and nothing is dropped silently.
    """

    values = _validate_returns(returns)
    count = _validate_trials(trials)
    try:
        benchmark = float(benchmark_sr)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"benchmark_sr must be a number, got {benchmark_sr!r}"
        ) from exc
    if not math.isfinite(benchmark):
        raise ValueError(f"benchmark_sr must be finite, got {benchmark_sr!r}")

    mean, deviation, skew, kurtosis = _sample_moments(values)
    sr = mean / deviation

    standard_error_squared = (
        1.0
        - skew * sr
        + (kurtosis - 1.0) / 4.0 * sr * sr
    ) / (len(values) - 1)
    if not math.isfinite(standard_error_squared) or standard_error_squared <= 0.0:
        raise ValueError(
            "deflated_sharpe cannot estimate the standard error from these "
            "returns; the sample is too small or too degenerate"
        )
    standard_error = math.sqrt(standard_error_squared)

    if count == 1:
        deflated = sr - benchmark
    else:
        deflated = sr - benchmark - _expected_max_z(count) * standard_error
    probability = 1.0 - _norm_cdf(deflated / standard_error)
    return DeflatedSharpe(
        sr=sr,
        sr_deflated=deflated,
        p_value=min(max(probability, 0.0), 1.0),
    )


def _report_key(report: BenchmarkReport) -> str:
    payload: Any = report.to_dict()
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)


def trial_count(*reports: BenchmarkReport) -> int:
    """Count the independent trials the caller actually ran.

    Each report is one strategy measured on one pack/version/split, so one
    report is one trial. Two reports with the same serialised content are the
    same trial submitted twice and are counted once: inflating ``trials``
    inflates the deflation and would let a caller manufacture significance by
    passing duplicates. No reports at all is an error — a search with zero
    trials cannot be deflated, and guessing one would hide that.
    """

    if not reports:
        raise ValueError("at least one report is required")
    seen: set[str] = set()
    for report in reports:
        if not isinstance(report, BenchmarkReport):
            raise TypeError(
                f"trial_count expects BenchmarkReport, got {type(report).__name__}"
            )
        seen.add(_report_key(report))
    return len(seen)
