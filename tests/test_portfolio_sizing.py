from __future__ import annotations

import inspect
import json

import pytest

from janus.portfolio.sizing import size_position

# Every case below is hand-computable: the whole point of AC1 is that a
# reviewer can reproduce the number with a calculator and no store.


def _size(**overrides):
    params = dict(
        equity=100_000.0,
        probability=0.6,
        price=25.0,
        payoff_ratio=2.0,
        budget_weight=0.2,
        max_weight=0.25,
    )
    params.update(overrides)
    return size_position(**params)


def test_kelly_and_target_weight_are_hand_computable() -> None:
    # kelly = (0.6*2.0 - 0.4) / 2.0 = 0.4
    # target = min(0.25, 0.2, 0.5*0.4) = 0.2
    # shares = floor(0.2 * 100_000 / 25) = 800
    result = _size()
    assert result.kelly == pytest.approx(0.4, abs=1e-12)
    assert result.target_weight == pytest.approx(0.2, abs=1e-12)
    assert result.shares == 800
    assert result.notional == pytest.approx(20_000.0)
    assert result.capacity_capped is False
    assert result.below_min_notional is False


def test_probability_is_echoed_so_the_assumption_is_visible() -> None:
    result = _size(probability=0.35, payoff_ratio=1.5)
    # kelly = (0.35*1.5 - 0.65)/1.5 = -0.0833...
    assert result.probability == pytest.approx(0.35)
    assert result.payoff_ratio == pytest.approx(1.5)
    assert result.kelly < 0


def test_negative_kelly_is_flat_not_short() -> None:
    result = _size(probability=0.3, payoff_ratio=1.0)
    # kelly = (0.3 - 0.7)/1.0 = -0.4
    assert result.target_weight == 0.0
    assert result.shares == 0
    assert result.notional == 0.0


def test_budget_weight_can_be_the_binding_cap() -> None:
    result = _size(budget_weight=0.1, max_weight=0.5)
    assert result.target_weight == pytest.approx(0.1)


def test_max_weight_can_be_the_binding_cap() -> None:
    result = _size(budget_weight=0.5, max_weight=0.05)
    assert result.target_weight == pytest.approx(0.05)


def test_fractional_kelly_scales_the_raw_fraction() -> None:
    full = _size(fractional_kelly=1.0, budget_weight=1.0, max_weight=1.0)
    half = _size(fractional_kelly=0.5, budget_weight=1.0, max_weight=1.0)
    assert full.target_weight == pytest.approx(0.4)
    assert half.target_weight == pytest.approx(0.2)


def test_participation_cap_truncates_and_flags_the_cap() -> None:
    # 0.1 * 50_000 = 5_000 cap -> floor(5_000 / 25) = 200 shares
    result = _size(adv_usd=50_000.0, participation_rate=0.1)
    assert result.capacity_capped is True
    assert result.shares == 200
    assert result.notional == pytest.approx(5_000.0)


def test_participation_cap_above_target_does_not_flag() -> None:
    result = _size(adv_usd=10_000_000.0, participation_rate=0.5)
    assert result.capacity_capped is False
    assert result.shares == 800


def test_min_notional_flattens_a_dust_position() -> None:
    result = _size(min_notional=25_000.0)
    assert result.shares == 0
    assert result.notional == 0.0
    assert result.below_min_notional is True


def test_weights_are_rounded_to_twelve_decimals() -> None:
    result = _size(probability=0.5123456789012345, payoff_ratio=1.7)
    assert result.target_weight == round(result.target_weight, 12)
    assert result.kelly == round(result.kelly, 12)


def test_same_input_twice_produces_byte_identical_dicts() -> None:
    first = json.dumps(_size().to_dict(), sort_keys=True, separators=(",", ":"))
    second = json.dumps(_size().to_dict(), sort_keys=True, separators=(",", ":"))
    assert first == second


def test_to_dict_carries_the_echoed_assumptions() -> None:
    payload = _size().to_dict()
    assert payload["probability"] == pytest.approx(0.6)
    assert payload["payoff_ratio"] == pytest.approx(2.0)
    assert payload["fractional_kelly"] == pytest.approx(0.5)
    assert payload["target_weight"] == pytest.approx(0.2)
    assert payload["shares"] == 800


@pytest.mark.parametrize(
    ("field", "overrides"),
    [
        ("probability", {"probability": 0.0}),
        ("probability", {"probability": 1.0}),
        ("probability", {"probability": 1.2}),
        ("price", {"price": 0.0}),
        ("price", {"price": -1.0}),
        ("payoff_ratio", {"payoff_ratio": 0.0}),
        ("budget_weight", {"budget_weight": -0.1}),
        ("budget_weight", {"budget_weight": 1.1}),
        ("max_weight", {"max_weight": 0.0}),
        ("max_weight", {"max_weight": 1.5}),
        ("equity", {"equity": 0.0}),
        ("fractional_kelly", {"fractional_kelly": -0.1}),
        ("fractional_kelly", {"fractional_kelly": 1.1}),
        ("participation_rate", {"adv_usd": 1e6, "participation_rate": 0.0}),
        ("adv_usd", {"adv_usd": -1.0, "participation_rate": 0.1}),
        ("min_notional", {"min_notional": -1.0}),
    ],
)
def test_invalid_inputs_name_the_field(field: str, overrides: dict) -> None:
    with pytest.raises(ValueError) as excinfo:
        _size(**overrides)
    assert field in str(excinfo.value)


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_non_finite_numbers_are_refused(bad: float) -> None:
    with pytest.raises(ValueError):
        _size(probability=bad)
    with pytest.raises(ValueError):
        _size(price=bad)


def test_sizing_module_does_not_touch_the_store_or_the_clock() -> None:
    import janus.portfolio.sizing as module

    source = inspect.getsource(module)
    assert "JanusStore" not in source
    assert "datetime.now" not in source
    assert "utcnow" not in source
