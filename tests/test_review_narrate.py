from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone

import pytest
from typer.testing import CliRunner

from janus.cli import app
from janus.forecast.ledger import PredictionLedger
from janus.memory.models import Prediction, Review
from janus.memory.store import JanusStore
from janus.review.debrief import debrief_prediction
from janus.review.narrate import (
    INSUFFICIENT_PREFIX,
    NarrativeError,
    collect_facts,
    narrate_prediction,
    template_narrative,
    validate_narrative,
)
from janus.thesis.tracker import ThesisTracker

runner = CliRunner()
NUMBER = re.compile(r"-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?")
AS_OF = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _seeded(path, *, review: bool = True):
    store = JanusStore(str(path))
    thesis = ThesisTracker(store).create(
        entity_id="ACME", statement="...", horizon="1M", as_of=AS_OF
    )
    ledger = PredictionLedger(store)
    prediction = ledger.record(
        thesis_id=thesis.id, target="direction", horizon="1M", as_of=AS_OF,
        model_version="logit-v1", features_hash="f", probability=0.7)
    ledger.settle(
        prediction.id, realized_value={"direction": "up"}, source="test",
        realized_at=AS_OF + timedelta(days=30), score=1.0,
    )
    if not review:
        return store, prediction
    stored = debrief_prediction(
        store, prediction_id=prediction.id,
        features={"rsi_14": 70.0, "trend": 0.2, "breadth": 0.7},
        regime="risk-on", calibration=0.8, lessons="The trend signal helped.",
    )
    return store, prediction, stored


def test_template_citations_numbers_determinism_and_no_advice(tmp_path) -> None:
    store, prediction, review = _seeded(tmp_path / "j.db")
    outcome = store.get_outcome(prediction.outcome_id)
    facts = collect_facts(prediction, review, outcome)
    first = template_narrative(prediction, review, outcome)
    assert first == template_narrative(prediction, review, outcome)
    known = {fact["id"] for fact in facts}
    for sentence in first:
        assert sentence["citations"] and set(sentence["citations"]) <= known
        cited = " ".join(f["text"] for f in facts if f["id"] in sentence["citations"])
        assert set(NUMBER.findall(sentence["text"])) <= set(NUMBER.findall(cited))
    payload = narrate_prediction(store, prediction.id, as_of=review.created_at + timedelta(days=1))
    assert (payload["prediction_id"], payload["review_id"]) == (prediction.id, review.id)
    assert payload["as_of"].endswith("Z")
    prose = " ".join(s["text"].lower() for s in first)
    assert not any(word in prose for word in ("advice", "buy", "sell", "return", "broker"))


def test_missing_optional_data_uses_insufficient_fallback() -> None:
    prediction = Prediction(
        id="p1", thesis_id="t1", target="direction", horizon="1M",
        model_version="m", features_hash="h", as_of=AS_OF,
    )
    review = Review(
        id="r1", prediction_id="p1", attribution={}, calibration=None,
        lessons="", created_at=AS_OF,
    )
    sentences = template_narrative(prediction, review, None)
    assert sum(s["text"].startswith(INSUFFICIENT_PREFIX) for s in sentences) == 5


def test_validator_rejects_unknown_citation_uncited_and_fabricated_number() -> None:
    facts = [{"id": "prediction:p1", "text": "Prediction p1 probability 0.7."}]
    good = [{"text": "Prediction p1 probability 0.7.", "citations": ["prediction:p1"]}]
    assert validate_narrative(facts, good) == good
    with pytest.raises(NarrativeError, match="unknown citation"):
        validate_narrative(facts, [{"text": good[0]["text"], "citations": ["review:missing"]}])
    with pytest.raises(NarrativeError, match="no citation"):
        validate_narrative(facts, [{"text": good[0]["text"], "citations": []}])
    with pytest.raises(NarrativeError, match="uncited number: 0.9"):
        validate_narrative(
            facts, [{"text": "Prediction p1 probability 0.9.", "citations": ["prediction:p1"]}]
        )
    with pytest.raises(NarrativeError, match="uncited number: 0.7e1"):
        validate_narrative(
            facts, [{"text": "Prediction p1 probability 0.7e1.", "citations": ["prediction:p1"]}]
        )


def test_cli_narrate_text_json_stable_and_read_only(tmp_path, monkeypatch) -> None:
    path = tmp_path / "janus.db"
    store, prediction, review = _seeded(path)
    cut = review.created_at + timedelta(days=1)
    cut_text = cut.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    monkeypatch.setenv("JANUS_DB", str(path))
    before_bytes = path.read_bytes()
    before_reviews = [r.id for r in store.list_reviews()]
    args = ["review", "narrate", prediction.id, "--as-of", cut.isoformat()]
    text_run = runner.invoke(app, args)
    assert text_run.exit_code == 0, text_run.output
    assert f"as_of={cut_text}" in text_run.output
    assert f"[prediction:{prediction.id}]" in text_run.output
    json_run = runner.invoke(app, args + ["--json"])
    assert json_run.exit_code == 0, json_run.output
    payload = json.loads(json_run.output)
    assert (payload["prediction_id"], payload["review_id"], payload["as_of"]) == (
        prediction.id, review.id, cut_text
    )
    assert payload["sentences"] and all(item["citations"] for item in payload["sentences"])
    assert runner.invoke(app, args + ["--json"]).output == json_run.output
    assert [r.id for r in store.list_reviews()] == before_reviews
    assert path.read_bytes() == before_bytes
    boundary = runner.invoke(
        app, ["review", "narrate", prediction.id, "--as-of", review.created_at.isoformat()]
    )
    assert boundary.exit_code == 0, boundary.output


def test_cli_narrate_cut_refusals_and_missing_rows(tmp_path, monkeypatch) -> None:
    path = tmp_path / "janus.db"
    _store, prediction, review = _seeded(path)
    monkeypatch.setenv("JANUS_DB", str(path))
    cut = prediction.as_of - timedelta(hours=1)
    refused = runner.invoke(app, ["review", "narrate", prediction.id, "--as-of", cut.isoformat()])
    assert refused.exit_code != 0 and prediction.id in refused.output
    assert cut.astimezone(timezone.utc).isoformat().replace("+00:00", "Z") in refused.output
    early = review.created_at - timedelta(seconds=1)
    refused = runner.invoke(app, ["review", "narrate", prediction.id, "--as-of", early.isoformat()])
    assert refused.exit_code != 0 and review.id not in refused.output
    assert early.astimezone(timezone.utc).isoformat().replace("+00:00", "Z") in refused.output
    unknown = runner.invoke(app, ["review", "narrate", "pr-nope"])
    assert unknown.exit_code != 0 and "pr-nope" in unknown.output
    no_review_path = tmp_path / "no-review.db"
    _store2, prediction2 = _seeded(no_review_path, review=False)
    missing = runner.invoke(app, ["review", "narrate", prediction2.id, "--db", str(no_review_path)])
    assert missing.exit_code != 0 and prediction2.id in missing.output


def test_cut_selects_latest_visible_review_and_hides_future_outcome(tmp_path) -> None:
    store, prediction, future = _seeded(tmp_path / "j.db")
    store.insert_review(Review(id="r-old", prediction_id=prediction.id, attribution={},
                               calibration=0.8, lessons="", created_at=AS_OF + timedelta(days=10)))
    payload = narrate_prediction(store, prediction.id, as_of=AS_OF + timedelta(days=20))
    texts = [item["text"] for item in payload["sentences"]]
    assert payload["review_id"] == "r-old" and all(future.id not in t for t in texts)
    assert any(t.startswith(INSUFFICIENT_PREFIX + "no visible outcome") for t in texts)
