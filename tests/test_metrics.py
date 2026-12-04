"""Derived metrics reads: latency quantiles and SLO arithmetic (#157).

The counter store is a total, not a sample list; ranking needs samples. Both new
reads are pure in their inputs — no clock, no randomness, no network — and both
refuse absence instead of inventing a number.
"""

from __future__ import annotations

import pytest

from janus import metrics


@pytest.fixture(autouse=True)
def _collecting(monkeypatch):
    monkeypatch.setenv("JANUS_METRICS", "1")
    metrics.reset()
    yield
    metrics.reset()


def test_the_sample_store_keeps_the_newest_and_drops_the_oldest() -> None:
    """AC1: the store is bounded, and the bound drops the oldest first."""

    cap = metrics.MAX_LATENCY_SAMPLES
    for index in range(cap + 3):
        metrics.observe_latency(float(index), stage="forecast")

    samples = metrics.latency_samples(stage="forecast")
    assert len(samples) == cap
    assert samples[0] == 3.0
    assert samples[-1] == float(cap + 2)


def test_the_counter_still_sums_while_the_samples_rank() -> None:
    """The summed counter keeps its meaning; samples are an additional read."""

    metrics.observe_latency(10.0, stage="forecast")
    metrics.observe_latency(20.0, stage="forecast")

    assert metrics.snapshot()[f"{metrics.LATENCY_MS}{{stage=forecast}}"] == 30.0
    assert metrics.latency_samples(stage="forecast") == (10.0, 20.0)


def test_the_quantile_interpolates_deterministically() -> None:
    """AC2: known values, linear interpolation and bit-identical repeats."""

    for sample in (1.0, 2.0, 3.0, 4.0):
        metrics.observe_latency(sample, stage="review")

    assert metrics.percentile(0.5, stage="review") == pytest.approx(2.5, abs=1e-12)
    assert metrics.percentile(0.9, stage="review") == pytest.approx(3.7, abs=1e-12)
    assert metrics.percentile(0.5, stage="review") == metrics.percentile(0.5, stage="review")
    assert metrics.percentile(0.5, stage="review") == metrics.percentile(0.5)


def test_an_empty_sample_set_and_a_bad_probability_are_refused() -> None:
    """AC2 and the failure table: absence and out-of-range values raise by name."""

    with pytest.raises(ValueError, match="no latency samples"):
        metrics.percentile(0.5)
    with pytest.raises(ValueError, match="unknown"):
        metrics.percentile(0.5, stage="unknown")
    with pytest.raises(ValueError, match="p must be strictly between 0 and 1"):
        metrics.percentile(0.0)
    with pytest.raises(ValueError, match="p must be strictly between 0 and 1"):
        metrics.percentile(1.0)


def test_a_negative_duration_is_refused() -> None:
    """Failure table: a negative latency would corrupt both stores."""

    with pytest.raises(ValueError, match="duration_ms must be non-negative"):
        metrics.observe_latency(-1.0, stage="forecast")
    assert metrics.snapshot() == {}
    assert metrics.latency_samples() == ()


def test_the_slo_arithmetic_is_exact_and_refuses_a_zero_denominator() -> None:
    """AC3: exact rates, the met flag, and a typed refusal for size zero."""

    met = metrics.slo(errors=1, total=100, target=0.99)
    assert met.observed == pytest.approx(0.99, abs=1e-12)
    assert met.met is True

    missed = metrics.slo(errors=2, total=100, target=0.99)
    assert missed.observed == pytest.approx(0.98, abs=1e-12)
    assert missed.met is False

    with pytest.raises(ValueError, match="zero denominator"):
        metrics.slo(errors=0, total=0, target=0.99)
    with pytest.raises(ValueError, match="target must be within"):
        metrics.slo(errors=0, total=100, target=0.0)
    with pytest.raises(ValueError, match="target must be within"):
        metrics.slo(errors=0, total=100, target=1.5)
    with pytest.raises(ValueError, match="errors must not exceed total"):
        metrics.slo(errors=3, total=2, target=0.9)


def test_reset_clears_the_counters_and_the_samples() -> None:
    """AC4: ``reset()`` is the only removal path for both stores."""

    metrics.observe_latency(5.0, stage="ingest")
    metrics.increment(metrics.ERRORS, 1, kind="boom")
    assert metrics.snapshot()
    assert metrics.latency_samples()

    metrics.reset()

    assert metrics.snapshot() == {}
    assert metrics.latency_samples() == ()
    with pytest.raises(ValueError):
        metrics.percentile(0.5)
