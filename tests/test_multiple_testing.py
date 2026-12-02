"""Contract tests for multiple-testing control and deflated metrics (#139)."""

from __future__ import annotations

import math
import struct

import pytest

from janus.eval.beliefbench import BenchmarkReport
from janus.eval.multiple_testing import (
    BhResult,
    DeflatedSharpe,
    benjamini_hochberg,
    deflated_sharpe,
    trial_count,
)

# The published Benjamini-Hochberg example: eight hypotheses, q=0.05.
PUBLISHED = [0.001, 0.008, 0.039, 0.041, 0.042, 0.06, 0.074, 0.205]


def _report(*, pack_id: str = "core", version: str = "1") -> BenchmarkReport:
    return BenchmarkReport(
        n=10,
        brier=0.2,
        log_loss=0.5,
        ece=0.05,
        directional_accuracy=0.6,
        citation_coverage=1.0,
        by_horizon={},
        by_tag={},
        pack_id=pack_id,
        version=version,
    )


def _bits(value: float) -> bytes:
    return struct.pack(">d", value)


def test_benjamini_hochberg_matches_the_published_example() -> None:
    """The textbook step-up: reject p_(1)=0.001 and p_(2)=0.008, nothing else.

    ``i*q/m`` is 0.00625, 0.0125, 0.01875, ... so the largest passing rank is
    two; ``adjusted`` is the step-up minimum ``min_{j>=i} m*p_(j)/j``. The
    issue text quoted ``[0, 1, 2, 3]`` for this vector, but that figure is what
    the *four*-element prefix ``[0.001, 0.008, 0.039, 0.041]`` yields (see the
    next test) — on the full eight-element vector ranks three and four miss
    0.01875 and 0.025, and the standard procedure rejects two. A procedure that
    rejected four here would not be Benjamini-Hochberg.
    """

    result = benjamini_hochberg(PUBLISHED, q=0.05)

    assert isinstance(result, BhResult)
    assert result.rejected == [0, 1]
    assert result.adjusted == pytest.approx(
        [0.008, 0.032, 0.0672, 0.0672, 0.0672, 0.08, 0.08457142857142857, 0.205],
        abs=1e-12,
    )
    assert result.threshold == pytest.approx(0.008, abs=1e-12)


def test_the_four_element_prefix_rejects_all_four() -> None:
    """The same vector truncated to four tests rejects ``[0, 1, 2, 3]``.

    Kept as its own fixture so the issue's quoted rejection set is pinned on an
    input where it is arithmetically true (thresholds 0.0125, 0.025, 0.0375,
    0.05; ranks three and four pass at 0.039 and 0.041).
    """

    result = benjamini_hochberg(PUBLISHED[:4], q=0.05)

    assert result.rejected == [0, 1, 2, 3]
    assert result.threshold == pytest.approx(0.041, abs=1e-12)
    assert all(value <= 0.05 + 1e-12 for value in result.adjusted)


def test_adjusted_is_monotone_and_bounded() -> None:
    pvalues = [0.9, 0.02, 0.031, 0.0004, 0.031, 0.5, 0.0001]
    result = benjamini_hochberg(pvalues, q=0.05)

    by_p = sorted(range(len(pvalues)), key=lambda i: (pvalues[i], i))
    ordered = [result.adjusted[i] for i in by_p]
    assert ordered == sorted(ordered)
    assert all(0.0 <= value <= 1.0 for value in result.adjusted)
    # A rank that passes gets a threshold no larger than q.
    for index in result.rejected:
        assert result.adjusted[index] <= 0.05 + 1e-12


def test_all_ones_rejects_nothing_with_a_zero_threshold() -> None:
    result = benjamini_hochberg([1.0, 1.0, 1.0], q=0.05)
    assert result.rejected == []
    assert result.threshold == 0.0
    assert result.adjusted == [1.0, 1.0, 1.0]


def test_all_zeros_rejects_everything() -> None:
    result = benjamini_hochberg([0.0, 0.0, 0.0], q=0.05)
    assert result.rejected == [0, 1, 2]
    assert result.threshold == 0.0
    assert result.adjusted == [0.0, 0.0, 0.0]


def test_ties_are_broken_by_the_original_index() -> None:
    """Equal p-values must keep input order and share the step-up minimum."""

    result = benjamini_hochberg([0.001, 0.001, 0.2], q=0.05)

    assert result.rejected == [0, 1]
    assert result.adjusted == pytest.approx([0.0015, 0.0015, 0.2], abs=1e-12)
    # Reversing the input mirrors the indices; it never reorders the ties.
    mirrored = benjamini_hochberg([0.2, 0.001, 0.001], q=0.05)
    assert mirrored.rejected == [1, 2]


def test_empty_input_is_refused_with_the_fixed_wording() -> None:
    with pytest.raises(ValueError) as caught:
        benjamini_hochberg([], q=0.05)
    assert str(caught.value) == "at least one p-value is required"


@pytest.mark.parametrize(
    ("pvalues", "index"),
    [([0.2, 1.4], 1), ([-0.1, 0.2], 0), ([0.2, math.nan], 1), ([math.inf], 0)],
)
def test_out_of_range_and_nan_p_values_name_the_index(
    pvalues: list[float], index: int
) -> None:
    with pytest.raises(ValueError) as caught:
        benjamini_hochberg(pvalues, q=0.05)
    message = str(caught.value)
    assert f"index {index}" in message
    assert "in [0, 1]" in message


@pytest.mark.parametrize("q", [0.0, 1.0, 1.5, -0.1])
def test_q_outside_the_open_unit_interval_names_the_value(q: float) -> None:
    with pytest.raises(ValueError) as caught:
        benjamini_hochberg([0.01, 0.02], q=q)
    message = str(caught.value)
    assert f"{q}" in message
    assert "(0, 1)" in message


def test_repeated_calls_are_bit_identical() -> None:
    first = benjamini_hochberg(PUBLISHED, q=0.05)
    second = benjamini_hochberg(list(PUBLISHED), q=0.05)
    assert [_bits(v) for v in first.adjusted] == [_bits(v) for v in second.adjusted]
    assert first.rejected == second.rejected
    assert _bits(first.threshold) == _bits(second.threshold)


def _returns(shift: float = 0.0) -> list[float]:
    base = [0.01, -0.004, 0.006, 0.002, -0.001, 0.004, 0.003, -0.002, 0.005, 0.001]
    return [value + shift for value in base]


def test_deflated_sharpe_falls_as_trials_grow() -> None:
    low = deflated_sharpe(_returns(), trials=1)
    mid = deflated_sharpe(_returns(), trials=10)
    high = deflated_sharpe(_returns(), trials=100)

    assert isinstance(low, DeflatedSharpe)
    assert low.sr_deflated == pytest.approx(low.sr, abs=1e-12)
    assert mid.sr_deflated < low.sr_deflated
    assert high.sr_deflated < mid.sr_deflated


def test_deflated_sharpe_trials_one_is_the_identity() -> None:
    result = deflated_sharpe(_returns(), trials=1)
    assert _bits(result.sr_deflated) == _bits(result.sr)


def test_deflated_sharpe_pins_the_absolute_value_at_ten_trials() -> None:
    # Hand-computed from the documented estimators on _returns() at trials=10:
    # sr = 0.5794405019816855, se = 0.3354396814179169,
    # E[max_10] = 1.57459830134575 with the Euler-Mascheroni weights.
    # The other trials assertions are all relative, so EULER_GAMMA=0.75 would
    # move this value to 0.023778422589479598 unnoticed; pinning the absolute
    # value is what makes the constant load-bearing.
    result = deflated_sharpe(_returns(), trials=10)
    assert result.sr_deflated == pytest.approx(0.053100820329922915, abs=1e-12)


def test_deflated_sharpe_reports_a_probability() -> None:
    result = deflated_sharpe(_returns(), trials=10)
    assert 0.0 <= result.p_value <= 1.0
    harder = deflated_sharpe(_returns(), trials=100)
    assert harder.p_value >= result.p_value


def test_deflated_sharpe_benchmark_shifts_the_estimate() -> None:
    plain = deflated_sharpe(_returns(), trials=10)
    above = deflated_sharpe(_returns(), trials=10, benchmark_sr=0.5)
    assert above.sr_deflated == pytest.approx(plain.sr_deflated - 0.5, abs=1e-12)
    assert above.p_value >= plain.p_value


@pytest.mark.parametrize("trials", [0, -1])
def test_deflated_sharpe_refuses_fewer_than_one_trial(trials: int) -> None:
    with pytest.raises(ValueError):
        deflated_sharpe(_returns(), trials=trials)


def test_deflated_sharpe_refuses_a_flat_series() -> None:
    with pytest.raises(ValueError) as caught:
        deflated_sharpe([0.01] * 8, trials=10)
    assert "variance" in str(caught.value)


@pytest.mark.parametrize("length", [0, 1])
def test_deflated_sharpe_needs_two_returns(length: int) -> None:
    with pytest.raises(ValueError) as caught:
        deflated_sharpe([0.01] * length, trials=10)
    assert "at least two" in str(caught.value)


@pytest.mark.parametrize(
    ("value", "index"), [(math.nan, 3), (math.inf, 0), (-math.inf, 2)]
)
def test_non_finite_returns_are_refused_not_filtered(value: float, index: int) -> None:
    series = _returns()
    series[index] = value
    with pytest.raises(ValueError) as caught:
        deflated_sharpe(series, trials=10)
    assert f"index {index}" in str(caught.value)


def test_repeated_deflated_calls_are_bit_identical() -> None:
    first = deflated_sharpe(_returns(), trials=25)
    second = deflated_sharpe(list(_returns()), trials=25)
    assert _bits(first.sr) == _bits(second.sr)
    assert _bits(first.sr_deflated) == _bits(second.sr_deflated)
    assert _bits(first.p_value) == _bits(second.p_value)


def test_trial_count_counts_the_reports_it_is_given() -> None:
    a, b = _report(pack_id="core"), _report(pack_id="macro", version="2")
    assert trial_count(a) == 1
    assert trial_count(a, b) == 2


def test_trial_count_counts_a_repeated_report_once() -> None:
    assert trial_count(_report(), _report()) == 1


def test_trial_count_needs_at_least_one_report() -> None:
    with pytest.raises(ValueError) as caught:
        trial_count()
    assert "at least one report" in str(caught.value)
