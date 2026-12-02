from __future__ import annotations

from datetime import datetime, timezone

import numpy as np
import pytest

from janus.forecast.quantiles import EmpiricalQuantileModel
from janus.forecast.scenario_paths import simulate_paths
from janus.forecast.scenarios import generate_scenario_tree

AS_OF = datetime(2026, 1, 5, tzinfo=timezone.utc)


def _pair(rows: int = 400) -> dict[str, np.ndarray]:
    rng = np.random.default_rng(0)
    a = rng.normal(0.0, 0.01, rows)
    b = 2.0 * a + rng.normal(0.0, 0.002, rows)
    return {"a": a, "b": b}


def test_same_seed_replays_and_keys_are_the_shared_forecast() -> None:
    returns = _pair()
    first = simulate_paths(returns, as_of=AS_OF, horizon_days=5, seed=7)
    second = simulate_paths(returns, as_of=AS_OF, horizon_days=5, seed=7)
    for asset in ("a", "b"):
        left = first.quantiles_by_asset[asset]
        right = second.quantiles_by_asset[asset]
        assert list(left.quantiles) == ["0.10", "0.50", "0.90"]
        assert list(left.quantiles.values()) == pytest.approx(list(right.quantiles.values()), abs=1e-12)
        values = [left.quantiles[key] for key in left.quantiles]
        assert values == sorted(values)
        assert left.observations == first.n_paths == 2000
    assert first.as_of == AS_OF
    assert first.correlation["a"]["b"] == pytest.approx(first.correlation["b"]["a"])
    assert 0.0 <= first.direction_probability() <= 1.0


def test_whole_row_resampling_keeps_same_day_correlation() -> None:
    correlated = simulate_paths(_pair(), as_of=AS_OF, horizon_days=5, n_paths=400)
    assert correlated.correlation["a"]["b"] > 0.8

    rng = np.random.default_rng(11)
    independent = {
        "a": rng.normal(0.0, 0.01, 400),
        "b": rng.normal(0.0, 0.01, 400),
    }
    simulated = simulate_paths(independent, as_of=AS_OF, horizon_days=5, n_paths=400)
    assert abs(simulated.correlation["a"]["b"]) < 0.2


def test_single_asset_has_no_fabricated_correlation() -> None:
    returns = {"a": np.linspace(-0.02, 0.02, 100)}
    simulation = simulate_paths(returns, as_of=AS_OF, horizon_days=3, n_paths=200)
    assert simulation.correlation == {}
    assert 0.4 <= simulation.direction_probability() <= 0.6


def test_as_of_must_be_timezone_aware_and_accepts_zulu_strings() -> None:
    returns = _pair(120)
    with pytest.raises(ValueError, match="as_of must be timezone-aware"):
        simulate_paths(returns, as_of=datetime(2026, 1, 5), horizon_days=5)
    parsed = simulate_paths(returns, as_of="2026-01-01T00:00:00Z", horizon_days=5)
    assert parsed.as_of.utcoffset() is not None
    assert parsed.as_of.utcoffset().total_seconds() == 0.0


def test_input_validation_names_the_parameter_and_value() -> None:
    returns = _pair(120)
    with pytest.raises(ValueError, match="at least one asset is required"):
        simulate_paths({}, as_of=AS_OF, horizon_days=5)
    with pytest.raises(ValueError, match="'b' has 119 rows"):
        simulate_paths({"a": returns["a"], "b": returns["b"][:-1]}, as_of=AS_OF, horizon_days=5)
    broken = dict(returns)
    broken["a"] = returns["a"].copy()
    broken["a"][9] = np.inf
    with pytest.raises(ValueError, match="'a' has a non-finite value at index 9"):
        simulate_paths(broken, as_of=AS_OF, horizon_days=5)
    with pytest.raises(ValueError, match="horizon_days must be >= 1, got 0"):
        simulate_paths(returns, as_of=AS_OF, horizon_days=0)
    with pytest.raises(ValueError, match="n_paths must be >= 100, got 99"):
        simulate_paths(returns, as_of=AS_OF, horizon_days=5, n_paths=99)
    with pytest.raises(ValueError, match="block_size must be between 1 and half the sample \\(120 rows\\): got 0"):
        simulate_paths(returns, as_of=AS_OF, horizon_days=5, block_size=0)
    with pytest.raises(ValueError, match="block_size must be between 1 and half the sample \\(120 rows\\): got 61"):
        simulate_paths(returns, as_of=AS_OF, horizon_days=5, block_size=61)


def test_block_size_boundaries_are_inclusive() -> None:
    returns = _pair(120)
    for block_size in (1, 60):
        simulation = simulate_paths(
            returns, as_of=AS_OF, horizon_days=7, n_paths=100, block_size=block_size
        )
        assert simulation.block_size == block_size


def test_direction_probability_feeds_the_scenario_tree() -> None:
    simulation = simulate_paths(_pair(), as_of=AS_OF, horizon_days=5)
    tree = generate_scenario_tree(
        entity_id="ACME",
        horizon="1W",
        as_of=AS_OF,
        direction_probability=simulation.direction_probability(),
    )
    assert sum(branch.probability for branch in tree.branches) == pytest.approx(1.0, abs=1e-6)


def test_median_is_not_systematically_shifted() -> None:
    returns = {"a": np.random.default_rng(2).normal(0.0, 0.01, 300)}
    simulation = simulate_paths(returns, as_of=AS_OF, horizon_days=5, n_paths=1000)
    bootstrap = simulation.quantiles_by_asset["a"].quantiles["0.50"]
    empirical = EmpiricalQuantileModel().fit(returns["a"]).predict(horizon=5).quantiles["0.50"]
    assert abs(bootstrap - empirical) < 0.05


def test_block_bootstrap_widens_the_terminal_range_on_autocorrelated_rows() -> None:
    rng = np.random.default_rng(3)
    rows = 400
    path = np.zeros(rows)
    shocks = rng.normal(0.0, 0.01, rows)
    for index in range(1, rows):
        path[index] = 0.63 * path[index - 1] + shocks[index]
    returns = {"a": path}

    def width(block_size: int) -> float:
        simulation = simulate_paths(
            returns,
            as_of=AS_OF,
            horizon_days=40,
            n_paths=2000,
            block_size=block_size,
            seed=5,
        )
        quantiles = simulation.quantiles_by_asset["a"].quantiles
        return quantiles["0.90"] - quantiles["0.10"]

    iid_rows = width(1)
    contiguous_blocks = width(5)
    # Resampling single rows destroys the AR(1) persistence and shrinks the
    # terminal range; blocks must keep it materially wider.
    assert contiguous_blocks > 1.3 * iid_rows


def test_direction_probability_does_not_depend_on_mapping_order() -> None:
    returns = _pair(200)
    first = simulate_paths({"a": returns["a"], "b": returns["b"]}, as_of=AS_OF, horizon_days=5)
    second = simulate_paths({"b": returns["b"], "a": returns["a"]}, as_of=AS_OF, horizon_days=5)
    assert first.direction_probability() == pytest.approx(second.direction_probability(), abs=1e-12)
    for asset in ("a", "b"):
        assert list(first.quantiles_by_asset[asset].quantiles.values()) == pytest.approx(
            list(second.quantiles_by_asset[asset].quantiles.values()), abs=1e-12
        )
