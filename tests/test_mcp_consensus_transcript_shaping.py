"""Served-text boundary for consensus and transcript MCP reads (#958)."""

from __future__ import annotations

from datetime import datetime, timezone

from janus.analysis.consensus import ConsensusStore
from janus.data.transcripts import TranscriptStore
from janus.mcp.auth import Authorizer, TokenRegistry
from janus.mcp.service import JanusService
from janus.mcp.text import MAX_SERVED_FIELD_CHARS
from janus.memory.store import JanusStore

T0 = datetime(2026, 2, 1, tzinfo=timezone.utc)
T0_ISO = T0.isoformat()


def _service(store: JanusStore) -> JanusService:
    registry = TokenRegistry.from_mapping(
        {"callers": [{"id": "caller", "token": "caller-token", "scopes": ["read"]}]}
    )
    return JanusService(
        store,
        authorizer=Authorizer(store, tokens=registry, caller_token="caller-token"),
    )


def test_consensus_identifier_and_source_are_scrubbed_capped_and_marked() -> None:
    store = JanusStore(":memory:")
    entity_id = "ACME\u202e"
    source = "manual\u200b" + "s" * (MAX_SERVED_FIELD_CHARS + 10)
    ConsensusStore(store).import_snapshot(
        {
            "entity_id": entity_id,
            "source": source,
            "published_at": T0_ISO,
            "points": [
                {"kind": "estimate", "metric": "eps", "period": "2026Q1", "value": 1.2}
            ],
        },
        observed_at=T0,
    )

    payload = _service(store).consensus_latest(entity_id, T0_ISO)

    assert payload["provenance"] == "stored"
    assert payload["entity_id"] == "ACME\ufffd"
    assert payload["truncated_fields"] == ["rows.0.source"]
    assert payload["rows"][0]["source"].startswith("manual\ufffd")
    assert "\u202e" not in payload["entity_id"]
    assert "\u200b" not in payload["rows"][0]["source"]
    assert len(payload["rows"][0]["source"]) > MAX_SERVED_FIELD_CHARS
    # SQLite still holds the bytes MCP was asked to serve.
    stored = ConsensusStore(store).require(entity_id, as_of=T0)
    assert stored[0].source == source


def test_transcript_turn_fields_are_scrubbed_capped_and_marked() -> None:
    store = JanusStore(":memory:")
    text = "Margin\u202e holds\u200b " + "x" * (MAX_SERVED_FIELD_CHARS + 100)
    TranscriptStore(store).import_call(
        {
            "entity_id": "ACME",
            "source": "manual",
            "published_at": T0_ISO,
            "turns": [
                {
                    "section": "prepared\u202e",
                    "speaker": "CEO\u200b",
                    "role": "ceo",
                    "text": text,
                }
            ],
        },
        observed_at=T0,
    )

    payload = _service(store).transcript_turns("ACME", T0_ISO)
    row = payload["rows"][0]

    assert payload["provenance"] == "stored"
    assert payload["truncated_fields"] == ["rows.0.text"]
    assert payload["limit"] > 0 and payload["offset"] == 0
    assert payload["returned"] == 1 and payload["has_more"] is False
    assert row["section"] == "prepared\ufffd"
    assert row["speaker"] == "CEO\ufffd"
    assert "\ufffd" in row["text"]
    assert "\u202e" not in row["text"]
    assert "\u200b" not in row["text"]
    assert len(row["text"]) > MAX_SERVED_FIELD_CHARS
    # The stored turn keeps the original controls and length.
    stored = TranscriptStore(store).turns("ACME", as_of=T0)[0]
    assert stored.text == text
