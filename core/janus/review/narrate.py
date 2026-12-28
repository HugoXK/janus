"""Deterministic, read-only narrative debrief for a settled prediction.

The stored ``Prediction``, ``Outcome`` and ``Review`` are the facts: an
offline template with no provider, network, or store write, no advice and no
return promise. Every sentence cites the fact ids it restates and every
number must appear in the cited facts; missing data is reported as
``insufficient data — `` instead of being filled in. The ``as_of`` cut refuses
a prediction or review newer than the cut and names the cut.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any, Mapping, Optional, Sequence

from ..logging import redact
from ..memory.models import Outcome, Prediction, Review, as_of_stamp
from ..memory.store import JanusStore

INSUFFICIENT_PREFIX = "insufficient data — "
NUMBER = re.compile(r"-?\d+(?:\.\d+)?")


class NarrativeError(ValueError):
    """A narrative debrief cannot be built or a sentence cannot be accepted."""


def _cut(value: datetime) -> tuple[datetime, str]:
    if value.tzinfo is None or value.utcoffset() is None:
        raise NarrativeError("as_of must include a timezone offset")
    instant = value.astimezone(timezone.utc)
    return instant, instant.isoformat().replace("+00:00", "Z")


def _num(value: float) -> str:
    return str(value)


def _labelled_sentences(
    prediction: Prediction, review: Review, outcome: Optional[Outcome]
) -> list[tuple[str, str]]:
    """Return ``(citation_id, sentence)`` pairs from the stored rows."""

    rows: list[tuple[str, str]] = []
    p = f"prediction:{prediction.id}"
    base = (
        f"Prediction {prediction.id} forecast target {prediction.target} over "
        f"horizon {prediction.horizon} at as_of {as_of_stamp(prediction.as_of)}"
    )
    details: list[str] = []
    if prediction.probability is not None:
        details.append(f"probability {_num(prediction.probability)}")
    if prediction.quantiles:
        quantiles = ", ".join(
            f"{key}={_num(value)}" for key, value in sorted(prediction.quantiles.items())
        )
        details.append(f"quantiles {quantiles}")
    if details:
        rows.append((p, base + " with " + " and ".join(details) + "."))
    else:
        rows += [(p, base + "."),
                 (p, f"insufficient data — prediction {prediction.id} has no probability or quantiles.")]
    if outcome is None:
        rows.append((p, f"insufficient data — no visible outcome is recorded for prediction {prediction.id}."))
    else:
        realized = json.dumps(redact(outcome.realized_value), sort_keys=True, default=str)
        score = f" score {_num(outcome.score)}" if outcome.score is not None else ""
        rows.append(
            (f"outcome:{outcome.id}",
             f"Outcome {outcome.id} for prediction {outcome.prediction_id} realized at "
             f"{as_of_stamp(outcome.realized_at)} from source {outcome.source} "
             f"with realized_value {realized}{score}.")
        )
    r = f"review:{review.id}"
    rows.append((r, f"Review {review.id} for prediction {review.prediction_id} recorded at "
                    f"{as_of_stamp(review.created_at)}."))
    if review.attribution:
        shares = ", ".join(
            f"{key}={_num(value)}" for key, value in sorted(review.attribution.items())
        )
        rows.append((r, f"Review {review.id} attributes the outcome to {shares}."))
    else:
        rows.append((r, f"insufficient data — review {review.id} has no attribution shares."))
    if review.calibration is not None:
        rows.append((r, f"Review {review.id} calibration is {_num(review.calibration)}."))
    else:
        rows.append(
            (r, f"insufficient data — calibration is not recorded for review {review.id}.")
        )
    lessons = (review.lessons or "").strip()
    if lessons:
        rows.append((r, f"Review {review.id} lessons: {redact(lessons)}"))
    else:
        rows.append((r, f"insufficient data — no lessons are recorded for review {review.id}."))
    return rows


def collect_facts(prediction: Prediction, review: Review, outcome: Optional[Outcome] = None) -> list[dict[str, str]]:
    """Collect the cited fact texts for the stored rows."""

    grouped: dict[str, list[str]] = {}
    for citation, text in _labelled_sentences(prediction, review, outcome):
        grouped.setdefault(citation, []).append(text)
    return [{"id": citation, "text": " ".join(parts)} for citation, parts in grouped.items()]


def _numbers(text: str) -> set[str]:
    return set(NUMBER.findall(text))


def validate_narrative(facts: Sequence[Mapping[str, str]], sentences: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Accept only cited sentences whose numbers appear in the cited facts."""

    known = {str(fact["id"]): str(fact["text"]) for fact in facts}
    if isinstance(sentences, (str, bytes)) or not isinstance(sentences, Sequence):
        raise NarrativeError("narrative sentences must be a list")
    if not sentences:
        raise NarrativeError("narrative has no sentences")
    accepted: list[dict[str, Any]] = []
    for index, item in enumerate(sentences):
        if not isinstance(item, Mapping):
            raise NarrativeError(f"sentence {index} is not an object")
        text = item.get("text")
        if not isinstance(text, str) or not text.strip():
            raise NarrativeError(f"sentence {index} has no text")
        citations = item.get("citations")
        if not isinstance(citations, list) or not citations:
            raise NarrativeError(f"sentence {index} has no citation")
        for citation in citations:
            if not isinstance(citation, str) or citation not in known:
                raise NarrativeError(f"sentence {index} cites an unknown citation: {citation!r}")
        cited_text = " ".join(known[citation] for citation in citations)
        missing = _numbers(text) - _numbers(cited_text)
        if missing:
            raise NarrativeError(f"sentence {index} has an uncited number: " + ",".join(sorted(missing)))
        accepted.append({"text": redact(text.strip()), "citations": list(dict.fromkeys(citations))})
    return accepted


def template_narrative(prediction: Prediction, review: Review, outcome: Optional[Outcome] = None) -> list[dict[str, Any]]:
    """Render the offline template and validate it before returning."""

    raw = _labelled_sentences(prediction, review, outcome)
    facts = collect_facts(prediction, review, outcome)
    sentences = [{"text": text, "citations": [citation]} for citation, text in raw]
    return validate_narrative(facts, sentences)


def narrate_prediction(store: JanusStore, prediction_id: str, *, as_of: datetime) -> dict[str, Any]:
    """Build the narrative payload for one stored debrief at an as_of cut."""

    cut, cut_text = _cut(as_of)
    prediction = store.get_prediction(prediction_id)
    if prediction is None:
        raise NarrativeError(f"unknown prediction: {prediction_id}")
    if prediction.as_of > cut:
        raise NarrativeError(
            f"prediction {prediction_id} as_of {as_of_stamp(prediction.as_of)} "
            f"is newer than the as_of cut {cut_text}"
        )
    reviews = sorted(store.list_reviews(prediction_id), key=lambda item: (item.created_at, item.id), reverse=True)
    if not reviews:
        raise NarrativeError(f"no review stored for prediction {prediction_id} at as_of cut {cut_text}")
    review = reviews[0]
    if review.created_at > cut:
        raise NarrativeError(
            f"review {review.id} created_at {as_of_stamp(review.created_at)} "
            f"is newer than the as_of cut {cut_text}"
        )
    outcome = store.get_outcome(prediction.outcome_id) if prediction.outcome_id else None
    if outcome is not None and outcome.realized_at > cut:
        outcome = None
    return {
        "prediction_id": prediction.id,
        "review_id": review.id,
        "as_of": cut_text,
        "sentences": template_narrative(prediction, review, outcome),
    }
