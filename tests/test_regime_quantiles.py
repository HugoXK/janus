from __future__ import annotations

import numpy as np
import pytest

from janus.forecast.regime_quantiles import (
    RegimeConditionedQuantiles,
    forward_state_probabilities,
)

STATES = ("high-vol", "range", "risk-off", "risk-on")
PRIOR = {state: 0.25 for state in STATES}


def _transition(self_bias: float = 0.7) -> dict[str, dict[str, float]]:
    other = (1.0 - self_bias) / (len(STATES) - 1)
    return {
        source: {
            target: self_bias if source == target else other for target in STATES
        }
        for source in STATES
    }


def _labels(length: int = 60) -> list[str]:
    return [STATES[index % len(STATES)] for index in range(length)]


def test_forward_filter_is_causal_at_every_prefix() -> None:
    labels = _labels()
    full = forward_state_probabilities(labels, prior=PRIOR, transition=_transition())
    truncated = forward_state_probabilities(labels[:30], prior=PRIOR, transition=_transition())
    for index in range(30):
        for state in STATES:
            assert full[index][state] == pytest.approx(truncated[index][state], abs=1e-12)

    hostile = labels[:30] + [STATES[(index + 2) % 4] for index in range(30)]
    rewritten = forward_state_probabilities(hostile, prior=PRIOR, transition=_transition())
    for index in range(30):
        assert rewritten[index] == full[index]


def test_each_step_is_a_distribution() -> None:
    steps = forward_state_probabilities(_labels(), prior=PRIOR, transition=_transition())
    assert len(steps) == 60
    for step in steps:
        assert sorted(step) == sorted(STATES)
        assert all(value >= 0.0 for value in step.values())
        assert sum(step.values()) == pytest.approx(1.0, abs=1e-9)


def test_forward_filter_validates_inputs_by_name() -> None:
    with pytest.raises(ValueError, match="unknown regime label at position 2: 'bull'"):
        forward_state_probabilities(["range", "range", "bull"], prior=PRIOR, transition=_transition())
    rows = _transition()
    del rows["range"]
    with pytest.raises(ValueError, match="missing \\['range'\\]"):
        forward_state_probabilities(["range"], prior=PRIOR, transition=rows)
    prior = dict(PRIOR)
    del prior["range"]
    with pytest.raises(ValueError, match="unknown \\['range'\\]"):
        forward_state_probabilities(["range"], prior=prior, transition=_transition())
    transition = _transition()
    transition["range"]["risk-on"] = 0.5
    with pytest.raises(ValueError, match="transition row 'range' must sum to 1, got 1.4"):
        forward_state_probabilities(["range"], prior=PRIOR, transition=transition)
    with pytest.raises(ValueError, match="labels must not be empty"):
        forward_state_probabilities([], prior=PRIOR, transition=_transition())


def _weights(regimes: list[str]) -> list[dict[str, float]]:
    return [{regime: float(regime == chosen) for regime in set(regimes)} for chosen in regimes]


def test_fit_validates_lengths_and_rows() -> None:
    model = RegimeConditionedQuantiles()
    with pytest.raises(ValueError, match="has 10 values but state_weights has 9 rows"):
        model.fit([0.0] * 10, _weights(["risk-on"] * 9))
    bad = _weights(["risk-on"] * 3)
    bad[1]["risk-on"] = float("nan")
    with pytest.raises(ValueError, match="state_weights row 1 must be finite"):
        model.fit([0.0, 0.0, 0.0], bad)
    skewed = _weights(["risk-on"] * 3)
    skewed[0]["risk-on"] = 2.0
    with pytest.raises(ValueError, match="state_weights row 0 must sum to 1, got 2.0"):
        model.fit([0.0, 0.0, 0.0], skewed)


def test_small_regime_falls_back_to_the_pooled_sample() -> None:
    weights = _weights(["risk-off"] * 4 + ["risk-on"] * 6)
    model = RegimeConditionedQuantiles(min_observations=5).fit(
        list(np.linspace(-0.05, 0.05, 10)), weights
    )
    sparse = model.predict(regime="risk-off")
    assert sparse.pooled is True
    assert sparse.regime == "risk-off"
    assert sparse.observations == 4

    rich = RegimeConditionedQuantiles(min_observations=20).fit(
        list(np.linspace(-0.05, 0.05, 10)), weights
    )
    assert rich.predict(regime="risk-on").pooled is True
    enough = RegimeConditionedQuantiles(min_observations=6).fit(
        list(np.linspace(-0.05, 0.05, 10)), weights
    )
    assert enough.predict(regime="risk-on").pooled is False


def test_risk_off_lower_bound_sits_below_the_pooled_lower_bound() -> None:
    down = np.linspace(-0.10, -0.02, 20)
    up = np.linspace(0.02, 0.10, 20)
    values = np.concatenate([down, up])
    model = RegimeConditionedQuantiles(min_observations=20).fit(
        list(values), _weights(["risk-off"] * 20 + ["risk-on"] * 20)
    )
    conditional = model.predict(regime="risk-off").quantiles.quantiles["0.10"]
    pooled = float(np.quantile(values, 0.1))
    assert conditional < pooled - 1e-12


def test_predictions_replay_and_scale_with_horizon() -> None:
    rng = np.random.default_rng(3)
    values = rng.normal(0.0, 0.02, 60)
    regimes = ["risk-on", "risk-off"] * 30
    model = RegimeConditionedQuantiles(min_observations=5).fit(list(values), _weights(regimes))
    first = model.predict(regime="risk-on", horizon=4)
    second = model.predict(regime="risk-on", horizon=4)
    assert first.quantiles.quantiles == second.quantiles.quantiles
    assert first.quantiles.width == pytest.approx(
        model.predict(regime="risk-on").quantiles.width * 2.0, rel=1e-9
    )


def test_predict_rejects_bad_requests() -> None:
    with pytest.raises(RuntimeError, match="model is not fitted"):
        RegimeConditionedQuantiles().predict(regime="risk-on")
    model = RegimeConditionedQuantiles(min_observations=2).fit(
        [0.01, -0.01, 0.02], _weights(["risk-on"] * 3)
    )
    with pytest.raises(ValueError, match="horizon must be >= 1"):
        model.predict(regime="risk-on", horizon=0)
    with pytest.raises(ValueError, match="unknown regime: 'bull'"):
        model.predict(regime="bull")


def test_zero_weight_rows_do_not_stretch_regime_quantiles() -> None:
    off = np.linspace(-0.10, -0.02, 20)
    on = np.linspace(0.02, 0.10, 20)
    returns = list(off) + list(on)
    weights = [{"off": 1.0, "on": 0.0}] * 20 + [{"off": 0.0, "on": 1.0}] * 20
    model = RegimeConditionedQuantiles(quantiles=(0.01, 0.99), min_observations=1)
    model.fit(returns, weights)

    risk_off = model.predict(regime="off", horizon=1)
    assert risk_off.pooled is False
    for tail, value in risk_off.quantiles.quantiles.items():
        assert -0.10 - 1e-12 <= value <= -0.02 + 1e-12, (tail, value)

    risk_on = model.predict(regime="on", horizon=1)
    for tail, value in risk_on.quantiles.quantiles.items():
        assert 0.02 - 1e-12 <= value <= 0.10 + 1e-12, (tail, value)


def test_min_observations_must_be_a_whole_number() -> None:
    with pytest.raises(ValueError, match="min_observations must be a whole number, got 20.9"):
        RegimeConditionedQuantiles(min_observations=20.9)


def test_tiny_regime_reports_the_same_observations_in_and_out() -> None:
    returns = [0.01, -0.01, 0.02, -0.02]
    weights = [{"off": 0.1, "on": 0.9}] * 4
    model = RegimeConditionedQuantiles(min_observations=20).fit(returns, weights)
    forecast = model.predict(regime="off", horizon=1)
    assert forecast.pooled is True
    assert forecast.observations == forecast.quantiles.observations == 1
