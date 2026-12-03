"""Decision audit bundles (#48).

A decision is only auditable when every component that produced it can be
recovered from a single artifact, later, without the originating database.
``build_bundle`` freezes the six components of one decision at a point in time
and ``verify_bundle`` recomputes their digests, so a stored bundle can be
handed to a third party and checked offline.

The schema has no ``knowledge_time`` column, so the bundle does not invent one.
Each component keeps its own timestamp (``thesis.as_of``, ``prediction.as_of``,
``outcome.realized_at``, ``review.created_at``, ``observation.published_at``)
and a component the world could not have known at ``as_of`` is recorded as
``null`` instead of being silently dropped: the bundle always carries the same
six keys. A future outcome's id is masked from the forecast payload too, so the
artifact never leaks what it claims not to know.

``as_of`` is a UTC instant, not a spelling: ``+00:00`` and ``-08:00`` spellings of
the same moment select the same evidence. The digest covers ``as_of`` and
``decision_id`` as well as the components, so an artifact relabelled to another
decision or backdated refuses to verify.

The bundle is integrity-checked, not signed: the repository holds no signing
key material, so ``signature`` stays ``null`` and tamper evidence comes from the
SHA-256 digests over canonical JSON.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Mapping, Optional

from ..memory.models import Observation, Outcome, Prediction, Review, Thesis
from ..memory.store import JanusStore

COMPONENTS: tuple[str, ...] = (
    "thesis",
    "evidence",
    "forecast",
    "outcome",
    "review",
    "signature",
)


class AuditError(ValueError):
    """A bundle cannot be built without inventing a component."""


def _stamp(value: datetime) -> datetime:
    """Normalize a caller-supplied ``as_of`` to a UTC instant.

    The instant, not the caller's spelling, drives every cut: ``+00:00`` and
    ``-08:00`` spellings of the same moment must select the same evidence.
    """

    if value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
        raise AuditError("as_of must be timezone-aware")
    return value.astimezone(timezone.utc)


def _row_stamp(value: datetime) -> str:
    """Normalize a stored timestamp; rows older than the model guard count as UTC."""

    if value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
        return value.replace(tzinfo=timezone.utc).isoformat()
    return value.astimezone(timezone.utc).isoformat()


def _canonical(payload: Any) -> bytes:
    """Canonical JSON: sorted keys, no whitespace, no NaN, enums by value."""

    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
        default=_default,
    ).encode("utf-8")


def _default(value: Any) -> Any:
    if isinstance(value, datetime):
        return _row_stamp(value)
    if isinstance(value, Enum):
        return value.value
    raise TypeError(f"{type(value).__name__} is not JSON-serializable")


def _sha(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _payload(model: Any) -> Any:
    return model.model_dump(mode="json")


def build_bundle(
    store: JanusStore, decision_id: str, *, as_of: datetime
) -> dict[str, Any]:
    """Freeze one decision and everything known about it at ``as_of``.

    ``decision_id`` is the prediction id. ``as_of`` must be timezone-aware: a
    naive stamp would silently pick the machine's local zone and make the
    bundle machine-dependent.

    Raises ``AuditError`` when the decision or its thesis is not yet known at
    ``as_of``, or when a component that the decision itself requires (its
    thesis, its forecast) has no row. Absent optional components are recorded
    as ``null``.
    """

    moment = _stamp(as_of)
    clock = moment.isoformat()
    if not isinstance(decision_id, str) or not decision_id:
        raise AuditError("decision_id must be a non-empty string")

    prediction: Optional[Prediction] = store.get_prediction(decision_id)
    if prediction is None:
        raise AuditError(f"missing: forecast ({decision_id})")
    if clock < _row_stamp(prediction.as_of):
        raise AuditError(f"decision not yet known at {clock}")

    thesis: Optional[Thesis] = store.get_thesis(prediction.thesis_id)
    if thesis is None:
        raise AuditError(f"missing: thesis ({prediction.thesis_id})")
    if _row_stamp(thesis.as_of) > clock:
        # The decision predates its own thesis: it could not have been made.
        raise AuditError(f"thesis not yet known at {clock}")

    thesis_payload: dict[str, Any] = _payload(thesis)
    # Pass the normalized instant, never the caller's spelling: the store
    # compares ISO text, so ``-08:00`` would otherwise drop rows that the
    # Python cut below cannot restore.
    observations: list[Observation] = store.query_observations_as_of(
        thesis.entity_id, moment, mode="published"
    )
    evidence = [
        _payload(observation)
        for observation in observations
        if _row_stamp(observation.published_at) <= clock
    ]

    outcome_payload: Optional[dict[str, Any]] = None
    if prediction.outcome_id is not None:
        outcome: Optional[Outcome] = store.get_outcome(prediction.outcome_id)
        if outcome is not None and _row_stamp(outcome.realized_at) <= clock:
            outcome_payload = _payload(outcome)

    forecast_payload = _payload(prediction)
    if outcome_payload is None:
        # Do not leak the existence or id of a future outcome through the
        # forecast in an artifact that claims to be frozen at ``as_of``.
        forecast_payload["outcome_id"] = None

    review_payload: Optional[dict[str, Any]] = None
    reviews: list[Review] = store.list_reviews(prediction_id=decision_id)
    visible = [item for item in reviews if _row_stamp(item.created_at) <= clock]
    if visible:
        latest = max(visible, key=lambda item: (_row_stamp(item.created_at), item.id))
        review_payload = _payload(latest)

    components: dict[str, Any] = {
        "thesis": thesis_payload,
        "evidence": evidence,
        "forecast": forecast_payload,
        "outcome": outcome_payload,
        "review": review_payload,
        "signature": None,
    }
    parts = {name: _sha(_canonical(components[name])) for name in COMPONENTS}
    identity = {
        "as_of": clock,
        "decision_id": decision_id,
        "components": components,
    }

    bundle: dict[str, Any] = {
        "as_of": clock,
        "decision_id": decision_id,
        "digest": {
            "components": _sha(_canonical(identity)),
            "parts": parts,
        },
    }
    bundle.update(components)
    return bundle


def verify_bundle(bundle: Mapping[str, Any]) -> tuple[bool, str]:
    """Recompute the digests of a bundle and name the first component that moved.

    Returns ``(True, "")`` for an intact bundle and ``(False, "<key>")`` for a
    tampered one; a tampered bundle is a normal answer, not an exception, so a
    caller can record the refusal and continue.
    """

    if not isinstance(bundle, Mapping):
        return False, "bundle"
    for name in ("decision_id", "as_of"):
        value = bundle.get(name)
        if not isinstance(value, str) or not value:
            return False, name

    for name in COMPONENTS:
        # An absent key and an explicit null are different claims: the bundle
        # always carries all six, so a missing key is a tampered bundle even
        # when the component was legitimately null.
        if name not in bundle:
            return False, name

    components = {name: bundle.get(name) for name in COMPONENTS}
    digest = bundle.get("digest")
    if not isinstance(digest, Mapping):
        return False, "digest"
    parts = digest.get("parts")
    if not isinstance(parts, Mapping):
        return False, "digest"

    for name in COMPONENTS:
        try:
            actual = _sha(_canonical(components[name]))
        except (TypeError, ValueError):
            return False, name
        if parts.get(name) != actual:
            return False, name

    forecast = components["forecast"]
    if not isinstance(forecast, Mapping) or forecast.get("id") != bundle["decision_id"]:
        # The stamp and the id are part of the hashed payload, but naming the
        # replayed decision beats a generic digest refusal.
        return False, "decision_id"

    identity = {
        "as_of": bundle["as_of"],
        "decision_id": bundle["decision_id"],
        "components": components,
    }
    try:
        whole = _sha(_canonical(identity))
    except (TypeError, ValueError):
        return False, "digest"
    if digest.get("components") != whole:
        return False, "digest"
    return True, ""
