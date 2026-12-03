from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from janus.forecast.ledger import PredictionLedger
from janus.memory.models import Observation, ObservationKind
from janus.memory.store import JanusStore
from janus.persona.profile import DIMENSIONS
from janus.persona.weighting import build_persona
from janus.review.counterfactual import CounterfactualLeak, CounterfactualReplay
from janus.review.counterfactual_batch import Variant, run_batch
from janus.thesis.tracker import ThesisTracker


def _profile(**overrides: float) -> dict[str, float]:
    profile = {dimension: 0.5 for dimension in DIMENSIONS}
    profile.update(overrides)
    return profile


def _fixture():
    """Same construction as tests/test_counterfactual.py::_fixture.

    e1 and e2 are both published before the prediction as-of; ``future`` is
    published after it and never participates.
    """

    store = JanusStore(":memory:")
    as_of = datetime(2026, 1, 1, tzinfo=timezone.utc)
    original_persona = build_persona(profile=_profile(quality=0.8), name="Quality")
    contra = build_persona(profile=_profile(contrarian=0.9), name="Contrarian")
    store.insert_persona(original_persona)
    store.insert_persona(contra)
    thesis = ThesisTracker(store).create(
        entity_id="ACME",
        statement="ACME trend continues",
        horizon="1M",
        as_of=as_of,
        persona_id=original_persona.id,
    )
    prediction = PredictionLedger(store).record(
        thesis_id=thesis.id,
        target="direction",
        horizon="1M",
        as_of=as_of,
        model_version="logit-v1",
        features_hash="abc",
        probability=0.7,
    )
    store.insert_observation(
        Observation(
            id="e1",
            entity_id="ACME",
            kind=ObservationKind.price,
            source="test",
            published_at=as_of - timedelta(days=1),
            value={"rsi_14": 70.0, "trend": 0.8, "breadth": 0.8},
            raw_hash="e1",
        )
    )
    store.insert_observation(
        Observation(
            id="e2",
            entity_id="ACME",
            kind=ObservationKind.price,
            source="test",
            published_at=as_of - timedelta(hours=6),
            value={"rsi_14": 40.0, "trend": 0.2, "breadth": 0.3},
            raw_hash="e2",
        )
    )
    store.insert_observation(
        Observation(
            id="future",
            entity_id="ACME",
            kind=ObservationKind.price,
            source="test",
            published_at=as_of + timedelta(days=1),
            value={"rsi_14": 5.0},
            raw_hash="future",
        )
    )
    return store, as_of, prediction, original_persona, contra


def _rows_by_metric(report, variant_name: str):
    return {
        row.metric: row for row in report.rows if row.variant.name == variant_name
    }


def test_single_variant_matches_direct_replay() -> None:
    store, as_of, prediction, _, _ = _fixture()
    direct = CounterfactualReplay(store).replay(
        prediction.id, remove_evidence=["e1"]
    )
    report = run_batch(
        store,
        prediction_id=prediction.id,
        baseline=direct.original,
        variants=[Variant("drop-e1", evidence_ids=["e1"])],
        as_of=as_of,
    )

    rows = _rows_by_metric(report, "drop-e1")
    assert rows["probability"].baseline_value == pytest.approx(
        direct.original.probability, abs=1e-12
    )
    assert rows["probability"].variant_value == pytest.approx(
        direct.counterfactual.probability, abs=1e-12
    )
    assert rows["probability"].delta == pytest.approx(direct.delta, abs=1e-12)
    assert rows["evidence_count"].variant_value == len(
        direct.counterfactual.evidence_ids
    )


def test_rows_are_sorted_and_every_row_cites_the_same_baseline() -> None:
    store, as_of, prediction, _, contra = _fixture()
    baseline = CounterfactualReplay(store).replay(prediction.id).original
    report = run_batch(
        store,
        prediction_id=prediction.id,
        baseline=baseline,
        variants=[
            Variant("zeta", evidence_ids=["e2"]),
            Variant("alpha"),
            Variant("mike", persona_id=contra.id, feature_overrides={"breadth": 0.1}),
        ],
        as_of=as_of,
    )

    assert report.baseline_ref.startswith("baseline:")
    names = [row.variant.name for row in report.rows]
    assert names == sorted(names)
    cited_prediction = report.baseline_ref.split(":", 1)[1].split("@", 1)[0]
    assert store.get_prediction(cited_prediction) is not None
    for row in report.rows:
        assert row.citations[0] == report.baseline_ref
        assert report.baseline_ref in row.citations
        assert any(store.get_observation(cite) is not None for cite in row.citations)

    mike = _rows_by_metric(report, "mike")
    assert mike["feature:breadth"].variant_value == pytest.approx(0.1)
    assert mike["probability"].delta != 0


def test_two_runs_are_byte_identical() -> None:
    store, as_of, prediction, _, _ = _fixture()
    baseline = CounterfactualReplay(store).replay(prediction.id).original
    variants = [
        Variant("beta", evidence_ids=["e2"]),
        Variant("alpha", feature_overrides={"trend": -0.5}),
    ]
    first = run_batch(
        store,
        prediction_id=prediction.id,
        baseline=baseline,
        variants=variants,
        as_of=as_of,
    )
    second = run_batch(
        store,
        prediction_id=prediction.id,
        baseline=baseline,
        variants=variants,
        as_of=as_of,
    )
    assert json.dumps(first.to_dict(), sort_keys=True) == json.dumps(
        second.to_dict(), sort_keys=True
    )


def test_empty_variants_and_duplicate_names_are_rejected() -> None:
    store, as_of, prediction, _, _ = _fixture()
    baseline = CounterfactualReplay(store).replay(prediction.id).original
    with pytest.raises(ValueError, match="at least one variant is required"):
        run_batch(
            store,
            prediction_id=prediction.id,
            baseline=baseline,
            variants=[],
            as_of=as_of,
        )
    with pytest.raises(ValueError, match="duplicate variant name 'same'"):
        run_batch(
            store,
            prediction_id=prediction.id,
            baseline=baseline,
            variants=[Variant("same"), Variant("same", evidence_ids=["e1"])],
            as_of=as_of,
        )


def test_unknown_evidence_id_is_a_leak_and_not_skipped() -> None:
    store, as_of, prediction, _, _ = _fixture()
    baseline = CounterfactualReplay(store).replay(prediction.id).original
    with pytest.raises(CounterfactualLeak, match="ghost"):
        run_batch(
            store,
            prediction_id=prediction.id,
            baseline=baseline,
            variants=[Variant("bad", evidence_ids=["ghost"])],
            as_of=as_of,
        )


def test_unknown_feature_override_is_skipped_with_a_reason() -> None:
    store, as_of, prediction, _, _ = _fixture()
    baseline = CounterfactualReplay(store).replay(prediction.id).original
    report = run_batch(
        store,
        prediction_id=prediction.id,
        baseline=baseline,
        variants=[
            Variant("known", feature_overrides={"breadth": 0.1}),
            Variant("unknown", feature_overrides={"not_a_feature": 1.0}),
        ],
        as_of=as_of,
    )

    assert {row.variant.name for row in report.rows} == {"known"}
    assert len(report.rows) == 3
    assert [entry.variant for entry in report.skipped] == ["unknown"]
    assert "not_a_feature" in report.skipped[0].reason


def test_naive_as_of_is_rejected() -> None:
    store, _, prediction, _, _ = _fixture()
    baseline = CounterfactualReplay(store).replay(prediction.id).original
    with pytest.raises(ValueError, match="as_of must be timezone-aware"):
        run_batch(
            store,
            prediction_id=prediction.id,
            baseline=baseline,
            variants=[Variant("only")],
            as_of=datetime(2026, 1, 1),
        )


def test_empty_baseline_is_rejected() -> None:
    store, as_of, prediction, _, _ = _fixture()
    with pytest.raises(ValueError, match="baseline is required"):
        run_batch(
            store,
            prediction_id=prediction.id,
            baseline=None,
            variants=[Variant("only")],
            as_of=as_of,
        )


def test_as_of_truncates_evidence_published_after_it() -> None:
    store, as_of, prediction, _, _ = _fixture()
    baseline = CounterfactualReplay(store).replay(prediction.id).original

    full = run_batch(
        store,
        prediction_id=prediction.id,
        baseline=baseline,
        variants=[Variant("only")],
        as_of=as_of,
    )
    truncated = run_batch(
        store,
        prediction_id=prediction.id,
        baseline=baseline,
        variants=[Variant("only")],
        as_of=as_of - timedelta(days=2),
    )

    assert _rows_by_metric(full, "only")["evidence_count"].variant_value == 2
    assert _rows_by_metric(truncated, "only")["evidence_count"].variant_value == 0
    assert _rows_by_metric(truncated, "only")["probability"].variant_value == (
        pytest.approx(0.5)
    )
