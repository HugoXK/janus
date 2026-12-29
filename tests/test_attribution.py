from __future__ import annotations

import json
import os
import random
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from janus.review.attribution import (
    AttributionError,
    Observation,
    attribute,
    null_model,
    shapley,
)

AS_OF = datetime(2026, 2, 24, tzinfo=timezone.utc)


def _noise_fixture(count: int = 60, seed: int = 7) -> list[Observation]:
    generator = random.Random(seed)
    return [
        Observation(
            contributions={
                "technical": generator.gauss(0.0, 1.0),
                "fundamental": generator.gauss(0.0, 1.0),
                "macro": generator.gauss(0.0, 1.0),
            },
            outcome=generator.gauss(0.0, 1.0),
        )
        for _ in range(count)
    ]


def _skill_fixture(count: int = 60, seed: int = 11) -> list[Observation]:
    generator = random.Random(seed)
    observations: list[Observation] = []
    for _ in range(count):
        outcome = generator.gauss(0.0, 1.0)
        observations.append(
            Observation(
                contributions={
                    "technical": 0.8 * outcome + generator.gauss(0.0, 0.1),
                    "fundamental": 0.2 * outcome + generator.gauss(0.0, 0.1),
                    "macro": generator.gauss(0.0, 0.1),
                },
                outcome=outcome,
            )
        )
    return observations


def test_shapley_three_candidates_matches_the_analytic_values() -> None:
    # worth(S) = |S|**2 has Shapley values (2n-1)/3 for symmetric players:
    # the marginal of a player entering a coalition of size k is 2k+1.
    def worth(coalition: frozenset[str]) -> float:
        return float(len(coalition) ** 2)

    values = shapley(["a", "b", "c"], worth)
    assert values == pytest.approx({"a": 3.0, "b": 3.0, "c": 3.0}, abs=1e-12)

    # An asymmetric game checks the weights themselves, not just symmetry.
    def asymmetric(coalition: frozenset[str]) -> float:
        return 10.0 if "a" in coalition else 0.0

    values = shapley(["a", "b", "c"], asymmetric)
    assert values["a"] == pytest.approx(10.0, abs=1e-12)
    assert values["b"] == pytest.approx(0.0, abs=1e-12)
    assert values["c"] == pytest.approx(0.0, abs=1e-12)


def test_shares_sum_to_one_and_are_order_invariant() -> None:
    observations = _skill_fixture()
    forward = attribute(as_of=AS_OF, observations=observations, draws=200, seed=3)
    backward = attribute(
        as_of=AS_OF, observations=list(reversed(observations)), draws=200, seed=3
    )

    assert sum(forward["shares"].values()) == pytest.approx(1.0, abs=1e-9)
    assert json.dumps(forward, sort_keys=True) == json.dumps(backward, sort_keys=True)


def test_pure_noise_is_mostly_luck_with_an_interval_reaching_one() -> None:
    payload = attribute(as_of=AS_OF, observations=_noise_fixture(), draws=200, seed=3)

    luck = payload["luck"]
    assert luck["point"] >= 0.9
    assert luck["lo"] <= luck["point"] <= luck["hi"]
    # The upper bound is pinned at 1.0 by the clip, not by the draws, so the
    # point estimate is the part of this assertion that measures anything.
    assert luck["hi"] == 1.0

    other = attribute(as_of=AS_OF, observations=_noise_fixture(), draws=200, seed=4)
    assert other["luck"]["point"] >= 0.9
    assert other["luck"]["lo"] <= other["luck"]["point"] <= other["luck"]["hi"]


def test_a_perfectly_linear_corpus_is_attributed_not_refused() -> None:
    """One factor explaining everything is the strongest evidence, not an error.

    The ``r²`` of a straight line lands on ``1.0000000000000002`` in floating
    point at this scale, so the ``[0, 1]`` guard in ``null_model`` used to
    refuse the corpus that carries the most signal.
    """

    outcomes = [0.1, 0.2, 0.3, 0.4]
    observations = [
        Observation(
            contributions={"technical": 0.8 * outcome, "fundamental": 0.0},
            outcome=outcome,
        )
        for outcome in outcomes
    ]

    payload = attribute(as_of=AS_OF, observations=observations, draws=50, seed=0)
    assert payload["luck"]["point"] == 0.0
    assert payload["shares"]["technical"] == pytest.approx(1.0, abs=1e-9)
    assert payload["shares"]["fundamental"] == pytest.approx(0.0, abs=1e-9)


_HASH_SEED_SCRIPT = """
import json
from datetime import datetime, timezone

from janus.review.attribution import Observation, attribute

rows = []
for index in range(12):
    outcome = ((index * 37) % 11) / 10 - 0.5
    rows.append(
        Observation(
            contributions={
                "technical": 0.6 * outcome + ((index * 13) % 7) / 100,
                "fundamental": ((index * 29) % 5) / 100,
            },
            outcome=outcome,
        )
    )
payload = attribute(
    as_of=datetime(2026, 2, 24, tzinfo=timezone.utc),
    observations=rows,
    draws=50,
    seed=0,
)
print(json.dumps(payload, sort_keys=True))
"""


def test_the_report_does_not_depend_on_the_process_hash_seed() -> None:
    """A coalition is a ``frozenset``: its string order follows ``PYTHONHASHSEED``.

    Sorting the names inside the coalition sum is what keeps the last bits of
    the report identical across processes, not only across insertion orders.
    """

    outputs = []
    for seed in ("0", "1", "2"):
        env = dict(os.environ, PYTHONHASHSEED=seed)
        completed = subprocess.run(
            [sys.executable, "-c", _HASH_SEED_SCRIPT],
            capture_output=True,
            check=True,
            cwd=Path(__file__).resolve().parent.parent,
            env=env,
            text=True,
        )
        outputs.append(completed.stdout.strip())

    assert outputs[0]
    assert outputs[0] == outputs[1] == outputs[2]


def test_injected_skill_is_mostly_not_luck() -> None:
    payload = attribute(as_of=AS_OF, observations=_skill_fixture(), draws=200, seed=3)

    luck = payload["luck"]
    assert luck["point"] <= 0.2
    assert luck["lo"] <= luck["point"] <= luck["hi"]
    assert payload["shares"]["technical"] > payload["shares"]["macro"]


def test_the_payload_shape_is_exactly_the_documented_v2_keys() -> None:
    payload = attribute(
        as_of=AS_OF,
        observations=_skill_fixture(),
        draws=200,
        seed=3,
        alpha=0.05,
    )

    assert payload["payload_version"] == 2
    assert set(payload) == {"payload_version", "as_of", "shares", "luck"}
    assert payload["as_of"] == "2026-02-24T00:00:00+00:00"
    assert set(payload["luck"]) == {"point", "lo", "hi", "seed", "draws", "alpha"}
    assert payload["luck"]["seed"] == 3
    assert payload["luck"]["draws"] == 200
    assert payload["luck"]["alpha"] == 0.05


@pytest.mark.parametrize(
    ("field", "bad_value"),
    [
        ("seed", True),
        ("seed", 1.5),
        ("seed", "0"),
        ("draws", 0),
        ("draws", -1),
        ("draws", True),
        ("draws", 1.5),
        ("alpha", 0),
        ("alpha", 1),
        ("alpha", float("nan")),
        ("alpha", True),
    ],
)
def test_invalid_parameters_raise_with_the_field_name(
    field: str, bad_value: object
) -> None:
    with pytest.raises(AttributionError, match=field):
        attribute(
            as_of=AS_OF,
            observations=_skill_fixture(),
            **{field: bad_value},
        )


def test_seed_accepts_any_integer() -> None:
    payload = attribute(
        as_of=AS_OF,
        observations=_skill_fixture(),
        draws=10,
        seed=-7,
    )

    assert payload["luck"]["seed"] == -7


def test_attribution_report_passes_parameters_through() -> None:
    from janus.review.debrief import attribution_report

    payload = attribution_report(
        as_of=AS_OF,
        observations=_skill_fixture(),
        draws=50,
        seed=7,
        alpha=0.2,
    )

    assert payload["payload_version"] == 2
    assert payload["luck"]["seed"] == 7
    assert payload["luck"]["draws"] == 50
    assert payload["luck"]["alpha"] == 0.2


def test_a_naive_as_of_is_refused_with_the_field_name() -> None:
    with pytest.raises(AttributionError, match="as_of must be timezone-aware"):
        attribute(as_of=datetime(2026, 2, 24), observations=_skill_fixture())


def test_no_candidates_and_a_zero_row_candidate_raise_with_the_name() -> None:
    with pytest.raises(AttributionError, match="no observations to attribute"):
        attribute(as_of=AS_OF, observations=[])

    with pytest.raises(AttributionError, match="at least two candidates"):
        attribute(
            as_of=AS_OF,
            observations=[
                Observation(contributions={"technical": 1.0}, outcome=1.0),
                Observation(contributions={"technical": -1.0}, outcome=-1.0),
            ],
        )

    observations = _skill_fixture()
    observations.append(
        Observation(
            contributions={"technical": 1.0, "fundamental": 0.0, "macro": 0.0},
            outcome=0.5,
        )
    )
    with pytest.raises(AttributionError, match="candidate ghost has zero observations"):
        attribute(
            as_of=AS_OF,
            observations=observations,
            candidates=["technical", "fundamental", "macro", "ghost"],
        )


def test_null_model_refuses_a_degenerate_input() -> None:
    with pytest.raises(AttributionError, match="at least one draw"):
        null_model(observed=0.5, draws=[])
    with pytest.raises(AttributionError, match="alpha must lie strictly between"):
        null_model(observed=0.5, draws=[0.1], alpha=1.0)
    with pytest.raises(AttributionError, match="observed explained share"):
        null_model(observed=1.5, draws=[0.1])


def test_two_seeded_runs_are_byte_identical() -> None:
    observations = _noise_fixture()
    first = attribute(as_of=AS_OF, observations=observations, draws=200, seed=11)
    second = attribute(as_of=AS_OF, observations=observations, draws=200, seed=11)
    assert json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)
