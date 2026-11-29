from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest
from typer.testing import CliRunner

from janus.cli import app
from janus.data.transcripts import (
    TranscriptFormatError,
    TranscriptNotFoundError,
    TranscriptStore,
    parse_transcript,
)
from janus.memory.store import JanusStore

T0 = datetime(2026, 2, 1, tzinfo=timezone.utc)
runner = CliRunner()


def _payload(published_at: datetime | None = None) -> dict:
    return {
        "entity_id": "ACME",
        "source": "manual",
        "published_at": (published_at or T0).isoformat(),
        "turns": [
            {"section": "prepared", "speaker": "CEO", "role": "ceo", "text": "Demand is strong."},
            {"section": "prepared", "speaker": "CFO", "role": "cfo", "text": "Margins hold."},
            {
                "section": "qa",
                "speaker": "Analyst A",
                "role": "analyst",
                "text": "What about guidance?",
            },
        ],
    }


def test_parse_is_deterministic_and_assigns_citation_locators() -> None:
    first = parse_transcript(_payload())
    second = parse_transcript(_payload())

    assert first.id == second.id
    assert [turn.ordinal for turn in first.turns] == [0, 1, 2]
    assert first.turns[0].locator == "turn=0;section=prepared"
    assert first.turns[0].excerpt_hash == parse_transcript(_payload()).turns[0].excerpt_hash
    assert first.payload_hash


def test_parse_rejects_missing_and_naive_input() -> None:
    with pytest.raises(TranscriptFormatError):
        parse_transcript({"entity_id": "ACME", "turns": []})
    with pytest.raises(TranscriptFormatError):
        parse_transcript({**_payload(), "published_at": "2026-02-01T00:00:00"})

    broken = _payload()
    broken["turns"] = [{"section": "prepared", "speaker": "CEO"}]
    with pytest.raises(TranscriptFormatError):
        parse_transcript(broken)


def test_import_then_query_by_speaker_and_section() -> None:
    store = JanusStore(":memory:")
    calls = TranscriptStore(store)
    call = calls.import_call(_payload())

    assert call.entity_id == "ACME"
    all_turns = calls.turns("ACME", as_of=T0)
    assert [turn.ordinal for turn in all_turns] == [0, 1, 2]

    only_qa = calls.turns("ACME", as_of=T0, section="qa")
    assert [turn.speaker for turn in only_qa] == ["Analyst A"]

    only_cfo = calls.turns("ACME", as_of=T0, speaker="cfo")
    assert [turn.speaker for turn in only_cfo] == ["CFO"]

    missing_filter = calls.turns("ACME", as_of=T0, speaker="nobody")
    assert missing_filter == []


def test_as_of_and_missing_transcript_are_explicit_errors() -> None:
    store = JanusStore(":memory:")
    calls = TranscriptStore(store)
    calls.import_call(_payload())

    with pytest.raises(TranscriptNotFoundError):
        calls.turns("ACME", as_of=T0 - timedelta(seconds=1))
    with pytest.raises(TranscriptNotFoundError):
        calls.turns("OTHER", as_of=T0)


def test_import_is_idempotent_and_keeps_one_call() -> None:
    store = JanusStore(":memory:")
    calls = TranscriptStore(store)
    first = calls.import_call(_payload(), observed_at=T0)
    second = calls.import_call(_payload(), observed_at=T0 + timedelta(hours=1))

    assert first.id == second.id
    assert first.observed_at == second.observed_at
    turns = calls.turns("ACME", as_of=T0)
    assert len(turns) == 3
    count = store.connection.execute("SELECT COUNT(*) FROM transcript").fetchone()[0]
    assert count == 1


def test_turns_published_mode_answers_what_the_world_could_know() -> None:
    published = T0 - timedelta(days=60)
    observed = T0 + timedelta(days=30)
    store = JanusStore(":memory:")
    calls = TranscriptStore(store)
    calls.import_call(_payload(published_at=published), observed_at=observed)

    # Published before as_of, imported after it: the world could have known it.
    published_turns = calls.turns("ACME", as_of=T0, mode="published")
    assert [turn.speaker for turn in published_turns] == ["CEO", "CFO", "Analyst A"]

    with pytest.raises(TranscriptNotFoundError):
        calls.turns("ACME", as_of=T0, mode="observed")


def test_turns_observed_mode_answers_what_the_system_had_ingested() -> None:
    published = T0 - timedelta(days=60)
    observed = T0 + timedelta(days=30)
    store = JanusStore(":memory:")
    calls = TranscriptStore(store)
    calls.import_call(_payload(published_at=published), observed_at=observed)

    # After the import time both clocks see the call; before it, only published.
    observed_turns = calls.turns("ACME", as_of=observed + timedelta(days=1), mode="observed")
    assert [turn.speaker for turn in observed_turns] == ["CEO", "CFO", "Analyst A"]

    with pytest.raises(TranscriptNotFoundError):
        calls.turns("ACME", as_of=T0, mode="observed")


def test_turns_rejects_an_unknown_mode() -> None:
    store = JanusStore(":memory:")
    calls = TranscriptStore(store)
    calls.import_call(_payload())

    with pytest.raises(ValueError, match="mode must be 'published' or 'observed'"):
        calls.turns("ACME", as_of=T0, mode="snapshot")


def test_locator_escapes_the_section_separator() -> None:
    payload = _payload()
    payload["turns"] = [
        {"section": "qa; ceo remarks", "speaker": "CEO", "text": "Guidance."},
        {"section": "back\\slash", "speaker": "CFO", "text": "Margins."},
    ]
    call = parse_transcript(payload)

    assert call.turns[0].locator == "turn=0;section=qa\\; ceo remarks"
    assert call.turns[1].locator == "turn=1;section=back\\\\slash"


class _OtherWriterConnection:
    """Stores the call through a *second* connection just before our INSERT."""

    def __init__(self, real, other_store: JanusStore, payload: dict) -> None:
        self._real = real
        self._other_store = other_store
        self._payload = payload
        self._armed = True

    def execute(self, sql, params=()):
        if self._armed and sql.lstrip().upper().startswith("INSERT INTO TRANSCRIPT"):
            self._armed = False
            TranscriptStore(self._other_store).import_call(self._payload)
        return self._real.execute(sql, params)

    def __getattr__(self, name):
        return getattr(self._real, name)


class _OtherWriterStore:
    def __init__(self, store: JanusStore, other_store: JanusStore, payload: dict) -> None:
        self._store = store
        self.connection = _OtherWriterConnection(store.connection, other_store, payload)

    def __getattr__(self, name):
        return getattr(self._store, name)


def test_reimport_tolerates_a_row_stored_by_another_connection(tmp_path) -> None:
    """The database, not a check-then-insert, makes a re-import idempotent."""

    db = tmp_path / "janus.db"
    mine = JanusStore(db)
    other = JanusStore(db)
    payload = _payload()
    racing = _OtherWriterStore(mine, other, payload)

    call = TranscriptStore(racing).import_call(payload)

    assert call.id == parse_transcript(payload).id
    count = mine.connection.execute("SELECT COUNT(*) FROM transcript").fetchone()[0]
    assert count == 1
    assert [turn.speaker for turn in TranscriptStore(mine).turns("ACME", as_of=T0)] == [
        "CEO",
        "CFO",
        "Analyst A",
    ]


def test_transcript_cli_import_and_turns(tmp_path) -> None:
    source = tmp_path / "call.json"
    source.write_text(json.dumps(_payload()))
    db = tmp_path / "janus.db"

    imported = runner.invoke(
        app, ["transcript", "import", str(source), "--db", str(db), "--json"]
    )
    assert imported.exit_code == 0, imported.output
    payload = json.loads(imported.output)
    assert payload["entity_id"] == "ACME"
    assert len(payload["turns"]) == 3

    queried = runner.invoke(
        app,
        [
            "transcript",
            "turns",
            "ACME",
            "--as-of",
            T0.isoformat(),
            "--section",
            "qa",
            "--db",
            str(db),
            "--json",
        ],
    )
    assert queried.exit_code == 0, queried.output
    turns = json.loads(queried.output)
    assert [turn["speaker"] for turn in turns] == ["Analyst A"]
    assert turns[0]["locator"].startswith("turn=2")

    missing = runner.invoke(
        app,
        ["transcript", "turns", "ACME", "--as-of", "2026-01-01T00:00:00+00:00", "--db", str(db)],
    )
    assert missing.exit_code == 1
    assert "no transcript" in missing.output.lower()
