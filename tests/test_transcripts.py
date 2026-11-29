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
