"""Calibration-weighted forecast combination with a diversity cap (#133).

The module tests pin the inverse-Brier weights and the cap redistribution on a
three-member fixture. The service/CLI tests use a ledger where a good and a bad
model each have ten settled outcomes, so both hit the 0.5 cap and the combined
probability is a reproducible 0.5.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from typer.testing import CliRunner

from janus.cli import app
from janus.forecast.combination import (
    COMBINATION_VERSION,
    InsufficientCombinationHistory,
    InsufficientDiversity,
    InsufficientMembers,
    InvalidCombinationInput,
    MemberForecast,
    MemberOutcome,
    combine_forecasts,
)
from janus.forecast.ledger import PredictionLedger
from janus.mcp.service import JanusService
from janus.memory.store import JanusStore
from janus.thesis.tracker import ThesisTracker

AS_OF = datetime(2026, 1, 1, tzinfo=timezone.utc)
BASE = datetime(2025, 1, 1, tzinfo=timezone.utc)
runner = CliRunner()


def _member(name: str, probability: float) -> MemberForecast:
    return MemberForecast(
        member=name,
        probability=probability,
        as_of=AS_OF,
        horizon="1M",
        prediction_id=f"pred-{name}",
    )


def _rows(
    member: str,
    probability: float,
    outcome: int,
    count: int = 10,
) -> list[MemberOutcome]:
    return [
        MemberOutcome(
            member=member,
            probability=probability,
            outcome=outcome,
            resolved_at=AS_OF - timedelta(days=index + 1),
            prediction_id=f"{member}-{index}",
        )
        for index in range(count)
    ]


def _three_members() -> tuple[list[MemberForecast], list[MemberOutcome]]:
    members = [_member("good", 0.8), _member("mid", 0.6), _member("bad", 0.4)]
    history = (
        _rows("good", 0.9, 1)
        + _rows("mid", 0.8, 1)
        + _rows("bad", 0.5, 0)
    )
    return members, history


def test_inverse_brier_weights_without_a_cap() -> None:
    members, history = _three_members()
    report = combine_forecasts(members, history, as_of=AS_OF, max_weight=1.0)

    raw = {"good": 100.0, "mid": 25.0, "bad": 4.0}
    total = sum(raw.values())
    expected = {name: raw[name] / total for name in raw}
    for weight in report.weights:
        assert weight.weight == pytest.approx(expected[weight.member])
        assert weight.capped is False
    assert report.probability == pytest.approx(
        sum(expected[weight.member] * weight.probability for weight in report.weights)
    )
    assert report.effective_members == pytest.approx(
        1.0 / sum(value * value for value in expected.values())
    )
    assert report.version == COMBINATION_VERSION
    assert len(report.digest) == 64


def test_cap_is_redistributed_and_flagged() -> None:
    members, history = _three_members()
    report = combine_forecasts(members, history, as_of=AS_OF, max_weight=0.5)

    by_member = {weight.member: weight for weight in report.weights}
    assert by_member["good"].weight == pytest.approx(0.5)
    assert by_member["good"].capped is True
    assert by_member["mid"].weight == pytest.approx(0.5 * 25.0 / 29.0)
    assert by_member["bad"].weight == pytest.approx(0.5 * 4.0 / 29.0)
    assert by_member["mid"].capped is False
    assert sum(weight.weight for weight in report.weights) == pytest.approx(1.0)
    assert report.probability == pytest.approx(
        sum(weight.contribution for weight in report.weights)
    )


def test_members_below_the_history_floor_fail_closed() -> None:
    members = [_member("good", 0.8), _member("thin", 0.4)]
    history = _rows("good", 0.9, 1, count=10) + _rows("thin", 0.8, 1, count=3)

    # #41 changed the shape of this refusal: the thin member is excluded with a
    # reason instead of failing the whole stack, and what survives is then
    # judged by the ordinary diversity floor.
    with pytest.raises(InsufficientDiversity, match="1 members; need at least 2"):
        combine_forecasts(members, history, as_of=AS_OF, min_history=10)


def test_diversity_requires_enough_members_and_a_feasible_cap() -> None:
    _, history = _three_members()
    with pytest.raises(InsufficientDiversity, match="need at least 2"):
        combine_forecasts([_member("good", 0.8)], history, as_of=AS_OF)

    members, history = _three_members()
    with pytest.raises(InsufficientDiversity, match="cannot give every one of 3"):
        combine_forecasts(members, history, as_of=AS_OF, max_weight=0.3)


def test_lookahead_member_is_rejected() -> None:
    future = MemberForecast(
        member="future",
        probability=0.5,
        as_of=AS_OF + timedelta(days=1),
    )

    with pytest.raises(InvalidCombinationInput, match="after as_of"):
        combine_forecasts([_member("good", 0.8), future], [], as_of=AS_OF)


def test_duplicate_member_and_invalid_inputs_are_typed_errors() -> None:
    with pytest.raises(InvalidCombinationInput, match="duplicate member"):
        combine_forecasts(
            [_member("good", 0.8), _member("good", 0.6)],
            _rows("good", 0.9, 1),
            as_of=AS_OF,
        )
    with pytest.raises(InvalidCombinationInput, match="probability"):
        MemberForecast(member="x", probability=1.5, as_of=AS_OF)
    with pytest.raises(InvalidCombinationInput, match="outcome"):
        MemberOutcome(
            member="x", probability=0.5, outcome=2, resolved_at=AS_OF
        )
    with pytest.raises(InvalidCombinationInput, match="timezone-aware"):
        MemberForecast(
            member="x", probability=0.5, as_of=datetime(2026, 1, 1)
        )
    with pytest.raises(InvalidCombinationInput, match="max_weight"):
        combine_forecasts(
            [_member("a", 0.5), _member("b", 0.5)], [], as_of=AS_OF, max_weight=0.0
        )
    with pytest.raises(InvalidCombinationInput, match="min_history"):
        combine_forecasts(
            [_member("a", 0.5), _member("b", 0.5)], [], as_of=AS_OF, min_history=0
        )
    with pytest.raises(InvalidCombinationInput, match="brier_floor"):
        combine_forecasts(
            [_member("a", 0.5), _member("b", 0.5)], [], as_of=AS_OF, brier_floor=0.0
        )


def test_outcomes_after_as_of_do_not_move_the_weights() -> None:
    members = [_member("good", 0.8), _member("bad", 0.4)]
    history = _rows("good", 0.9, 1) + _rows("bad", 0.5, 0)
    future = [
        MemberOutcome(
            member="good",
            probability=0.9,
            outcome=0,
            resolved_at=AS_OF + timedelta(days=index + 1),
        )
        for index in range(10)
    ]

    without = combine_forecasts(members, history, as_of=AS_OF, max_weight=1.0)
    with_future = combine_forecasts(
        members, history + future, as_of=AS_OF, max_weight=1.0
    )
    assert with_future.digest == without.digest
    assert with_future.probability == pytest.approx(without.probability)


def test_history_order_does_not_change_the_digest() -> None:
    members, history = _three_members()
    shuffled = [history[index] for index in (7, 2, 25, 11, 0, 19, 4, 28, 14, 9,
                                             21, 6, 27, 1, 17, 12, 23, 8, 3, 29,
                                             16, 24, 5, 13, 26, 10, 20, 15, 22, 18)]

    first = combine_forecasts(members, history, as_of=AS_OF)
    second = combine_forecasts(members, shuffled, as_of=AS_OF)
    assert first.digest == second.digest
    assert first.to_dict() == second.to_dict()


def _ledger_store(count: int = 10, path: str = ":memory:") -> tuple[JanusStore, str]:
    store = JanusStore(path)
    thesis = ThesisTracker(store).create(
        entity_id="ACME",
        statement="...",
        horizon="1M",
        as_of=BASE,
    )
    ledger = PredictionLedger(store)
    for index in range(count):
        good = ledger.record(
            thesis_id=thesis.id,
            target="direction",
            horizon="1M",
            as_of=BASE,
            model_version="good-model",
            features_hash=f"good-{index}",
            probability=0.9,
        )
        ledger.settle(
            good.id,
            realized_value={"direction": "up"},
            source="test",
            realized_at=BASE + timedelta(days=index + 1),
            score=1.0,
        )
        bad = ledger.record(
            thesis_id=thesis.id,
            target="direction",
            horizon="1M",
            as_of=BASE,
            model_version="bad-model",
            features_hash=f"bad-{index}",
            probability=0.9,
        )
        ledger.settle(
            bad.id,
            realized_value={"direction": "down"},
            source="test",
            realized_at=BASE + timedelta(days=index + 1),
            score=0.0,
        )
    # Two live members for the combination, plus one that is dated after the
    # query so the as-of cut has something to exclude. None are settled, so
    # they stay in the stack.
    for model, probability, when in (
        ("good-model", 0.8, AS_OF),
        ("bad-model", 0.2, AS_OF),
        ("late-model", 0.6, AS_OF + timedelta(days=1)),
    ):
        ledger.record(
            thesis_id=thesis.id,
            target="direction",
            horizon="1M",
            as_of=when,
            model_version=model,
            features_hash=f"live-{model}",
            probability=probability,
        )
    return store, thesis.id


def test_service_combines_open_members_with_provenance() -> None:
    store, thesis_id = _ledger_store()
    payload = JanusService(store).combine_forecasts(thesis_id, AS_OF)

    assert payload["thesis_id"] == thesis_id
    assert payload["probability"] == pytest.approx(0.5)
    assert payload["effective_members"] == pytest.approx(2.0)
    # The member is the (model, horizon) pair: one model can stack more than
    # one horizon of the same thesis.
    assert [member["member"] for member in payload["members"]] == [
        "bad-model:1M",
        "good-model:1M",
    ]
    assert all(member["weight"] == pytest.approx(0.5) for member in payload["members"])
    assert {member["member"]: member["capped"] for member in payload["members"]} == {
        "bad-model:1M": False,
        "good-model:1M": True,
    }
    assert payload["members"][0]["samples"] == 10
    assert len(payload["provenance"]["prediction_ids"]) == 2
    assert payload["skipped"] == 0
    assert payload["excluded_after_as_of"] == 1
    assert len(payload["digest"]) == 64


def test_service_history_floor_and_unknown_thesis_fail_closed() -> None:
    store, thesis_id = _ledger_store(count=5)
    service = JanusService(store)

    with pytest.raises(InsufficientCombinationHistory, match="has 5 settled outcomes"):
        service.combine_forecasts(thesis_id, AS_OF)
    with pytest.raises(KeyError, match="unknown thesis"):
        service.combine_forecasts("missing", AS_OF)


def test_service_as_of_cut_with_no_visible_members_fails_closed() -> None:
    store, thesis_id = _ledger_store()

    with pytest.raises(InsufficientDiversity, match="0 members"):
        JanusService(store).combine_forecasts(
            thesis_id, AS_OF - timedelta(days=1)
        )


def test_cli_json_and_text_expose_the_same_report(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    store, thesis_id = _ledger_store(path=str(db))
    store.close()

    json_result = runner.invoke(
        app,
        [
            "forecast",
            "combine",
            thesis_id,
            "--as-of",
            AS_OF.isoformat(),
            "--db",
            str(db),
            "--json",
        ],
    )
    assert json_result.exit_code == 0, json_result.output
    payload = json.loads(json_result.stdout)
    assert payload["probability"] == pytest.approx(0.5)
    assert payload["thesis_id"] == thesis_id

    text_result = runner.invoke(
        app,
        [
            "forecast",
            "combine",
            thesis_id,
            "--as-of",
            AS_OF.isoformat(),
            "--db",
            str(db),
        ],
    )
    assert text_result.exit_code == 0, text_result.output
    assert "combined p=0.500000" in text_result.output
    assert "- bad-model:1M weight=0.5000" in text_result.output
    assert "- good-model:1M weight=0.5000" in text_result.output
    assert "capped" in text_result.output


def test_cli_insufficient_history_exits_one(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    store, thesis_id = _ledger_store(count=5, path=str(db))
    store.close()

    result = runner.invoke(
        app,
        [
            "forecast",
            "combine",
            thesis_id,
            "--as-of",
            AS_OF.isoformat(),
            "--db",
            str(db),
        ],
    )

    assert result.exit_code == 1
    assert "need at least 10" in result.output


def test_cli_naive_as_of_is_rejected_before_opening_the_store(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"

    result = runner.invoke(
        app,
        ["forecast", "combine", "thesis-1", "--as-of", "2026-01-01T00:00:00", "--db", str(db)],
    )

    assert result.exit_code != 0
    assert "must include a timezone offset" in result.output
    assert not db.exists()


def test_duplicate_member_error_names_the_colliding_predictions() -> None:
    stamp = datetime(2026, 1, 1, tzinfo=timezone.utc)
    members = [
        MemberForecast(
            member="baseline-v1",
            probability=0.6,
            as_of=stamp,
            prediction_id="prediction-a",
        ),
        MemberForecast(
            member="baseline-v1",
            probability=0.5,
            as_of=stamp,
            prediction_id="prediction-b",
        ),
    ]

    with pytest.raises(InvalidCombinationInput) as excinfo:
        combine_forecasts(members, [], as_of=stamp)

    message = str(excinfo.value)
    assert "prediction-a" in message
    assert "prediction-b" in message


# --- #41 ensemble disagreement, ensemble Brier, and named exclusions --------


def test_disagreement_is_the_spread_of_member_probabilities() -> None:
    members = [_member("low", 0.2), _member("high", 0.8)]
    history = _rows("low", 0.5, 0) + _rows("high", 0.9, 1)

    report = combine_forecasts(members, history, as_of=AS_OF, max_weight=1.0)

    assert report.disagreement == pytest.approx(0.6)
    expected_brier = sum(weight.weight * weight.brier for weight in report.weights)
    assert report.ensemble_brier == pytest.approx(expected_brier)
    assert 0.0 <= report.ensemble_brier <= 1.0

    payload = report.to_dict()
    assert payload["disagreement"] == pytest.approx(0.6)
    assert payload["ensemble_brier"] == pytest.approx(expected_brier)


def test_member_below_the_history_floor_is_excluded_with_a_reason() -> None:
    members = [_member("good", 0.8), _member("mid", 0.4), _member("thin", 0.2)]
    history = (
        _rows("good", 0.9, 1) + _rows("mid", 0.8, 1) + _rows("thin", 0.5, 0, count=3)
    )

    report = combine_forecasts(
        members, history, as_of=AS_OF, max_weight=1.0, min_history=10
    )

    # The thin member is dropped, not given a zero weight: a zero-weight member
    # would still be counted in effective_members and in the digest.
    assert [weight.member for weight in report.weights] == ["good", "mid"]
    assert all(weight.weight > 0.0 for weight in report.weights)
    assert report.effective_members == pytest.approx(
        1.0 / sum(weight.weight**2 for weight in report.weights)
    )
    excluded = {item.member: item for item in report.excluded}
    assert set(excluded) == {"thin"}
    assert excluded["thin"].samples == 3
    assert "3 settled outcomes" in excluded["thin"].reason
    assert "need at least 10" in excluded["thin"].reason
    assert report.probability == pytest.approx(0.8 * 0.8 + 0.2 * 0.4)

    payload = report.to_dict()
    assert len(payload["excluded"]) == 1
    entry = payload["excluded"][0]
    assert entry["member"] == "thin"
    assert entry["reason"] == excluded["thin"].reason
    assert entry["samples"] == 3
    assert entry["min_history"] == 10
    assert entry["prediction_id"] == "pred-thin"

    # Same inputs, same as_of, same digest; the exclusion is part of the hash,
    # so a different exclusion set cannot reuse the old digest.
    again = combine_forecasts(
        members, history, as_of=AS_OF, max_weight=1.0, min_history=10
    )
    assert again.digest == report.digest
    assert again.to_dict() == payload

    other_rows = (
        _rows("good", 0.9, 1) + _rows("mid", 0.8, 1) + _rows("thin", 0.5, 0, count=4)
    )
    other = combine_forecasts(
        members, other_rows, as_of=AS_OF, max_weight=1.0, min_history=10
    )
    assert other.digest != report.digest


def test_no_surviving_member_raises_insufficient_members() -> None:
    members = [_member("good", 0.8), _member("thin", 0.4)]
    history = _rows("good", 0.9, 1, count=5) + _rows("thin", 0.8, 1, count=3)

    with pytest.raises(InsufficientMembers) as excinfo:
        combine_forecasts(members, history, as_of=AS_OF, min_history=10)

    error = excinfo.value
    assert error.code == "insufficient_members"
    assert "good has 5 settled outcomes" in str(error)
    assert "thin has 3 settled outcomes" in str(error)


def _family_store() -> tuple[JanusStore, str]:
    store = JanusStore(":memory:")
    thesis = ThesisTracker(store).create(
        entity_id="ACME", statement="...", horizon="1M", as_of=BASE
    )
    ledger = PredictionLedger(store)
    for model, quantiles, probability in (
        ("logit-v1", None, 0.7),
        ("quant-v1", {"0.1": -0.02, "0.5": 0.0, "0.9": 0.03}, 0.6),
        ("regime-up-v1", None, 0.5),
    ):
        settled = ledger.record(
            thesis_id=thesis.id,
            target="direction",
            horizon="1M",
            as_of=BASE,
            model_version=model,
            features_hash=f"hist-{model}",
            probability=0.6,
            quantiles=quantiles,
        )
        ledger.settle(
            settled.id,
            realized_value={"direction": "up"},
            source="test",
            realized_at=BASE + timedelta(days=1),
            score=1.0,
        )
        ledger.record(
            thesis_id=thesis.id,
            target="direction",
            horizon="1M",
            as_of=AS_OF,
            model_version=model,
            features_hash=f"live-{model}",
            probability=probability,
            quantiles=quantiles,
        )
    return store, thesis.id


def test_service_names_the_contributing_families() -> None:
    store, thesis_id = _family_store()

    payload = JanusService(store).combine_forecasts(
        thesis_id, AS_OF, max_weight=1.0, min_history=1
    )

    families = {member["member"]: member["family"] for member in payload["members"]}
    assert families == {
        "logit-v1:1M": "logistic",
        "quant-v1:1M": "quantile",
        "regime-up-v1:1M": "regime",
    }
    assert payload["families"]["missing"] == []
    contributed = {
        entry["family"]: entry["members"] for entry in payload["families"]["contributed"]
    }
    assert contributed == {
        "logistic": ["logit-v1:1M"],
        "quantile": ["quant-v1:1M"],
        "regime": ["regime-up-v1:1M"],
    }


def test_service_names_a_missing_family_with_its_reason() -> None:
    store, thesis_id = _ledger_store()

    payload = JanusService(store).combine_forecasts(thesis_id, AS_OF)

    assert [entry["family"] for entry in payload["families"]["contributed"]] == [
        "logistic"
    ]
    missing = {
        entry["family"]: entry["reason"] for entry in payload["families"]["missing"]
    }
    assert set(missing) == {"quantile", "regime"}
    assert "quantile" in missing["quantile"]
    assert "regime" in missing["regime"]
    assert all(reason for reason in missing.values())


def test_cli_prints_disagreement_and_ensemble_brier_with_member_brier(
    tmp_path: Path,
) -> None:
    db = tmp_path / "janus.db"
    store, thesis_id = _ledger_store(path=str(db))
    store.close()

    result = runner.invoke(
        app,
        [
            "forecast",
            "combine",
            thesis_id,
            "--as-of",
            AS_OF.isoformat(),
            "--db",
            str(db),
        ],
    )

    assert result.exit_code == 0, result.output
    assert "combined p=0.500000" in result.output
    assert "disagreement=0.6000" in result.output
    assert "ensemble_brier=" in result.output
    assert "- bad-model:1M weight=0.5000" in result.output
    assert "brier=0.0100" in result.output
    assert "brier=0.8100" in result.output
    # Weighted member Brier of the two capped members: 0.5*0.01 + 0.5*0.81.
    assert "ensemble_brier=0.4100" in result.output


def test_cli_no_surviving_member_exits_one_with_the_code(tmp_path: Path) -> None:
    db = tmp_path / "janus.db"
    store, thesis_id = _ledger_store(count=5, path=str(db))
    store.close()

    result = runner.invoke(
        app,
        [
            "forecast",
            "combine",
            thesis_id,
            "--as-of",
            AS_OF.isoformat(),
            "--db",
            str(db),
        ],
    )

    assert result.exit_code == 1
    assert "insufficient_members" in result.output
    assert "need at least 10" in result.output
