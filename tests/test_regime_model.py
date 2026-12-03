"""Probabilistic regime model: fixture fit, `as_of`, failures, walk-forward."""

from __future__ import annotations

import hashlib
import math
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import pytest

from janus.analysis.dashboards import build_market_dashboard
from janus.analysis.regime_model import (
    DEFAULT_MIN_OBSERVATIONS,
    DEFAULT_SEED,
    DEFAULT_WINDOW,
    InsufficientRegimeHistory,
    NonFiniteRegimeFeature,
    fit_regime_probabilities,
    walk_forward_regime_probabilities,
)

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "regime" / "prices.csv"

CALM_AS_OF = datetime(2025, 10, 27, tzinfo=timezone.utc)
STRESS_AS_OF = datetime(2026, 2, 24, tzinfo=timezone.utc)


def _frame() -> pd.DataFrame:
    return pd.read_csv(FIXTURE, parse_dates=["date"]).set_index("date")


def _fit(frame: pd.DataFrame, as_of: datetime, **kwargs: object):
    return fit_regime_probabilities(frame, as_of=as_of, **kwargs)


def test_fixture_fit_reports_probabilities_that_sum_to_one() -> None:
    report = _fit(_frame(), STRESS_AS_OF)

    assert report.model == "gaussian-hmm"
    assert report.model_version
    assert report.seed == DEFAULT_SEED
    assert report.window == DEFAULT_WINDOW
    assert report.observations >= DEFAULT_MIN_OBSERVATIONS
    assert report.states == ("calm", "stressed")
    assert set(report.probabilities) == set(report.states)
    assert math.isclose(sum(report.probabilities.values()), 1.0, abs_tol=1e-6)
    assert all(0.0 <= value <= 1.0 for value in report.probabilities.values())
    assert len(report.digest) == 64
    assert bytes.fromhex(report.digest)
    assert report.as_of.startswith("2026-02-24")
    assert report.window_start and report.window_end
    assert report.window_end.startswith("2026-02-24")


def test_probabilities_change_when_the_volatility_regime_changes() -> None:
    calm = _fit(_frame(), CALM_AS_OF)
    stressed = _fit(_frame(), STRESS_AS_OF)

    assert calm.probabilities["stressed"] < 0.2
    assert stressed.probabilities["stressed"] > calm.probabilities["stressed"] + 0.3
    assert max(stressed.probabilities, key=stressed.probabilities.get) == "stressed"


def test_as_of_never_reads_a_future_row() -> None:
    frame = _frame()
    truncated = frame.loc[frame.index <= pd.Timestamp("2025-12-15")]

    full = _fit(frame, datetime(2025, 12, 15, tzinfo=timezone.utc))
    cut = _fit(truncated, datetime(2025, 12, 15, tzinfo=timezone.utc))

    assert full.probabilities == cut.probabilities
    assert full.digest == cut.digest
    assert full.observations == cut.observations
    assert full.window_end == cut.window_end


def test_insufficient_history_is_a_typed_error_with_counts() -> None:
    as_of = datetime(2025, 8, 18, tzinfo=timezone.utc)
    with pytest.raises(InsufficientRegimeHistory) as caught:
        _fit(_frame(), as_of)

    error = caught.value
    assert error.required == DEFAULT_MIN_OBSERVATIONS
    assert error.observed < error.required
    assert str(error.required) in str(error)
    assert str(error.observed) in str(error)
    assert isinstance(error, ValueError)


def test_non_finite_feature_row_is_rejected_before_fitting() -> None:
    frame = _frame().copy()
    frame.loc[frame.index[320], "close"] = float("inf")

    with pytest.raises(NonFiniteRegimeFeature) as caught:
        _fit(frame, STRESS_AS_OF)

    error = caught.value
    assert error.feature in {"volatility", "trend", "breadth"}
    assert error.row
    assert error.feature in str(error)

    frame.loc[frame.index[320], "close"] = float("nan")
    with pytest.raises(NonFiniteRegimeFeature):
        _fit(frame, STRESS_AS_OF)


def test_same_seed_and_as_of_reproduce_probabilities_and_digest() -> None:
    first = _fit(_frame(), STRESS_AS_OF, seed=7)
    second = _fit(_frame(), STRESS_AS_OF, seed=7)

    assert first.probabilities == second.probabilities
    assert first.digest == second.digest
    assert first.to_dict() == second.to_dict()

    digest = hashlib.sha256(first.canonical_json().encode("utf-8")).hexdigest()
    assert digest == first.digest
    assert first.to_dict()["digest"] == first.digest


def test_walk_forward_reports_probabilities_and_fold_stability() -> None:
    folds = [
        datetime(2025, 9, 20, tzinfo=timezone.utc),
        datetime(2025, 10, 27, tzinfo=timezone.utc),
        datetime(2025, 11, 30, tzinfo=timezone.utc),
        datetime(2026, 1, 5, tzinfo=timezone.utc),
        datetime(2026, 2, 24, tzinfo=timezone.utc),
    ]
    report = walk_forward_regime_probabilities(_frame(), fold_as_ofs=folds)

    assert report.model == "gaussian-hmm"
    assert report.window == DEFAULT_WINDOW
    assert report.seed == DEFAULT_SEED
    assert len(report.folds) == len(folds)
    assert report.folds[0].stability is None
    for fold in report.folds:
        assert math.isclose(sum(fold.probabilities.values()), 1.0, abs_tol=1e-6)
        if fold.stability is not None:
            assert 0.0 <= fold.stability <= 1.0
    assert report.stability is not None
    assert 0.0 <= report.stability <= 1.0
    # The fixture changes volatility regime inside the walk-forward spans: the
    # stability number must separate unchanged folds (1.0) from the fold that
    # straddles the change (near 0).
    stabilities = [fold.stability for fold in report.folds if fold.stability is not None]
    assert max(stabilities) >= 0.9
    assert min(stabilities) <= 0.1

    replay = walk_forward_regime_probabilities(_frame(), fold_as_ofs=folds)
    assert replay.digest == report.digest
    assert replay.to_dict() == report.to_dict()


def test_walk_forward_refuses_a_fold_below_the_minimum_row_count() -> None:
    folds = [
        datetime(2025, 8, 18, tzinfo=timezone.utc),
        datetime(2026, 2, 24, tzinfo=timezone.utc),
    ]
    with pytest.raises(InsufficientRegimeHistory) as caught:
        walk_forward_regime_probabilities(_frame(), fold_as_ofs=folds)

    error = caught.value
    assert error.required == DEFAULT_MIN_OBSERVATIONS
    assert error.observed < error.required
    assert error.fold_index == 0


def test_dashboard_contract_carries_regime_probabilities_and_stability() -> None:
    report = _fit(_frame(), STRESS_AS_OF)
    dashboard = build_market_dashboard(
        as_of=STRESS_AS_OF,
        regime="high-vol",
        breadth={"percent_above_ma": 0.3},
        volatility={"volatility": 0.5},
        indices={"SPX": 5000.0},
        features_hash="abc123",
        regime_probabilities=report.probabilities,
        regime_stability=0.75,
        regime_model=report.model_version,
    )

    dumped = dashboard.model_dump()
    assert dumped["regime_probabilities"] == report.probabilities
    assert dumped["regime_stability"] == 0.75
    assert dumped["regime_model"] == report.model_version
    # The existing label stays the contract's default field; probabilities are
    # additive, not a relabel.
    assert dumped["regime"] == "high-vol"

    legacy = build_market_dashboard(
        as_of=STRESS_AS_OF,
        regime="high-vol",
        breadth={},
        volatility={},
        indices={},
        features_hash="abc123",
    )
    assert legacy.regime_probabilities == {}
    assert legacy.regime_stability is None
