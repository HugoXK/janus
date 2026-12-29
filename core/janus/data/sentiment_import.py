"""Offline sentiment-row import and store-backed read for ``sentiment features``."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from ..analysis.sentiment import SentimentInputError, SentimentItem, _coerce_item, _require_aware
from ..memory.entities import EntityIdError, check_entity_id
from ..memory.models import Observation, ObservationKind
from ..memory.store import JanusStore

DEFAULT_IMPORT_SOURCE = "import"
REQUIRED_ROW_FIELDS = ("source", "published_at", "score", "credibility")


class SentimentImportError(ValueError):
    """A sentiment import file or option that cannot be accepted."""


class StoredSentimentError(SentimentInputError):
    """A stored sentiment observation that cannot be read as a sentiment item."""


def load_sentiment_observations(
    path: str | Path,
    *,
    entity_id: str,
    source: str = DEFAULT_IMPORT_SOURCE,
) -> list[Observation]:
    """Read and validate every row before the caller writes any observation."""

    try:
        check_entity_id(entity_id, label="--entity")
    except EntityIdError as exc:
        raise SentimentImportError(str(exc)) from exc
    if not isinstance(source, str) or not source.strip():
        raise SentimentImportError("--source must be a non-empty string")
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SentimentImportError(f"input cannot be read as JSON: {exc}") from exc
    if not isinstance(payload, list):
        raise SentimentImportError("input must be a JSON list of sentiment items")
    stamp = datetime.now(timezone.utc)
    observations: dict[str, Observation] = {}
    for index, raw in enumerate(payload):
        if not isinstance(raw, dict):
            raise SentimentImportError(f"row {index}: must be a JSON object")
        try:
            item = _coerce_item(raw)
        except SentimentInputError as exc:
            raise SentimentImportError(f"row {index}: {exc}") from exc
        canonical = json.dumps(raw, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        observation_id = f"sentiment:{entity_id}:{digest}"
        observations.setdefault(observation_id, Observation(
            id=observation_id, entity_id=entity_id, kind=ObservationKind.sentiment,
            source=source, published_at=item.published_at, observed_at=stamp,
            value=dict(raw), raw_hash=f"sha256:{digest}"))
    return list(observations.values())


def store_sentiment_observations(store: JanusStore, rows: list[Observation]) -> tuple[int, int]:
    """Insert missing rows in one batch; leave existing rows unchanged."""

    inserted = [obs for obs in rows if store.get_observation(obs.id) is None]
    store.insert_observations(inserted)
    return len(inserted), len(rows) - len(inserted)


def load_stored_sentiment_items(
    store: JanusStore, entity_id: str, *, as_of: datetime
) -> list[SentimentItem | Mapping[str, Any]]:
    """Read every stored ``sentiment`` row for one entity and apply the as-of cut."""

    try:
        check_entity_id(entity_id, label="--entity")
        _require_aware(as_of, "as_of")
    except (EntityIdError, SentimentInputError) as exc:
        raise StoredSentimentError(str(exc)) from exc
    rows = store.connection.execute(
        "SELECT id, published_at, value FROM observation "
        "WHERE entity_id = ? AND kind = ? ORDER BY published_at ASC, id ASC",
        (entity_id, ObservationKind.sentiment.value)).fetchall()
    items: list[SentimentItem | Mapping[str, Any]] = []
    for row in rows:
        obs_id = str(row["id"])
        try:
            value = json.loads(row["value"])
            if not isinstance(value, dict):
                raise ValueError("value must be a JSON object")
            missing = [key for key in REQUIRED_ROW_FIELDS if key not in value]
            if missing:
                raise ValueError(f"value is missing required field(s): {', '.join(missing)}")
            published_at = datetime.fromisoformat(row["published_at"])
            _require_aware(published_at, "published_at")
        except (TypeError, ValueError, SentimentInputError) as exc:
            raise StoredSentimentError(f"observation {obs_id}: {exc}") from exc
        raw: dict[str, Any] = {key: value[key] for key in REQUIRED_ROW_FIELDS}
        raw["published_at"] = published_at
        if published_at > as_of:
            items.append(raw)
            continue
        try:
            items.append(_coerce_item(raw))
        except SentimentInputError as exc:
            raise StoredSentimentError(f"observation {obs_id}: {exc}") from exc
    return items
