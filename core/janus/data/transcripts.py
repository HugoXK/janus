from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping, Optional

from ..memory.models import utcnow
from ..memory.store import JanusStore

TRANSCRIPT_VERSION = 1
_HEX64 = re.compile(r"[0-9a-f]{64}")


class TranscriptError(Exception):
    """Base class for transcript failures."""


class TranscriptDocumentError(TranscriptError):
    """A --document or --blob-root input cannot be stored (CLI exit 2)."""


class TranscriptConflictError(TranscriptError):
    """An existing transcript id already names a different stored document."""

    def __init__(
        self, transcript_id: str, existing_blob_hash: str, new_blob_hash: str
    ) -> None:
        self.transcript_id = transcript_id
        self.existing_blob_hash = existing_blob_hash
        self.new_blob_hash = new_blob_hash
        super().__init__(
            f"transcript {transcript_id} already exists with blob_hash "
            f"{existing_blob_hash}; refusing blob_hash {new_blob_hash}"
        )


class TranscriptFormatError(TranscriptError):
    """The input is not a complete, timezone-aware transcript."""

    def __init__(self, message: str) -> None:
        super().__init__(f"invalid transcript: {message}")


class TranscriptNotFoundError(TranscriptError):
    """No transcript exists for the entity at or before the requested as_of."""

    def __init__(self, entity_id: str, as_of: datetime) -> None:
        self.entity_id = entity_id
        self.as_of = as_of
        super().__init__(
            f"no transcript for {entity_id} at or before {as_of.isoformat()}"
        )


def _canonical(payload: Mapping[str, Any]) -> str:
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _aware(value: datetime, name: str) -> datetime:
    if value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
        raise TranscriptFormatError(f"{name} must be timezone-aware")
    return value.astimezone(timezone.utc)


def _locator(ordinal: int, section: str) -> str:
    """Unambiguous citation locator; backslash and semicolon in a section are escaped."""

    escaped = section.replace("\\", "\\\\").replace(";", "\\;")
    return f"turn={ordinal};section={escaped}"


def _text(payload: Mapping[str, Any], name: str) -> str:
    value = payload.get(name)
    if not isinstance(value, str) or not value.strip():
        raise TranscriptFormatError(f"{name} must be a non-empty string")
    return value.strip()


@dataclass(frozen=True)
class TranscriptTurn:
    transcript_id: str
    ordinal: int
    section: str
    speaker: str
    role: str
    text: str
    locator: str
    excerpt_hash: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "transcript_id": self.transcript_id,
            "ordinal": self.ordinal,
            "section": self.section,
            "speaker": self.speaker,
            "role": self.role,
            "text": self.text,
            "locator": self.locator,
            "excerpt_hash": self.excerpt_hash,
        }


@dataclass(frozen=True)
class TranscriptCall:
    id: str
    entity_id: str
    source: str
    published_at: datetime
    observed_at: datetime
    blob_hash: str
    payload_hash: str
    turns: tuple[TranscriptTurn, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "entity_id": self.entity_id,
            "source": self.source,
            "published_at": self.published_at.isoformat(),
            "observed_at": self.observed_at.isoformat(),
            "blob_hash": self.blob_hash,
            "payload_hash": self.payload_hash,
            "turns": [turn.to_dict() for turn in self.turns],
        }


def _normalized_turns(payload: Mapping[str, Any]) -> list[dict[str, str]]:
    raw_turns = payload.get("turns")
    if not isinstance(raw_turns, list) or not raw_turns:
        raise TranscriptFormatError("turns must be a non-empty list")
    turns: list[dict[str, str]] = []
    for index, raw in enumerate(raw_turns):
        if not isinstance(raw, Mapping):
            raise TranscriptFormatError(f"turn {index} must be an object")
        section = _text(raw, "section")
        speaker = _text(raw, "speaker")
        text = _text(raw, "text")
        role = str(raw.get("role", "") or "").strip()
        turns.append(
            {
                "section": section,
                "speaker": speaker,
                "role": role,
                "text": text,
            }
        )
    return turns


def parse_transcript(
    payload: Mapping[str, Any],
    *,
    observed_at: Optional[datetime] = None,
    blob_hash: Optional[str] = None,
) -> TranscriptCall:
    """Validate a JSON transcript and derive content-addressed ids.

    The transcript id is a hash of the normalized content (not of the import
    time), so re-importing the same call is idempotent and deterministic.

    ``blob_hash`` is the SHA-256 of the stored original document when one was
    supplied, as 64 lowercase hex characters; when omitted it defaults to
    ``payload_hash`` because no separate document was stored.
    """

    if not isinstance(payload, Mapping):
        raise TranscriptFormatError("top level must be an object")
    entity_id = _text(payload, "entity_id")
    source = _text(payload, "source")
    raw_published = payload.get("published_at")
    if not isinstance(raw_published, str):
        raise TranscriptFormatError("published_at must be an ISO timestamp")
    try:
        published_at = _aware(datetime.fromisoformat(raw_published), "published_at")
    except ValueError as exc:
        raise TranscriptFormatError(f"published_at is not ISO: {exc}") from exc

    observed = _aware(observed_at or utcnow(), "observed_at")
    turns = _normalized_turns(payload)
    content = {
        "version": TRANSCRIPT_VERSION,
        "entity_id": entity_id,
        "source": source,
        "published_at": published_at.isoformat(),
        "turns": turns,
    }
    payload_text = _canonical(content)
    payload_hash = _sha256(payload_text)
    transcript_id = payload_hash
    if blob_hash is None:
        stored_blob_hash = payload_hash
    else:
        if not isinstance(blob_hash, str) or _HEX64.fullmatch(blob_hash) is None:
            raise TranscriptFormatError(
                f"blob_hash must be 64 lowercase hex characters: {blob_hash!r}"
            )
        stored_blob_hash = blob_hash

    parsed: list[TranscriptTurn] = []
    for ordinal, turn in enumerate(turns):
        excerpt_hash = _sha256(turn["text"])
        parsed.append(
            TranscriptTurn(
                transcript_id=transcript_id,
                ordinal=ordinal,
                section=turn["section"],
                speaker=turn["speaker"],
                role=turn["role"],
                text=turn["text"],
                locator=_locator(ordinal, turn["section"]),
                excerpt_hash=excerpt_hash,
            )
        )
    return TranscriptCall(
        id=transcript_id,
        entity_id=entity_id,
        source=source,
        published_at=published_at,
        observed_at=observed,
        blob_hash=stored_blob_hash,
        payload_hash=payload_hash,
        turns=tuple(parsed),
    )


class TranscriptStore:
    """Point-in-time transcript evidence."""

    def __init__(self, store: JanusStore) -> None:
        self.store = store

    def import_call(
        self,
        payload: Mapping[str, Any],
        *,
        observed_at: Optional[datetime] = None,
        blob_hash: Optional[str] = None,
    ) -> TranscriptCall:
        call = parse_transcript(
            payload, observed_at=observed_at, blob_hash=blob_hash
        )
        with self.store.locked():
            cursor = self.store.connection.execute(
                """
                INSERT INTO transcript
                (id, entity_id, source, published_at, observed_at, blob_hash, payload_hash)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO NOTHING
                """,
                (
                    call.id,
                    call.entity_id,
                    call.source,
                    call.published_at.isoformat(),
                    call.observed_at.isoformat(),
                    call.blob_hash,
                    call.payload_hash,
                ),
            )
            if cursor.rowcount == 0:
                # Another writer — a second process included — stored this call
                # between our parse and this INSERT. The database, not a
                # check-then-insert, is what makes a re-import idempotent.
                self.store.connection.commit()
                existing = self.get_call(call.id)
                if existing.blob_hash != call.blob_hash:
                    raise TranscriptConflictError(
                        call.id, existing.blob_hash, call.blob_hash
                    )
                return existing
            self.store.connection.executemany(
                """
                INSERT INTO transcript_turn
                (transcript_id, ordinal, section, speaker, role, text, locator, excerpt_hash)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        turn.transcript_id,
                        turn.ordinal,
                        turn.section,
                        turn.speaker,
                        turn.role,
                        turn.text,
                        turn.locator,
                        turn.excerpt_hash,
                    )
                    for turn in call.turns
                ],
            )
            self.store.connection.commit()
        return call

    def prune(
        self,
        *,
        before: datetime,
        entity_id: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, object]:
        """Delete calls with both ``published_at`` and ``observed_at`` before the cut."""
        if not isinstance(before, datetime):
            raise TranscriptFormatError("before must be a timezone-aware datetime")
        cut = _aware(before, "before").isoformat()
        entity: str | None = None
        if entity_id is not None:
            entity = entity_id.strip() if isinstance(entity_id, str) else ""
            if not entity:
                raise TranscriptFormatError("entity_id must be a non-empty string")
        where = "published_at < ? AND observed_at < ?"
        params: tuple[str, ...] = (cut, cut)
        if entity is not None:
            where = f"entity_id = ? AND {where}"
            params = (entity, cut, cut)
        with self.store.locked():
            conn = self.store.connection
            rows = conn.execute(
                f"SELECT id FROM transcript WHERE {where}", params  # noqa: S608  # where is fixed fragments joined with ? placeholders, no caller text
            ).fetchall()
            ids = [str(row["id"]) for row in rows]
            turns = sum(
                int(conn.execute(
                    "SELECT COUNT(*) FROM transcript_turn WHERE transcript_id = ?", (tid,)
                ).fetchone()[0])
                for tid in ids
            )
            if not dry_run and ids:
                # Explicit turn deletes too: no orphans even without FK enforcement.
                conn.executemany(
                    "DELETE FROM transcript_turn WHERE transcript_id = ?", [(t,) for t in ids]
                )
                conn.executemany("DELETE FROM transcript WHERE id = ?", [(t,) for t in ids])
                conn.commit()
        return {
            "before": cut,
            "entity_id": entity,
            "dry_run": dry_run,
            "transcripts": len(ids),
            "turns": turns,
        }

    def get_call(self, transcript_id: str) -> TranscriptCall:
        row = self.store.connection.execute(
            "SELECT * FROM transcript WHERE id = ?", (transcript_id,)
        ).fetchone()
        if row is None:
            raise KeyError(f"unknown transcript: {transcript_id}")
        turns = self._turns_for(transcript_id)
        return TranscriptCall(
            id=str(row["id"]),
            entity_id=str(row["entity_id"]),
            source=str(row["source"]),
            published_at=datetime.fromisoformat(row["published_at"]),
            observed_at=datetime.fromisoformat(row["observed_at"]),
            blob_hash=str(row["blob_hash"]),
            payload_hash=str(row["payload_hash"]),
            turns=tuple(turns),
        )

    def _turns_for(self, transcript_id: str) -> list[TranscriptTurn]:
        rows = self.store.connection.execute(
            "SELECT * FROM transcript_turn WHERE transcript_id = ? ORDER BY ordinal",
            (transcript_id,),
        ).fetchall()
        return [self._row_to_turn(row) for row in rows]

    def turns(
        self,
        entity_id: str,
        *,
        as_of: datetime,
        mode: str = "published",
        speaker: Optional[str] = None,
        section: Optional[str] = None,
    ) -> list[TranscriptTurn]:
        """Return transcript turns for a point in time, in a stable order.

        ``mode="published"`` answers "what could the world have known?" and
        filters ``published_at <= as_of``. ``mode="observed"`` answers "what had
        this system actually ingested?" and filters ``observed_at <= as_of``.
        The two differ for a call published before ``as_of`` but imported after
        it: published mode returns it, observed mode does not.
        """

        if mode not in {"published", "observed"}:
            raise ValueError("mode must be 'published' or 'observed'")
        if as_of.tzinfo is None or as_of.tzinfo.utcoffset(as_of) is None:
            raise ValueError("as_of must be timezone-aware")
        stamp = _aware(as_of, "as_of").isoformat()
        column = "published_at" if mode == "published" else "observed_at"
        calls = self.store.connection.execute(
            f"""
            SELECT id FROM transcript
            WHERE entity_id = ? AND {column} <= ?
            ORDER BY {column}, id
            """,  # noqa: S608  # column is published_at or observed_at, chosen by mode
            (entity_id, stamp),
        ).fetchall()
        if not calls:
            raise TranscriptNotFoundError(entity_id, as_of)

        clauses = ["t.entity_id = ?", f"t.{column} <= ?"]
        params: list[object] = [entity_id, stamp]
        if speaker is not None:
            clauses.append("LOWER(tt.speaker) = LOWER(?)")
            params.append(speaker)
        if section is not None:
            clauses.append("LOWER(tt.section) = LOWER(?)")
            params.append(section)
        rows = self.store.connection.execute(
            f"""
            SELECT tt.* FROM transcript_turn tt
            JOIN transcript t ON t.id = tt.transcript_id
            WHERE {' AND '.join(clauses)}
            ORDER BY t.published_at, t.id, tt.ordinal
            """,  # noqa: S608  # clauses are literals with ? markers; no values interpolated
            params,
        ).fetchall()
        return [self._row_to_turn(row) for row in rows]

    @staticmethod
    def _row_to_turn(row: Any) -> TranscriptTurn:
        return TranscriptTurn(
            transcript_id=str(row["transcript_id"]),
            ordinal=int(row["ordinal"]),
            section=str(row["section"]),
            speaker=str(row["speaker"]),
            role=str(row["role"]),
            text=str(row["text"]),
            locator=str(row["locator"]),
            excerpt_hash=str(row["excerpt_hash"]),
        )
