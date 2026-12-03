from __future__ import annotations

import copy
import json
from datetime import datetime, timedelta, timezone

import pytest
from typer.testing import CliRunner

from janus.cli import app
from janus.memory.models import (
    Observation,
    ObservationKind,
    Outcome,
    Prediction,
    Review,
    Thesis,
)
from janus.memory.store import JanusStore
from janus.review.audit import COMPONENTS, AuditError, build_bundle, verify_bundle

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
SETTLED = T0 + timedelta(days=20)
LATER = T0 + timedelta(days=40)
runner = CliRunner()


def _seed(store: JanusStore) -> None:
    store.insert_thesis(
        Thesis(
            id="th1",
            entity_id="ACME",
            horizon="1M",
            statement="ACME holds its trend.",
            as_of=T0,
            created_at=T0,
        )
    )
    store.insert_observation(
        Observation(
            id="ob1",
            entity_id="ACME",
            kind=ObservationKind.price,
            source="test",
            published_at=T0,
            observed_at=T0,
            value={"close": 10.0},
            raw_hash="hash-1",
        )
    )
    store.insert_prediction(
        Prediction(
            id="pr1",
            thesis_id="th1",
            target="direction",
            horizon="1M",
            probability=0.7,
            model_version="baseline-0.1",
            features_hash="fh-1",
            as_of=T0,
            created_at=T0,
        )
    )
    store.insert_outcome(
        Outcome(
            id="ou1",
            prediction_id="pr1",
            realized_value={"direction": "up"},
            realized_at=SETTLED,
            source="test",
            score=1.0,
        )
    )
    store.attach_outcome("pr1", "ou1")
    store.insert_review(
        Review(
            id="rv1",
            prediction_id="pr1",
            attribution={"technical": 0.6, "luck": 0.4},
            calibration=0.9,
            lessons="keep",
            created_at=SETTLED,
        )
    )


def _store() -> JanusStore:
    store = JanusStore(":memory:")
    _seed(store)
    return store


def test_the_bundle_carries_exactly_the_six_components() -> None:
    store = _store()
    bundle = build_bundle(store, "pr1", as_of=LATER)

    assert set(COMPONENTS) == {
        "thesis",
        "evidence",
        "forecast",
        "outcome",
        "review",
        "signature",
    }
    assert set(bundle) == {"as_of", "decision_id", "digest", *COMPONENTS}
    assert bundle["decision_id"] == "pr1"
    assert bundle["as_of"] == LATER.isoformat()
    for name in ("thesis", "forecast", "outcome", "review"):
        assert bundle[name] is not None, name
    assert [row["id"] for row in bundle["evidence"]] == ["ob1"]
    assert bundle["signature"] is None
    assert set(bundle["digest"]["parts"]) == set(COMPONENTS)


def test_a_bundle_rebuilds_the_decision_without_the_store() -> None:
    store = _store()
    bundle = build_bundle(store, "pr1", as_of=LATER)

    # Everything the bundle claims can be checked against the rows the store
    # returns for the same point in time, without re-reading the bundle's own
    # digest: this is the reconstruction the issue asks for.
    assert bundle["thesis"] == store.get_thesis("th1").model_dump(mode="json")
    assert bundle["forecast"] == store.get_prediction("pr1").model_dump(mode="json")
    assert bundle["outcome"] == store.get_outcome("ou1").model_dump(mode="json")
    assert bundle["review"]["id"] == "rv1"
    rows = store.query_observations_as_of("ACME", LATER, mode="published")
    assert [row.model_dump(mode="json") for row in rows] == bundle["evidence"]
    assert verify_bundle(bundle) == (True, "")


def test_tampering_with_evidence_is_named() -> None:
    store = _store()
    bundle = copy.deepcopy(build_bundle(store, "pr1", as_of=LATER))
    bundle["evidence"][0]["value"]["close"] = 11.0

    assert verify_bundle(bundle) == (False, "evidence")


def test_tampering_with_the_forecast_is_named() -> None:
    store = _store()
    bundle = copy.deepcopy(build_bundle(store, "pr1", as_of=LATER))
    bundle["forecast"]["probability"] = 0.99

    assert verify_bundle(bundle) == (False, "forecast")


def test_a_dropped_component_is_named() -> None:
    store = _store()
    bundle = copy.deepcopy(build_bundle(store, "pr1", as_of=LATER))
    del bundle["review"]

    assert verify_bundle(bundle) == (False, "review")


def test_a_tampered_digest_map_is_refused() -> None:
    store = _store()
    bundle = copy.deepcopy(build_bundle(store, "pr1", as_of=LATER))
    bundle["digest"]["parts"]["evidence"] = "0" * 64

    assert verify_bundle(bundle) == (False, "evidence")


def test_two_builds_at_the_same_as_of_are_byte_identical() -> None:
    store = _store()
    first = build_bundle(store, "pr1", as_of=LATER)
    second = build_bundle(store, "pr1", as_of=LATER)

    dump = lambda payload: json.dumps(  # noqa: E731 - one-line comparison helper
        payload, sort_keys=True, separators=(",", ":"), allow_nan=False
    )
    assert dump(first) == dump(second)


def test_as_of_before_the_decision_is_refused() -> None:
    store = _store()
    with pytest.raises(AuditError) as excinfo:
        build_bundle(store, "pr1", as_of=T0 - timedelta(days=1))

    assert "decision not yet known at" in str(excinfo.value)
    assert "2025-12-31" in str(excinfo.value)


def test_a_naive_as_of_is_refused() -> None:
    store = _store()
    with pytest.raises(AuditError, match="timezone-aware"):
        build_bundle(store, "pr1", as_of=datetime(2026, 1, 2))


def test_an_unknown_decision_is_missing_the_forecast() -> None:
    store = _store()
    with pytest.raises(AuditError, match=r"missing: forecast"):
        build_bundle(store, "nope", as_of=LATER)


def test_a_decision_whose_thesis_is_gone_is_missing_that_key() -> None:
    store = JanusStore(":memory:")
    store.insert_prediction(
        Prediction(
            id="pr1",
            thesis_id="th-missing",
            target="direction",
            horizon="1M",
            model_version="baseline-0.1",
            features_hash="fh-1",
            as_of=T0,
            created_at=T0,
        )
    )
    with pytest.raises(AuditError, match=r"missing: thesis"):
        build_bundle(store, "pr1", as_of=LATER)


def test_an_offset_spelling_and_utc_select_the_same_evidence() -> None:
    store = JanusStore(":memory:")
    store.insert_thesis(
        Thesis(
            id="th1",
            entity_id="ACME",
            horizon="1M",
            statement="ACME holds its trend.",
            as_of=T0,
            created_at=T0,
        )
    )
    store.insert_observation(
        Observation(
            id="late",
            entity_id="ACME",
            kind=ObservationKind.price,
            source="test",
            published_at=datetime(2026, 2, 10, 2, 0, tzinfo=timezone.utc),
            observed_at=datetime(2026, 2, 10, 2, 0, tzinfo=timezone.utc),
            value={"close": 11.0},
            raw_hash="hash-late",
        )
    )
    store.insert_prediction(
        Prediction(
            id="pr1",
            thesis_id="th1",
            target="direction",
            horizon="1M",
            model_version="baseline-0.1",
            features_hash="fh-1",
            as_of=T0,
            created_at=T0,
        )
    )

    utc = build_bundle(
        store, "pr1", as_of=datetime(2026, 2, 10, 4, 0, tzinfo=timezone.utc)
    )
    offset = build_bundle(
        store,
        "pr1",
        as_of=datetime(2026, 2, 9, 20, 0, tzinfo=timezone(timedelta(hours=-8))),
    )

    assert [row["id"] for row in utc["evidence"]] == ["late"]
    assert offset["evidence"] == utc["evidence"]
    assert offset["as_of"] == utc["as_of"] == "2026-02-10T04:00:00+00:00"
    assert offset["digest"] == utc["digest"]
    assert verify_bundle(offset) == (True, "")


def test_a_dropped_null_component_is_named() -> None:
    store = _store()
    # One day after the decision: outcome and review are legitimately null.
    bundle = copy.deepcopy(
        build_bundle(store, "pr1", as_of=T0 + timedelta(days=1))
    )
    assert bundle["outcome"] is None
    del bundle["outcome"]

    assert verify_bundle(bundle) == (False, "outcome")


def test_a_rewritten_as_of_is_refused() -> None:
    store = _store()
    bundle = copy.deepcopy(build_bundle(store, "pr1", as_of=LATER))
    bundle["as_of"] = "1999-01-01T00:00:00+00:00"

    assert verify_bundle(bundle) == (False, "digest")


def test_a_rewritten_decision_id_is_named() -> None:
    store = _store()
    bundle = copy.deepcopy(build_bundle(store, "pr1", as_of=LATER))
    bundle["decision_id"] = "pr-OTHER"

    assert verify_bundle(bundle) == (False, "decision_id")


def test_thesis_after_the_decision_is_refused() -> None:
    store = JanusStore(":memory:")
    store.insert_thesis(
        Thesis(
            id="th1",
            entity_id="ACME",
            horizon="1M",
            statement="ACME holds its trend.",
            as_of=T0 + timedelta(days=5),
            created_at=T0 + timedelta(days=5),
        )
    )
    store.insert_prediction(
        Prediction(
            id="pr1",
            thesis_id="th1",
            target="direction",
            horizon="1M",
            model_version="baseline-0.1",
            features_hash="fh-1",
            as_of=T0,
            created_at=T0,
        )
    )

    # The decision exists, but its own thesis did not yet: it could not have
    # been made, so the bundle must refuse rather than certify a null thesis.
    with pytest.raises(AuditError, match="thesis not yet known at"):
        build_bundle(store, "pr1", as_of=T0 + timedelta(days=1))


def test_a_future_outcome_id_is_masked_in_the_forecast() -> None:
    store = _store()
    bundle = build_bundle(store, "pr1", as_of=T0 + timedelta(days=1))

    assert bundle["outcome"] is None
    assert bundle["forecast"]["outcome_id"] is None
    assert verify_bundle(bundle) == (True, "")


def test_components_the_world_did_not_know_yet_are_null() -> None:
    store = _store()
    # After the decision but before the outcome and the review existed.
    bundle = build_bundle(store, "pr1", as_of=T0 + timedelta(days=1))

    assert bundle["thesis"] is not None
    assert bundle["forecast"] is not None
    assert bundle["outcome"] is None
    assert bundle["review"] is None
    assert verify_bundle(bundle) == (True, "")


def test_the_cli_emits_the_same_bundle(tmp_path, monkeypatch) -> None:
    path = tmp_path / "janus.db"
    seeded = JanusStore(path)
    _seed(seeded)
    seeded.close()
    monkeypatch.setenv("JANUS_DB", str(path))

    result = runner.invoke(
        app,
        [
            "review",
            "audit",
            "--decision",
            "pr1",
            "--as-of",
            "2026-02-10T00:00:00+00:00",
            "--json",
        ],
    )

    assert result.exit_code == 0, result.output
    emitted = json.loads(result.output)
    reopened = JanusStore(path)
    assert emitted == build_bundle(
        reopened,
        "pr1",
        as_of=datetime(2026, 2, 10, tzinfo=timezone.utc),
    )
    assert verify_bundle(emitted) == (True, "")


def test_the_cli_names_a_decision_it_cannot_audit(tmp_path, monkeypatch) -> None:
    path = tmp_path / "janus.db"
    seeded = JanusStore(path)
    _seed(seeded)
    seeded.close()
    monkeypatch.setenv("JANUS_DB", str(path))

    result = runner.invoke(app, ["review", "audit", "--decision", "nope", "--json"])

    assert result.exit_code != 0
    assert "missing: forecast" in result.output
