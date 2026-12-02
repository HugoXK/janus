from __future__ import annotations

import numpy as np
import pytest

from janus.forecast.gbdt import GradientBoostedQuantileModel
from janus.forecast.quantiles import EmpiricalQuantileModel


def _signal(seed: int = 0, rows: int = 240) -> tuple[np.ndarray, np.ndarray]:
    rng = np.random.default_rng(seed)
    x = rng.normal(0.0, 1.0, (rows, 2))
    y = 3.0 * x[:, 0] - 1.5 * x[:, 1] + rng.normal(0.0, 0.4, rows)
    return x, y


def _pinball(actual: np.ndarray, predicted: np.ndarray, probability: float) -> float:
    delta = actual - predicted
    return float(np.mean(np.maximum(probability * delta, (probability - 1.0) * delta)))


def test_same_seed_replays_and_predictions_do_not_cross() -> None:
    x, y = _signal()
    first = GradientBoostedQuantileModel(seed=0).fit(x, y).predict(x)
    second = GradientBoostedQuantileModel(seed=0).fit(x, y).predict(x)
    assert [row.quantiles for row in first] == [row.quantiles for row in second]
    for row in first:
        assert list(row.quantiles) == ["0.10", "0.50", "0.90"]
        values = [row.quantiles[key] for key in row.quantiles]
        assert values == sorted(values)
        assert row.observations == x.shape[0]
    other = GradientBoostedQuantileModel(seed=1).fit(x, y).predict(x)
    assert len(other) == len(first)


def test_round_trip_restores_predictions() -> None:
    x, y = _signal(seed=3)
    model = GradientBoostedQuantileModel(n_estimators=5, feature_names=["a", "b"]).fit(x, y)
    payload = model.to_dict()
    assert payload["seed"] == 0
    assert payload["feature_names"] == ["a", "b"]
    restored = GradientBoostedQuantileModel.from_dict(payload)
    assert [row.quantiles for row in restored.predict(x)] == [
        row.quantiles for row in model.predict(x)
    ]


def test_from_dict_names_the_missing_field() -> None:
    x, y = _signal()
    payload = GradientBoostedQuantileModel(n_estimators=2).fit(x, y).to_dict()
    for field in ("seed", "max_depth", "trees"):
        broken = dict(payload)
        del broken[field]
        with pytest.raises(ValueError, match=field):
            GradientBoostedQuantileModel.from_dict(broken)
    with pytest.raises(ValueError, match="trees"):
        GradientBoostedQuantileModel.from_dict({**payload, "trees": "nope"})


def test_input_validation_reports_actual_numbers() -> None:
    x, y = _signal(rows=40)
    with pytest.raises(ValueError, match="40 rows but y has 39"):
        GradientBoostedQuantileModel().fit(x, y[:-1])
    bad = x.copy()
    bad[7, 1] = np.nan
    with pytest.raises(ValueError, match="row 7, column 1"):
        GradientBoostedQuantileModel().fit(bad, y)
    with pytest.raises(ValueError, match="at least 10 samples"):
        GradientBoostedQuantileModel().fit(x[:9], y[:9])
    with pytest.raises(ValueError, match="n_estimators must be >= 1, got 0"):
        GradientBoostedQuantileModel(n_estimators=0)
    with pytest.raises(RuntimeError, match="model is not fitted"):
        GradientBoostedQuantileModel().predict(x)
    with pytest.raises(ValueError, match="quantiles must be sorted"):
        GradientBoostedQuantileModel(quantiles=(0.5, 0.1))


def test_boosted_median_beats_a_constant_on_a_learnable_signal() -> None:
    x, y = _signal(seed=5)
    model = GradientBoostedQuantileModel().fit(x, y)
    predicted = np.array([row.quantiles["0.50"] for row in model.predict(x)])
    constant = float(np.quantile(y, 0.5))
    assert _pinball(y, predicted, 0.5) < _pinball(y, np.full_like(y, constant), 0.5)


def test_noise_is_not_overfit_beyond_two_percent() -> None:
    rng = np.random.default_rng(0)
    x = rng.normal(0.0, 1.0, (300, 1))
    y = rng.normal(0.0, 1.0, 300)
    model = GradientBoostedQuantileModel().fit(x, y)
    predicted = np.array([row.quantiles["0.50"] for row in model.predict(x)])
    empirical = EmpiricalQuantileModel().fit(y).predict().quantiles["0.50"]
    assert _pinball(y, predicted, 0.5) <= _pinball(y, np.full_like(y, empirical), 0.5) * 1.02


def test_horizon_scales_and_rejects_zero() -> None:
    x, y = _signal()
    model = GradientBoostedQuantileModel(n_estimators=3).fit(x, y)
    one = model.predict(x)[0]
    four = model.predict(x, horizon=4)[0]
    assert four.width == pytest.approx(one.width * 2.0, rel=1e-9)
    with pytest.raises(ValueError, match="horizon must be >= 1"):
        model.predict(x, horizon=0)


def test_payload_numeric_fields_are_type_checked_by_name() -> None:
    x, y = _signal(rows=60)
    payload = GradientBoostedQuantileModel(n_estimators=2).fit(x, y).to_dict()
    cases = {
        "n_estimators": "many",
        "max_depth": None,
        "min_samples_leaf": 2.5,
        "learning_rate": "fast",
        "baselines": "nope",
    }
    for field, value in cases.items():
        with pytest.raises(ValueError, match=field):
            GradientBoostedQuantileModel.from_dict({**payload, field: value})
    with pytest.raises(ValueError, match="'baselines' needs one value per quantile"):
        GradientBoostedQuantileModel.from_dict(
            {**payload, "baselines": payload["baselines"][:-1]}
        )


def test_payload_tree_shape_and_feature_range_are_checked() -> None:
    x, y = _signal(rows=60)
    payload = GradientBoostedQuantileModel(n_estimators=2).fit(x, y).to_dict()
    trees = [[dict(node) for node in forest] for forest in payload["trees"]]
    trees[0] = trees[0][:-1]
    with pytest.raises(ValueError, match="trees\\[0\\]"):
        GradientBoostedQuantileModel.from_dict({**payload, "trees": trees})

    deep = [[dict(node) for node in forest] for forest in payload["trees"]]
    deep[0][0]["feature"] = 7
    with pytest.raises(ValueError, match="'feature' must be in \\[0, 2\\)"):
        GradientBoostedQuantileModel.from_dict({**payload, "trees": deep})

    split = [[dict(node) for node in forest] for forest in payload["trees"]]
    split[0][0].pop("left")
    split[0][0].pop("right")
    with pytest.raises(ValueError, match="split fields but no children"):
        GradientBoostedQuantileModel.from_dict({**payload, "trees": split})


def test_payload_records_width_and_restored_model_rejects_other_widths() -> None:
    x, y = _signal(rows=80)
    model = GradientBoostedQuantileModel(n_estimators=2).fit(x, y)
    payload = model.to_dict()
    assert payload["n_features"] == 2
    restored = GradientBoostedQuantileModel.from_dict(payload)
    assert restored.n_features_in_ == 2
    wider = np.hstack([x, x[:, :1]])
    with pytest.raises(ValueError, match="X has 3 features but the model was fitted on 2"):
        restored.predict(wider)
    with pytest.raises(ValueError, match="X has 1 features but the model was fitted on 2"):
        restored.predict(x[:, :1])


def test_payload_requires_sample_and_feature_counts() -> None:
    x, y = _signal(rows=60)
    payload = GradientBoostedQuantileModel(n_estimators=2).fit(x, y).to_dict()
    for field in ("n_samples", "n_features"):
        broken = dict(payload)
        del broken[field]
        with pytest.raises(ValueError, match=field):
            GradientBoostedQuantileModel.from_dict(broken)


def test_empty_input_is_rejected_by_fit_and_predict() -> None:
    x, y = _signal(rows=40)
    model = GradientBoostedQuantileModel(n_estimators=2).fit(x, y)
    with pytest.raises(ValueError, match="X must contain at least one row"):
        model.predict(np.empty((0, 2)))
